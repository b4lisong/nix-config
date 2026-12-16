# Conduit push plugin (conduit_push) for the Hermes gateway and dashboard.
#
# The plugin is pinned here and served from the Nix store, so its root is
# read-only. Its own update and profile-linking paths stay off because the
# Hermes module already runs the services in managed mode (HERMES_MANAGED and
# the .managed marker), which the plugin honours without CONDUIT_PUSH_MANAGED.
#
# Pairing, redaction and the other per-device preferences are runtime state
# the plugin keeps in JSON under ~/.hermes, set through `hermes conduit-push`
# or the Conduit app; config.yaml has no keys for them. This configuration
# pairs no device; that is not a guarantee about the plugin's network traffic.
{
  config,
  lib,
  pkgs,
  ...
}: let
  conduitPush = pkgs.fetchFromGitHub {
    name = "conduit_push";
    owner = "kaishi00";
    repo = "hermes-conduit-notifier";
    rev = "86427df1e7812886924e4feabb8b345e73712e16";
    hash = "sha256-Hl/MJ6F7dqMRBdNlnk1bTcjTJXYOMeXZl8Kgf5eA9dQ=";
  };

  hermesSettings = config.services.hermes-agent.settings;

  # The "smart" named profile. Its config.yaml marks the profile's identity,
  # and the .managed marker stops the app from writing to it. The dashboard
  # serves it alongside the default profile, and its auth falls back to the
  # default profile's login. It shares the default's model, deny rules,
  # external-login policy and GPT-Live billing guards. The only difference is
  # the approval mode: an auxiliary model judges flagged commands here, while
  # the default profile stays manual. The deny globs still block outright.
  smartProfile = {
    inherit (hermesSettings) model;
    auth.adopt_external_logins = hermesSettings.auth.adopt_external_logins;
    approvals = hermesSettings.approvals // {mode = "smart";};
    terminal.backend = "local";
    plugins.enabled = ["conduit_push"];
    voice.gpt_live = {
      inherit (hermesSettings.voice.gpt_live) conduit_api_billing conduit_api_daily_calls;
    };
  };
in {
  # JSON is valid YAML.
  home.file = {
    ".hermes/profiles/smart/config.yaml".text = builtins.toJSON smartProfile;
    ".hermes/profiles/smart/.managed".text = "home-manager";
    ".hermes/profiles/smart/plugins/nix-managed-conduit_push".source = conduitPush;
  };

  # A managed Hermes home refuses to start unless these state directories
  # already exist and are writable (MANAGED_REQUIRED_SUBDIRS upstream).
  # `mkdir -p -m` leaves existing directories and their modes untouched.
  home.activation.hermesSmartProfileState = lib.hm.dag.entryBetween ["linkGeneration"] ["writeBoundary"] ''
    run ${pkgs.coreutils}/bin/mkdir -p -m 0700 ${lib.concatMapStringsSep " " (d: lib.escapeShellArg "${config.home.homeDirectory}/.hermes/profiles/smart/${d}") [
      "cron"
      "sessions"
      "logs"
      "memories"
    ]}
  '';

  services.hermes-agent = {
    # The link is named nix-managed-<name>; Hermes enables plugins by the
    # manifest name, which is also conduit_push.
    extraPlugins = [conduitPush];

    settings = {
      # The activation merge replaces lists rather than appending to them, so
      # this restates the plugins already enabled on the host.
      plugins.enabled = [
        "google"
        "hermes-mobile-app-connector"
        "qqbot"
        "weixin"
        "conduit_push"
      ];

      # GPT-Live from Conduit requests ChatGPT subscription access through the
      # existing openai-codex login, subject to the account's eligibility; this
      # does not guarantee subscription billing. API-key billing stays off on
      # both of the plugin's gates: the switch must be literally true to allow
      # it, and a daily cap of 0 refuses any API-billed call.
      voice.gpt_live = {
        conduit_api_billing = false;
        conduit_api_daily_calls = 0;
      };
    };
  };
}
