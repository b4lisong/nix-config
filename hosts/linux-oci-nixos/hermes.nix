# Hermes Agent gateway, run as the primary user.
#
# Secrets stay out of this public repo. ~/.config/hermes/secrets.env (mode
# 0600, created by hand) holds:
#   TELEGRAM_BOT_TOKEN      from @BotFather
#   TELEGRAM_ALLOWED_USERS  numeric Telegram user ID(s)
# The model login is not an env var: `hermes auth add openai-codex` stores it
# in ~/.hermes/auth.json, which activation never overwrites.
#
# Each profile's SOUL.md (~/.hermes/SOUL.md for the default profile, and one
# under each named profile's directory) holds only that profile's identity. It
# is deliberately unmanaged so it can be tuned without a rebuild.
#
# The instructions both profiles share live in one private file,
# ~/.hermes/shared/OPERATING.md. It is unmanaged because it changes often and
# describes this infrastructure in more detail than belongs in a public repo.
# The operating-policy plugin (./operating-policy) rereads it on every render
# for both profiles and adds it to the system prompt, or a STOP notice if the
# file is missing or unsafe. Both profiles treat it as a protected instruction
# file. The hard limits (approvals, deny rules) live in `settings` below and
# stay declarative.
{
  config,
  lib,
  hermes-agent,
  myvars,
  pkgs,
  ...
}: let
  username = myvars.user.username;

  # Upstream's Nix build defaults to 0.0.0 even for a tagged source.
  lock = builtins.fromJSON (builtins.readFile ../../flake.lock);
  hermesPin = lock.nodes.${lock.nodes.${lock.root}.inputs.hermes-agent};
  releaseVersion = builtins.match "v([0-9]+\\.[0-9]+\\.[0-9]+)" (hermesPin.original.ref or "");

  # Build-only workaround: a resumed session loses plugin prompt sections
  # (operating-policy, both profiles). The pinned agent/system_prompt.py
  # appends the "after_memory" plugin blocks before _active_profile_line, while
  # _restore_plugin_prompt_sections requires the plugin block to end right
  # before the "Conversation started" timestamp line. The parser is unchanged;
  # this moves that one line to sit immediately before the timestamp line.
  # The venv's site-packages/agent is a symlink to the sealed package, so it is
  # replaced by a directory linking every original child except
  # system_prompt.py (rewritten from the original) and __pycache__. The sealed
  # source is never modified. Remove this override once upstream emits the
  # plugin blocks immediately before the timestamp line; confirm by checking
  # that tests/test_operating_policy.py passes against the unpatched package.
  promptOrderFix = ''
    pluginLine='    volatile_parts.extend(_plugin_section_blocks(_frozen_plugin_prompt_sections(agent), "after_memory"))'
    timestampLine='    volatile_parts.append(_timestamp_line(agent))'
    for agentDir in "$out"/lib/python*/site-packages/agent; do
      if [ ! -L "$agentDir" ]; then
        echo "hermes prompt-order fix: $agentDir is not a symlink" >&2
        exit 1
      fi
      sealed=$(readlink -f "$agentDir")
      unlink "$agentDir"
      mkdir "$agentDir"
      for child in "$sealed"/*; do
        case "$(basename "$child")" in
          system_prompt.py | __pycache__) ;;
          *) ln -s "$child" "$agentDir/" ;;
        esac
      done
      substitute "$sealed/system_prompt.py" "$agentDir/system_prompt.py" \
        --replace-fail $'\n'"$pluginLine"$'\n' $'\n' \
        --replace-fail $'\n'"$timestampLine"$'\n' $'\n'"$pluginLine"$'\n'"$timestampLine"$'\n'
      if [ "$(grep -cxF "$pluginLine" "$agentDir/system_prompt.py")" != 1 ]; then
        echo "hermes prompt-order fix: expected one plugin line" >&2
        exit 1
      fi
    done
  '';
  upstreamPackage = hermes-agent.packages.${pkgs.stdenv.hostPlatform.system}.default.override (args: {
    callPackage = path: params: let
      result = args.callPackage path params;
    in
      if baseNameOf (toString path) != "python.nix"
      then result
      else
        result
        // {
          venv = result.venv.overrideAttrs (old: {
            postFixup = (old.postFixup or "") + promptOrderFix;
          });
        };
  });

  # The module hardens its units for an agent that should not escalate. This
  # one is meant to administer the host, so three settings are relaxed on the
  # gateway unit, which runs the agents for Telegram and Webapp chats.
  #   NoNewPrivileges  would make setuid sudo refuse to run.
  #   PrivateTmp       would hide tmux sockets in /tmp/tmux-<uid>, so the user
  #                    could not attach to sessions Hermes starts.
  #   PATH             the module limits it to hermes, bash, coreutils, and git;
  #                    this gives Hermes the same tools as a login shell,
  #                    including setuid sudo from /run/wrappers. A later
  #                    PATH= assignment overrides the module's in systemd.
  adminAgentService = {
    NoNewPrivileges = lib.mkForce false;
    PrivateTmp = lib.mkForce false;
    Environment = lib.mkAfter [
      "PATH=/run/wrappers/bin:/etc/profiles/per-user/${username}/bin:/run/current-system/sw/bin"
    ];
  };

  hermesSettings = config.services.hermes-agent.settings;

  # The "hermes-yolo" named profile (formerly "smart"). Its config.yaml marks
  # the profile's identity, and the .managed marker stops the app from writing
  # to it. The Webapp serves it alongside the default profile, and its auth
  # falls back to the default profile's login. It shares the default's model,
  # external-login policy and GPT-Live billing guards (the guards and the
  # conduit_push plugin come from hermes-conduit.nix). By the operator's
  # policy, its approvals start from the default's but turn command approval
  # off (the string "off"; JSON keeps it from becoming a YAML boolean) and
  # empty the deny list, so the default profile's deny globs do not apply here.
  # protected_instruction_files keeps a human approval on file-tool edits to
  # agent instruction files, with OPERATING.md added to them; it does not cover
  # writes made through the shell. Commands run on the local backend with a
  # 600-second timeout. Its plugin list also differs: it enables only
  # conduit_push and operating-policy. Its skills come from the shared skills
  # directory (see sharedSkillsDir below).
  hermesYoloProfile = {
    inherit (hermesSettings) model;
    agent.reasoning_effort = hermesSettings.agent.reasoning_effort;
    auth.adopt_external_logins = hermesSettings.auth.adopt_external_logins;
    approvals =
      hermesSettings.approvals
      // {
        mode = "off";
        deny = [];
      };
    security = {
      protected_instruction_files = true;
      protected_instruction_extra_patterns = ["OPERATING.md"];
    };
    terminal = {
      backend = "local";
      timeout = 600;
    };
    plugins.enabled = ["conduit_push" "operating-policy"];
    voice.gpt_live = {
      inherit (hermesSettings.voice.gpt_live) conduit_api_billing conduit_api_daily_calls;
    };
  };

  # The profile's display metadata. "Hermes-YOLO" is only a label shown in the
  # Webapp and app; it is not a permission mode and grants nothing. The
  # profile's behaviour comes from its config.yaml above. previous_names
  # records the old profile ID.
  hermesYoloProfileMeta = {
    display_name = "Hermes-YOLO";
    previous_names = ["smart"];
  };

  # Every profile uses one writable skills directory. Bundled skill sync and
  # Hub installs write to each profile's own skills path, so the default
  # profile's ~/.hermes/skills and each managed named profile's skills path
  # are symlinks to ~/.hermes/shared/skills. Managed named profiles are found
  # from the config.yaml files home.file manages, so a new one is covered
  # automatically. Activation never moves, copies or deletes skills: the
  # operator stages the shared directory and clears the old per-profile skills
  # paths before activating. Anything else at a skills path, including a
  # wrong or dangling symlink, stops activation before writeBoundary.
  sharedSkillsDir = "${config.home.homeDirectory}/.hermes/shared/skills";
  managedProfileNames = lib.unique (lib.concatMap (file: let
    found = builtins.match "\\.hermes/profiles/([^/]+)/config\\.yaml" file.target;
  in
    if found == null
    then []
    else found) (lib.attrValues config.home.file));
  profileSkillsPaths =
    ["${config.home.homeDirectory}/.hermes/skills"]
    ++ map (name: "${config.home.homeDirectory}/.hermes/profiles/${name}/skills") managedProfileNames;

  coreutils = "${pkgs.coreutils}/bin";
  # Read-only checks, shared by the check and link activation entries.
  # hermesSkillsDir PATH MASK [MODE]: PATH is a real directory owned by the
  # user with no mode bits from MASK set and, if MODE is given, a mode (as
  # printed by `stat -c %a`) exactly equal to MODE. The shared skills directory
  # must be exactly 700: private, and still readable, writable and traversable
  # by the user.
  sharedSkillsGuard = ''
    hermesSkillsFail() {
      errorEcho "Hermes shared skills: $1"
      exit 1
    }
    hermesSkillsDir() {
      local mode
      if [ -L "$1" ] || [ ! -d "$1" ]; then
        hermesSkillsFail "$1 is not a real directory"
      fi
      if [ "$(${coreutils}/stat -c %u -- "$1")" != "$(${coreutils}/id -u)" ]; then
        hermesSkillsFail "$1 is not owned by $(${coreutils}/id -un)"
      fi
      mode=$(${coreutils}/stat -c %a -- "$1")
      if (( (8#$mode & $2) != 0 )); then
        hermesSkillsFail "$1 has mode $mode; it must be private (e.g. 0700)"
      fi
      if [ "$#" -ge 3 ] && [ "$mode" != "$3" ]; then
        hermesSkillsFail "$1 has mode $mode; it must be exactly 0$3"
      fi
    }
    hermesSkillsCheck() {
      local link parent target
      hermesSkillsDir ${lib.escapeShellArg (dirOf sharedSkillsDir)} 8#022
      hermesSkillsDir ${lib.escapeShellArg sharedSkillsDir} 8#077 700
      for link in ${lib.escapeShellArgs profileSkillsPaths}; do
        if [ -L "$link" ]; then
          if ! IFS= read -r -d "" target < <(${coreutils}/readlink -z -- "$link") || [ "$target" != ${lib.escapeShellArg sharedSkillsDir} ]; then
            hermesSkillsFail "$link is a symlink, but not to ${sharedSkillsDir}"
          fi
        elif [ -e "$link" ]; then
          hermesSkillsFail "$link exists; migrate it to ${sharedSkillsDir} and remove it first"
        fi
        parent=$(${coreutils}/dirname -- "$link")
        if [ -L "$parent" ] || { [ -e "$parent" ] && [ ! -d "$parent" ]; }; then
          hermesSkillsFail "$parent is not a real directory"
        fi
      done
    }
  '';
in {
  imports = [hermes-agent.homeManagerModules.default];

  # The `hermes` CLI on the interactive PATH, sharing the service's state.
  programs.hermes-agent.enable = true;

  services.hermes-agent = {
    enable = true;
    gateway.enable = true;

    # Only stamp the release version when the source matches the lock.
    package =
      if releaseVersion != null && (hermes-agent.rev or null) == hermesPin.locked.rev
      then upstreamPackage.override {version = builtins.head releaseVersion;}
      else upstreamPackage;

    environmentFiles = ["${config.home.homeDirectory}/.config/hermes/secrets.env"];

    settings = {
      dashboard = {
        # Trust only the reverse proxy (Caddy) for forwarded headers. Rootless
        # Docker containers reach the host from 10.0.0.163, not a bridge IP.
        trusted_proxies = ["10.0.0.163"];
      };

      # The gateway serves the Webapp. The public URL stays in the untracked
      # environment file; Nix emits the literal placeholder for Hermes to
      # resolve from the service environment.
      webapp = {
        enabled = true;
        host = "0.0.0.0";
        port = 9119;
        public_url = "\${HERMES_DASHBOARD_PUBLIC_URL}";
      };

      # The admin ID stays in the untracked environment file; Nix emits the
      # literal placeholder for Hermes to resolve from the service environment.
      gateway.platforms.telegram.extra.allow_admin_from = ["\${HERMES_TELEGRAM_ADMIN_ID}"];

      # ChatGPT subscription through the Codex OAuth client.
      model = {
        provider = "openai-codex";
        default = "gpt-6.3-astra-900k";
      };
      agent.reasoning_effort = "medium";

      # The Codex CLI runs alongside Hermes with its own login. Both rotate
      # single-use refresh tokens, so borrowing ~/.codex/auth.json would let
      # either program log the other out.
      auth.adopt_external_logins = false;

      # Every flagged command waits for a yes/no in Telegram rather than an
      # auxiliary model's judgment, since this agent holds root on two hosts.
      # The deny globs block the coding agents' permission bypasses and force
      # pushes outright, including when typed into tmux via send-keys.
      approvals = {
        mode = "manual";
        deny = [
          "*dangerously-skip-permissions*"
          "*dangerously-bypass-approvals-and-sandbox*"
          "*codex*--yolo*"
          "*git push*--force*"
        ];
      };

      terminal.backend = "local";

      # The activation merge replaces lists rather than appending to them, so
      # this restates the plugins already enabled on the host.
      plugins.enabled = [
        "google"
        "hermes-mobile-app-connector"
        "qqbot"
        "weixin"
        "conduit_push"
        "operating-policy"
      ];

      # File-tool edits to the operating policy need a human approval.
      security.protected_instruction_extra_patterns = ["OPERATING.md"];
    };
  };

  home = {
    # JSON is valid YAML.
    file = {
      ".hermes/profiles/hermes-yolo/config.yaml".text = builtins.toJSON hermesYoloProfile;
      ".hermes/profiles/hermes-yolo/profile.yaml".text = builtins.toJSON hermesYoloProfileMeta;
      ".hermes/profiles/hermes-yolo/.managed".text = "home-manager";

      # Both profiles link the same plugin under its manifest name.
      ".hermes/plugins/operating-policy".source = ./operating-policy;
      ".hermes/profiles/hermes-yolo/plugins/operating-policy".source = ./operating-policy;

      # The old smart profile's state.db and SOUL.md still identify it, so park
      # its gateway with this marker instead of deleting the profile's data.
      ".hermes/profiles/smart/gateway.parked".text = "";
    };

    activation = {
      # A managed Hermes home refuses to start unless these state directories
      # already exist and are writable (MANAGED_REQUIRED_SUBDIRS upstream).
      # `mkdir -p -m` leaves existing directories and their modes untouched.
      hermesYoloProfileState = lib.hm.dag.entryBetween ["linkGeneration"] ["writeBoundary"] ''
        run ${pkgs.coreutils}/bin/mkdir -p -m 0700 ${lib.concatMapStringsSep " " (d: lib.escapeShellArg "${config.home.homeDirectory}/.hermes/profiles/hermes-yolo/${d}") [
          "cron"
          "sessions"
          "logs"
          "memories"
        ]}
      '';

      # Validate every skills path and the shared target before any writes. These
      # checks are read-only, so they also run (and can fail) in a dry run.
      hermesSharedSkillsCheck = lib.hm.dag.entryBefore ["writeBoundary"] ''
        ${sharedSkillsGuard}
        hermesSkillsCheck
      '';

      # Create only the missing links; an exact existing link is left alone. The
      # checks rerun first in case anything changed since the check entry. After
      # linkGeneration, each managed profile's directory exists, and `ln -sT`
      # refuses to replace or descend into anything that appeared since.
      hermesSharedSkillsLinks = lib.hm.dag.entryAfter ["linkGeneration" "hermesSharedSkillsCheck"] ''
        hermesSkillsCheck
        for link in ${lib.escapeShellArgs profileSkillsPaths}; do
          if [ ! -L "$link" ]; then
            run ${coreutils}/ln -sT -- ${lib.escapeShellArg sharedSkillsDir} "$link"
          fi
        done
      '';
    };
  };

  systemd.user.services.hermes-agent = {
    # Activation writes config.yaml, not the unit, so a settings change alone
    # would not restart the gateway. Hashing the Webapp settings into the unit
    # makes a change to them restart it on switch.
    Unit.X-Restart-Triggers = [
      (builtins.hashString "sha256" (builtins.toJSON hermesSettings.webapp))
    ];
    Service = adminAgentService;
  };
}
