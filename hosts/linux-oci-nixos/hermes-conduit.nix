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
{pkgs, ...}: let
  conduitPush = pkgs.fetchFromGitHub {
    name = "conduit_push";
    owner = "kaishi00";
    repo = "hermes-conduit-notifier";
    rev = "86427df1e7812886924e4feabb8b345e73712e16";
    hash = "sha256-Hl/MJ6F7dqMRBdNlnk1bTcjTJXYOMeXZl8Kgf5eA9dQ=";
  };
in {
  # The hermes-yolo and default profiles link the same package. Match the
  # manifest basename here because the dashboard rejects a shared alias when
  # scanning both roots.
  home.file.".hermes/profiles/hermes-yolo/plugins/conduit_push".source = conduitPush;

  services.hermes-agent = {
    # The default profile's link is named nix-managed-<name>; Hermes enables
    # plugins by the manifest name, which is also conduit_push.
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
