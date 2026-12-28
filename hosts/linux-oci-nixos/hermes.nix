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
  # Two forms of the line are accepted: v1.1.1 passes _ctx_len, v1.0.8 does not.
  # The venv's site-packages/agent is a symlink to the sealed package, so it is
  # replaced by a directory linking every original child except
  # system_prompt.py (rewritten from the original) and __pycache__. The sealed
  # source is never modified. Remove this override once upstream emits the
  # plugin blocks immediately before the timestamp line; confirm by checking
  # that tests/test_operating_policy.py passes against the unpatched package.
  promptOrderFix = ''
    pluginLineOld='    volatile_parts.extend(_plugin_section_blocks(_frozen_plugin_prompt_sections(agent), "after_memory"))'
    pluginLineNew='    volatile_parts.extend(_plugin_section_blocks(_frozen_plugin_prompt_sections(agent, _ctx_len), "after_memory"))'
    timestampLine='    volatile_parts.append(_timestamp_line(agent))'
    for agentDir in "$out"/lib/python*/site-packages/agent; do
      if [ ! -L "$agentDir" ]; then
        echo "hermes prompt-order fix: $agentDir is not a symlink" >&2
        exit 1
      fi
      sealed=$(readlink -f "$agentDir")
      if [ "$(grep -cFx -e "$pluginLineOld" -e "$pluginLineNew" "$sealed/system_prompt.py")" != 1 ] ||
        [ "$(grep -cFx -e "$timestampLine" "$sealed/system_prompt.py")" != 1 ]; then
        echo "hermes prompt-order fix: expected one plugin line and one timestamp line" >&2
        exit 1
      fi
      pluginLine=$(grep -Fx -e "$pluginLineOld" -e "$pluginLineNew" "$sealed/system_prompt.py")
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

  # Agent settings only. Keep gateway, dashboard and Webapp in the service.
  sharedSettings = {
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

    terminal = {
      backend = "local";
      timeout = 600;
    };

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
    # Hermes #137475: the Codex search-only marker displaces keyless extraction.
    plugins.disabled = ["web-openai-native"];

    # Protect instruction edits through file tools, not shell writes.
    security.protected_instruction_files = true;
    security.protected_instruction_extra_patterns = ["OPERATING.md"];
  };

  # Keep the default approval policy except for these two explicit overrides.
  # JSON preserves "off" as a string. Auth still falls back to the root login.
  hermesYoloProfile = lib.recursiveUpdate sharedSettings {
    approvals =
      hermesSettings.approvals
      // {
        mode = "off";
        deny = [];
      };
    # These guards are contributed by hermes-conduit.nix, not sharedSettings.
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

  # Every gateway adapter name. Coach lists them all for two reasons: a platform
  # missing from platform_toolsets falls back to its default tools, and the
  # inherited environment can enable an adapter (as it does Telegram) unless
  # that platform is explicitly disabled. Add new upstream adapters here.
  coachGatewayPlatforms = [
    "telegram"
    "discord"
    "whatsapp"
    "whatsapp_cloud"
    "slack"
    "signal"
    "mattermost"
    "matrix"
    "email"
    "sms"
    "api_server"
    "webhook"
    "msgraph_webhook"
    "bluebubbles"
    "relay"
  ];
  # Not gateway adapters, so these only need their default tools removed.
  coachLocalPlatforms = ["local" "cli" "desktop" "tui" "cron" "webapp" "web" "acp"];

  # Coach is conversation-only: no toolsets, no automatic memory or skill
  # upkeep, and only the policy and push plugins. It names what it takes from
  # sharedSettings so later shared settings do not reach it by default.
  # Approvals keep the default profile's deny rules, with the mode pinned.
  hermesCoachProfile = {
    inherit (sharedSettings) model auth security;
    agent = {
      inherit (sharedSettings.agent) reasoning_effort;
      coding_context = "off";
      # Empty platform toolsets alone still expose the Conduit plugin and
      # tool_call, so these toolsets are also disabled by name.
      disabled_toolsets = ["conduit" "conduit_rooms" "catalog" "desktop_ui" "project"];
    };
    approvals = hermesSettings.approvals // {mode = "manual";};
    # These guards are contributed by hermes-conduit.nix, not sharedSettings.
    voice.gpt_live = {
      inherit (hermesSettings.voice.gpt_live) conduit_api_billing conduit_api_daily_calls;
    };
    plugins = {
      inherit (sharedSettings.plugins) disabled;
      enabled = ["operating-policy" "conduit_push"];
    };
    toolsets = [];
    platform_toolsets = lib.genAttrs (coachGatewayPlatforms ++ coachLocalPlatforms) (_: []);
    gateway.platforms = lib.genAttrs coachGatewayPlatforms (_: {enabled = false;});
    auxiliary.background_review.enabled = false;
    curator.enabled = false;
    memory = {
      memory_enabled = false;
      user_profile_enabled = false;
      write_approval = true;
    };
    skills = {
      write_approval = true;
      project_discovery = false;
      inline_shell = false;
    };
  };

  hermesCoachProfileMeta.display_name = "Coach";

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

    settings = lib.recursiveUpdate sharedSettings {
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

      # Coach links the same policy plugin. Its private SOUL.md is installed by
      # hand. Neither the build nor activation requires it, so the operator must
      # check that it is in place before using the profile.
      ".hermes/profiles/coach/config.yaml".text = builtins.toJSON hermesCoachProfile;
      ".hermes/profiles/coach/profile.yaml".text = builtins.toJSON hermesCoachProfileMeta;
      ".hermes/profiles/coach/.managed".text = "home-manager";
      ".hermes/profiles/coach/plugins/operating-policy".source = ./operating-policy;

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

      # Coach needs the same state directories before its first start. Its parent
      # is created first because `mkdir -p -m` ignores the mode for parents.
      hermesCoachProfileState = lib.hm.dag.entryBetween ["linkGeneration"] ["writeBoundary"] ''
        run ${pkgs.coreutils}/bin/mkdir -p -m 0700 ${lib.escapeShellArg "${config.home.homeDirectory}/.hermes/profiles/coach"}
        run ${pkgs.coreutils}/bin/mkdir -p -m 0700 ${lib.concatMapStringsSep " " (d: lib.escapeShellArg "${config.home.homeDirectory}/.hermes/profiles/coach/${d}") [
          "cron"
          "sessions"
          "logs"
          "memories"
        ]}
      '';

      # Validate every skills path and the shared target before any writes. These
      # checks are read-only, so they also run (and can fail) in a dry run.
      # An existing Coach directory must already be a real, user-owned directory
      # with mode 0700; an unsafe one is rejected, never chmodded.
      hermesSharedSkillsCheck = lib.hm.dag.entryBefore ["writeBoundary"] ''
        ${sharedSkillsGuard}
        hermesSkillsCheck
        coachDir=${lib.escapeShellArg "${config.home.homeDirectory}/.hermes/profiles/coach"}
        if [ -L "$coachDir" ] || [ -e "$coachDir" ]; then
          hermesSkillsDir "$coachDir" 8#077 700
        fi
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
    # The Coach config is hashed too, so deploying Coach, or changing its config
    # later, restarts this existing gateway service and interrupts the other
    # profiles it serves.
    Unit.X-Restart-Triggers = [
      (builtins.hashString "sha256" (builtins.toJSON hermesSettings.webapp))
      (builtins.hashString "sha256" (builtins.toJSON hermesCoachProfile))
    ];
    Service = adminAgentService;
  };
}
