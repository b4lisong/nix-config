/*
`modules/nixos/default.nix`
System-level configuration common to all NixOS hosts
Extends base system configuration in `modules/base.nix`

This module provides Linux-specific system configuration that applies
to all NixOS hosts, serving as the counterpart to `modules/darwin/default.nix`.
It focuses on essential NixOS system services, security, and optimization.
*/
{
  config,
  lib,
  pkgs,
  myvars,
  ...
}: {
  # Add `~/.local/bin` to PATH for user-installed binaries
  environment.localBinInPath = true;

  # Nix configuration optimizations (extends base.nix settings)
  nix = {
    settings = {
      # Binary cache configuration for faster builds
      substituters = lib.mkAfter [
        "https://nix-community.cachix.org"
      ];
      trusted-public-keys = lib.mkAfter [
        "nix-community.cachix.org-1:mB9FSh9qf2dCimXuKWsyFQjy8Z8QK7k+j9YQjKtXHOM="
      ];

      # Optimize store and enable auto-optimise
      auto-optimise-store = true;
    };

    # Automatic garbage collection
    gc = {
      automatic = true;
      dates = "weekly";
      options = "--delete-older-than 30d";
    };
  };

  # Security configuration
  security = {
    # Enable AppArmor for additional security
    apparmor = {
      enable = true;
      killUnconfinedConfinables = true;
    };

    # Configure polkit for privilege escalation
    polkit.enable = true;

    # Harden the system
    protectKernelImage = true;

    # u2f keys
    pam = {
      services = {
        login.u2fAuth = true;
        sudo.u2fAuth = true;
      };
      u2f = {
        enable = true;
        settings = {
          interactive = true;
          cue = true;
          origin = "pam://yubi";
          authfile = pkgs.writeText "u2f-mappings" (lib.concatStrings [
            "${myvars.user.username}"
            ":adltjMOL6x4SBGqUPM8PF7DLq/9fNoRMt5/kGiU8aMbYJ+IXZUDZRWecFqQZvdBQCyU7umBC655UHQiswiPzgw==,kU+6Jss9jORB+U7Fq/pUTP3kCVB9jxRE/8Dg2vsfMYQ778buZIR+e7ZdB5cVPtNzLTi9rbC9rBNhIV8qHZhqTw==,es256,+presence"
          ]);
        };
      };
    };
  };

  # System services
  services = {
    openssh.enable = lib.mkDefault true;

    # Log management
    journald = {
      extraConfig = ''
        SystemMaxUse=1G
        SystemMaxFiles=5
        RuntimeMaxUse=100M
      '';
    };

    # DNS resolution
    resolved = {
      enable = true;
      settings.Resolve = {
        DNSSEC = "true";
        Domains = ["~."];
        FallbackDNS = ["1.1.1.1" "8.8.8.8"];
      };
    };

    # Firmware updates for supported hardware
    fwupd.enable = true;

    # Disk optimization
    fstrim.enable = true;
  };

  # While root's /var/lib/nixos-upgrade-hold exists, unattended upgrades neither run
  # nor get scheduled, also after a reboot. The marker does not stop an upgrade that
  # is already running, nor a manual nixos-rebuild. The release guard requires it on
  # every host that tracks `deploy`; see docs/release-promotion.md.
  systemd = let
    ConditionPathExists = "!/var/lib/nixos-upgrade-hold";
  in
    lib.mkIf config.system.autoUpgrade.enable {
      services.nixos-upgrade.unitConfig = {inherit ConditionPathExists;};
      timers.nixos-upgrade.unitConfig = {inherit ConditionPathExists;};
    };

  # Network configuration
  networking = {
    # Enable strict reverse path filtering
    firewall = {
      enable = lib.mkDefault true;
      allowPing = true;
      logReversePathDrops = true;
    };

    # Modern network stack
    useNetworkd = lib.mkDefault true;
  };

  # Console and boot configuration
  console = {
    earlySetup = true;
    # Use terminus font for better readability on Pi displays
    font = lib.mkDefault "Lat2-Terminus16";
  };

  # Power management
  powerManagement = {
    enable = true;
    cpuFreqGovernor = lib.mkDefault "ondemand";
  };

  # Hardware optimization
  hardware = {
    enableRedistributableFirmware = true;
    enableAllFirmware = false; # Only enable redistributable firmware by default
  };

  # Localization
  i18n = {
    defaultLocale = lib.mkDefault "en_US.UTF-8";
    supportedLocales = [
      "en_US.UTF-8/UTF-8"
    ];
  };

  # Timezone (can be overridden by hosts)
  time.timeZone = lib.mkDefault "UTC";

  # System packages for all NixOS hosts
  environment.systemPackages = with pkgs; [
    # System administration
    htop
    iotop
    lsof
    psmisc

    # Network debugging
    tcpdump
    ethtool

    # File system tools
    dosfstools
    ntfs3g

    # Archive tools
    unzip
    zip

    # Text processing
    less
    more

    # System information
    inxi
    usbutils
    pciutils
  ];

  # Kernel configuration
  boot = {
    # Match the default that Nixpkgs 26.11 adopts. Forcing a root pool import
    # can mount a pool another system still has active, so upstream recommends
    # false. Hosts that genuinely need a forced import override this; the only
    # ZFS host here (linux-nas) already sets it explicitly.
    zfs.forceImportRoot = lib.mkDefault false;

    # Enable sysrq key for emergency situations
    kernel.sysctl = {
      "kernel.sysrq" = 1;
      # Network security
      "net.ipv4.conf.default.rp_filter" = 1;
      "net.ipv4.conf.all.rp_filter" = 1;
      "net.ipv4.icmp_echo_ignore_broadcasts" = 1;
      "net.ipv4.icmp_ignore_bogus_error_responses" = 1;
      # BBR congestion control (needs the tcp_bbr module below)
      "net.core.default_qdisc" = "fq";
      "net.ipv4.tcp_congestion_control" = "bbr";
    };

    # Kernel modules for common hardware
    kernelModules = [
      "tcp_bbr" # Better congestion control
    ];
  };

  # User configuration defaults
  users = {
    # Authorize the primary user's SSH key on every NixOS host.
    users.${myvars.user.username}.openssh.authorizedKeys.keys = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICNBEKkYPumCLWgGGgvJ6Gr9FPtF8i1U5TBB2IrJnFV9"
    ];

    # Enable mutable users for easier initial setup and password management
    mutableUsers = lib.mkDefault true;

    # Default shell
    defaultUserShell = pkgs.zsh;
  };

  # Enable zsh system-wide
  programs.zsh.enable = true;

  # Documentation
  documentation = {
    # Enable man pages
    man.enable = true;
    # Disable info pages to save space (can be enabled per-host if needed)
    info.enable = false;
    # Disable nixos manual for headless systems (can be enabled per-host)
    nixos.enable = lib.mkDefault false;
  };
}
