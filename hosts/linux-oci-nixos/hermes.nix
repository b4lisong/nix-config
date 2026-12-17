# Hermes Agent gateway, run as the primary user.
#
# Secrets stay out of this public repo. ~/.config/hermes/secrets.env (mode
# 0600, created by hand) holds:
#   TELEGRAM_BOT_TOKEN      from @BotFather
#   TELEGRAM_ALLOWED_USERS  numeric Telegram user ID(s)
# The model login is not an env var: `hermes auth add openai-codex` stores it
# in ~/.hermes/auth.json, which activation never overwrites.
#
# The agent's standing instructions, ~/.hermes/SOUL.md, are deliberately
# unmanaged: they change often while tuning the agent, and describe this
# infrastructure in more detail than belongs in a public repo. The hard limits
# (approvals, deny rules) live in `settings` below and stay declarative.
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
  upstreamPackage = hermes-agent.packages.${pkgs.stdenv.hostPlatform.system}.default;

  # The module hardens its units for an agent that should not escalate. This
  # one is meant to administer the host, so three settings are relaxed on both
  # units that run agents: the gateway (Telegram chats) and the backend, which
  # spawns the agent workers for dashboard chats.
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
  # to it. The dashboard serves it alongside the default profile, and its auth
  # falls back to the default profile's login. It shares the default's model,
  # external-login policy and GPT-Live billing guards (the guards and the
  # conduit_push plugin come from hermes-conduit.nix). By the operator's
  # policy, its approvals start from the default's but turn command approval
  # off (the string "off"; JSON keeps it from becoming a YAML boolean) and
  # empty the deny list, so the default profile's deny globs do not apply here.
  # protected_instruction_files keeps a human approval on file-tool edits to
  # agent instruction files; it does not cover writes made through the shell.
  # Commands run on the local backend with a 600-second timeout. Its plugin
  # list also differs: it enables only conduit_push.
  hermesYoloProfile = {
    inherit (hermesSettings) model;
    auth.adopt_external_logins = hermesSettings.auth.adopt_external_logins;
    approvals =
      hermesSettings.approvals
      // {
        mode = "off";
        deny = [];
      };
    security.protected_instruction_files = true;
    terminal = {
      backend = "local";
      timeout = 600;
    };
    plugins.enabled = ["conduit_push"];
    voice.gpt_live = {
      inherit (hermesSettings.voice.gpt_live) conduit_api_billing conduit_api_daily_calls;
    };
  };

  # The profile's display metadata. "Hermes-YOLO" is only a label shown in the
  # dashboard and app; it is not a permission mode and grants nothing. The
  # profile's behaviour comes from its config.yaml above. previous_names
  # records the old profile ID.
  hermesYoloProfileMeta = {
    display_name = "Hermes-YOLO";
    previous_names = ["smart"];
  };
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

    backend = {
      mode = "dashboard";
      host = "0.0.0.0";
      port = 9119;
    };

    environmentFiles = ["${config.home.homeDirectory}/.config/hermes/secrets.env"];

    settings = {
      dashboard = {
        # Trust only the reverse proxy (Caddy) for forwarded headers. Rootless
        # Docker containers reach the host from 10.0.0.163, not a bridge IP.
        trusted_proxies = ["10.0.0.163"];
      };

      # The admin ID stays in the untracked environment file; Nix emits the
      # literal placeholder for Hermes to resolve from the service environment.
      gateway.platforms.telegram.extra.allow_admin_from = ["\${HERMES_TELEGRAM_ADMIN_ID}"];

      # ChatGPT subscription through the Codex OAuth client.
      model = {
        provider = "openai-codex";
        default = "gpt-6.2-sol";
      };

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
    };
  };

  # JSON is valid YAML.
  home.file = {
    ".hermes/profiles/hermes-yolo/config.yaml".text = builtins.toJSON hermesYoloProfile;
    ".hermes/profiles/hermes-yolo/profile.yaml".text = builtins.toJSON hermesYoloProfileMeta;
    ".hermes/profiles/hermes-yolo/.managed".text = "home-manager";

    # The old smart profile's state.db and SOUL.md still identify it, so park
    # its gateway with this marker instead of deleting the profile's data.
    ".hermes/profiles/smart/gateway.parked".text = "";
  };

  # A managed Hermes home refuses to start unless these state directories
  # already exist and are writable (MANAGED_REQUIRED_SUBDIRS upstream).
  # `mkdir -p -m` leaves existing directories and their modes untouched.
  home.activation.hermesYoloProfileState = lib.hm.dag.entryBetween ["linkGeneration"] ["writeBoundary"] ''
    run ${pkgs.coreutils}/bin/mkdir -p -m 0700 ${lib.concatMapStringsSep " " (d: lib.escapeShellArg "${config.home.homeDirectory}/.hermes/profiles/hermes-yolo/${d}") [
      "cron"
      "sessions"
      "logs"
      "memories"
    ]}
  '';

  systemd.user.services.hermes-agent.Service = adminAgentService;
  systemd.user.services.hermes-backend.Service = adminAgentService;
}
