{
  lib,
  pkgs,
  pkgs-unstable,
  myvars,
  ...
}: {
  # Import user configuration layers for cloud server setup
  imports = [
    # Core profile with essential CLI tools
    ../../home/profiles/base

    # TUI profile for headless cloud server
    ../../home/profiles/tui

    # Docker role for container management
    ../../home/roles/docker

    # Hermes Agent gateway, administering this host and the NAS
    ./hermes.nix

    # Conduit push plugin for Hermes
    ./hermes-conduit.nix
  ];

  # Home Manager configuration
  home = {
    username = myvars.user.username;
    homeDirectory = lib.mkForce "/home/${myvars.user.username}";

    # Host-specific packages for cloud server
    packages = with pkgs; [
      # System monitoring and diagnostics
      smartmontools

      # Additional cloud server utilities
      gh # GitHub CLI, used to manage Actions workflows and pull requests
      python3

      # Codex CLI from the host overlay
      codex

      # Antigravity CLI (agy), source pinned in agy.json by update-oci-tools.yml
      (pkgs-unstable.antigravity-cli.overrideAttrs (old: {
        passthru = old.passthru // {sources = lib.importJSON ./agy.json;};
      }))
    ];

    sessionVariables = {
      DOCKER_HOST = "unix:///run/user/1000/docker.sock";
    };
  };

  programs = {
    ssh.settings.${myvars.hosts.nas.hostname} = {
      ControlMaster = "auto";
      ControlPath = "/run/user/%i/ssh-%C";
      ControlPersist = "10m";
    };

    # Cloud server specific shell configuration
    zsh = {
      shellAliases = {
        # Network utilities
        myip = "curl -s ifconfig.me";
        localip = "ip route get 1 | head -1 | cut -d' ' -f7";
      };
    };

    # Starship prompt customization for cloud server
    starship = {
      settings = {
        # Show memory usage for cloud server monitoring
        memory_usage = {
          disabled = false;
          threshold = 70;
          format = "[$symbol$ram]($style) ";
          symbol = "RAM ";
        };

        # Always show hostname for cloud server identification
        hostname.disabled = false;
      };
    };
  };

  # This value determines the Home Manager release that your
  # configuration is compatible with. Don't change this after
  # the initial installation.
  home.stateVersion = "25.05";
}
