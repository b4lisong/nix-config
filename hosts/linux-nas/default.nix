{
  config,
  lib,
  pkgs,
  pkgs-unstable,
  myvars,
  ...
}: {
  imports = [
    ./hardware-configuration.nix
    # Docker support (rootless only; the rootful daemon stays disabled)
    ../../modules/nixos/docker.nix
  ];
  # NOTE: other imports are now handled by the outputs system

  # libvirtd pulls in cloud-hypervisor via virtchd (GHSA-v7p5-939x-236r).
  # Remove this overlay once stable ships a patched version.
  nixpkgs.overlays = [
    (_final: _prev: {
      inherit (pkgs-unstable) cloud-hypervisor;
    })
  ];

  # Boot configuration for ZFS root with legacy GRUB
  boot = {
    supportedFilesystems = ["zfs"];
    zfs.forceImportRoot = false;
    loader.grub = {
      enable = true;
      zfsSupport = true;
      efiSupport = false;
      device = "/dev/disk/by-id/usb-HP_iLO_Internal_SD-CARD_000002660A01-0:0"; # Internal SD card for bootloader (HP MicroServer Gen8 workaround)
    };
    # Bare-metal hardware configuration
    initrd.availableKernelModules = ["ehci_pci" "ahci" "ata_piix" "uhci_hcd" "xhci_pci_renesas" "usbhid" "usb_storage" "sd_mod"];
    kernelModules = ["kvm-intel"]; # Change to "kvm-amd" if using AMD host

    # ZFS ARC memory limits and performance tuning for KVM hypervisor with 16GB RAM
    extraModprobeConfig = ''
      options zfs zfs_arc_max=4294967296
      options zfs zfs_arc_min=1073741824

      # ZFS performance optimization based on test results
      options zfs zfs_vdev_max_active=3000
      options zfs zfs_top_maxinflight=320
      options zfs zfs_prefetch_disable=0
      options zfs zfs_max_recordsize=16777216
      options zfs zfs_txg_timeout=5
      options zfs zfs_dirty_data_max_percent=25
    '';
  };

  # Memory management for KVM hypervisor with limited RAM
  zramSwap = {
    enable = true;
    memoryPercent = 25; # Conservative 4GB zram for 16GB RAM system
    algorithm = "zstd"; # Best compression ratio
    priority = 5; # Lower priority to discourage active use
  };

  # Memory management and network performance tuning
  boot.kernel.sysctl = {
    "vm.swappiness" = 10; # Prefer RAM over swap for KVM host
    "vm.dirty_background_ratio" = 5; # Reduce dirty memory pressure with ZFS ARC
    "vm.dirty_ratio" = 10; # Lower dirty memory threshold for stability

    # Network buffer optimization for high-bandwidth NAS workloads (7.5 GB/s streaming)
    "net.core.rmem_default" = 262144;
    "net.core.rmem_max" = 16777216;
    "net.core.wmem_default" = 262144;
    "net.core.wmem_max" = 16777216;
    "net.core.netdev_max_backlog" = 5000;
    "net.ipv4.tcp_rmem" = "4096 65536 16777216";
    "net.ipv4.tcp_wmem" = "4096 65536 16777216";
    "net.ipv4.tcp_congestion_control" = lib.mkDefault "cubic";

    # Allow rootless Docker to bind to privileged ports (80, 443, etc.)
    "net.ipv4.ip_unprivileged_port_start" = 80;
  };

  # NOTE: nixpkgs.hostPlatform and allowUnfree are set by the outputs system

  # Quadro P400 (Pascal) for host NVENC transcoding. 580 is the last driver
  # branch supporting Pascal, and the open kernel modules require Turing or
  # newer. The console stays on the Matrox iLO adapter, so the NVIDIA card
  # needs no modesetting.
  hardware = {
    graphics.enable = true;
    nvidia = {
      package = config.boot.kernelPackages.nvidiaPackages.legacy_580;
      open = false;
      nvidiaSettings = false;
      modesetting.enable = false;
    };
  };

  # Host-specific service configuration
  services = {
    # Selects the NVIDIA driver; X itself stays disabled.
    xserver.videoDrivers = ["nvidia"];

    # SSH configuration for remote management
    openssh.settings = {
      PermitRootLogin = lib.mkForce "no";
      PasswordAuthentication = false;
    };

    # Tailscale VPN; oci-nixos reaches this host by its MagicDNS name to push
    # backups. The firewall is disabled, so no interface rules are needed.
    tailscale.enable = true;

    # Snapshot the backup dataset so the rsync mirrors pushed into it keep a
    # history: a file deleted or corrupted at the source survives in older
    # snapshots. Sanoid takes the daily snapshot at 23:59, after the
    # oci-nixos push (03:00-03:30).
    sanoid = {
      enable = true;
      datasets."storage/backup" = {
        autosnap = true;
        autoprune = true;
        hourly = 0;
        daily = 14;
        monthly = 6;
        yearly = 0;
      };
    };

    # Samba file sharing service
    samba = {
      enable = true;
      openFirewall = false; # Firewall already configured above
      settings = {
        global = {
          "workgroup" = "WORKGROUP";
          "server string" = "NAS Server";
          "netbios name" = "nas";
          "security" = "user";
          "hosts allow" = "192.168. 10. 127.";
          "hosts deny" = "0.0.0.0/0";
          "guest account" = "nobody";
          "map to guest" = "bad user";
          # Performance and compatibility
          "server min protocol" = "SMB2";
          "deadtime" = "30";
          "use sendfile" = "yes";
          "max connections" = "10";
        };
        # NAS storage dataset shares
        "downloads" = {
          "path" = "/mnt/downloads";
          "browseable" = "yes";
          "read only" = "no";
          "guest ok" = "no";
          "create mask" = "0664";
          "directory mask" = "0775";
          "valid users" = "@nas-users";
          "force group" = "nas-users";
        };
        "media" = {
          "path" = "/mnt/media";
          "browseable" = "yes";
          "read only" = "no";
          "guest ok" = "no";
          "create mask" = "0664";
          "directory mask" = "0775";
          "valid users" = "@nas-users";
          "force group" = "nas-users";
        };
        "backup" = {
          "path" = "/mnt/backup";
          "browseable" = "yes";
          "read only" = "no";
          "guest ok" = "no";
          "create mask" = "0664";
          "directory mask" = "0775";
          "valid users" = "@nas-users";
          "force group" = "nas-users";
        };
        "app_config" = {
          "path" = "/mnt/app_config";
          "browseable" = "yes";
          "read only" = "no";
          "guest ok" = "no";
          "create mask" = "0664";
          "directory mask" = "0775";
          "valid users" = "@nas-users";
          "force group" = "nas-users";
        };
      };
    };
  };

  # Virtualization configuration
  virtualisation = {
    # Rootless Docker, run as a user service. setSocketVariable points
    # DOCKER_HOST at the socket in the user's runtime directory.
    docker.rootless = {
      enable = true;
      setSocketVariable = true;
      daemon.settings = {
        dns = ["1.1.1.1" "8.8.8.8"];
      };
    };

    # Incus virtualization
    incus = {
      enable = true;
      ui.enable = true; # Enable Incus web UI
      preseed = {
        networks = [
          {
            name = "incusbr0";
            type = "bridge";
            config = {
              "ipv4.address" = "10.0.100.1/24";
              "ipv4.nat" = "true";
            };
          }
        ];
        storage_pools = [
          {
            name = "zfs-incus";
            driver = "zfs";
            config = {
              source = "rpool/incus";
            };
          }
        ];
        profiles = [
          {
            name = "default";
            devices = {
              eth0 = {
                name = "eth0";
                network = "incusbr0";
                type = "nic";
              };
              root = {
                path = "/";
                pool = "zfs-incus";
                type = "disk";
              };
            };
          }
        ];
      };
    };

    # Libvirtd support for virt-manager
    # Note: OVMF images are now available by default in NixOS 25.11+
    libvirtd = {
      enable = true;
      qemu = {
        package = pkgs.qemu_kvm;
      };
    };
  };

  # Storage performance optimization
  services.udev.extraRules = ''
    # Enable write cache for spinning drives (rotational=1)
    ACTION=="add|change", KERNEL=="sd[a-z]", ATTR{queue/rotational}=="1", RUN+="${pkgs.hdparm}/bin/hdparm -W1 /dev/$kernel"
    # Enable write cache for SSDs (rotational=0)
    ACTION=="add|change", KERNEL=="sd[a-z]", ATTR{queue/rotational}=="0", RUN+="${pkgs.hdparm}/bin/hdparm -W1 /dev/$kernel"

    # I/O Scheduler optimization for ZFS drives (set to 'none' for better ZFS performance)
    ACTION=="add|change", ENV{ID_SERIAL}=="WDC_WDS500G1R0A-68A4W0_2041DA803271", ATTR{queue/scheduler}="none"
    ACTION=="add|change", ENV{ID_SERIAL}=="ST4000VN006-3CW104_ZW6034KJ", ATTR{queue/scheduler}="none"
    ACTION=="add|change", ENV{ID_SERIAL}=="Hitachi_HDS5C4040ALE630_PL1321LAG349UH", ATTR{queue/scheduler}="none"
    ACTION=="add|change", ENV{ID_SERIAL}=="ST4000VN006-3CW104_ZW60VLBG", ATTR{queue/scheduler}="none"
    ACTION=="add|change", ENV{ID_SERIAL}=="ST4000VN006-3CW104_ZW61YBDS", ATTR{queue/scheduler}="none"

    # Keep mq-deadline scheduler for SD cards (better for flash storage)
    ACTION=="add|change", ENV{ID_SERIAL}=="HP_iLO_Internal_SD-CARD_000002660A01", ATTR{queue/scheduler}="mq-deadline"
  '';

  systemd = {
    # Preserve real client IPs on published ports, matching oci-nixos. The
    # default "builtin" port driver rewrites the source address to the network
    # gateway; slirp4netns keeps it, at lower throughput.
    user.services.docker.environment.DOCKERD_ROOTLESS_ROOTLESSKIT_PORT_DRIVER = "slirp4netns";

    services = {
      # Set permissions on NAS storage datasets after mount
      nas-storage-permissions = {
        description = "Set permissions on NAS storage datasets";
        after = ["zfs-mount.service"];
        wantedBy = ["multi-user.target"];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
        };
        script = ''
          # Set ownership and permissions for storage datasets
          ${pkgs.coreutils}/bin/chown root:nas-users /mnt/app_config /mnt/media /mnt/backup
          ${pkgs.coreutils}/bin/chmod 2775 /mnt/app_config /mnt/media /mnt/backup
        '';
      };

      # Target directory for the oci-nixos backup push. Created by a unit that
      # requires the mount rather than by tmpfiles: /mnt/backup is mounted with
      # nofail, and a directory created on the root filesystem would silently
      # receive backups. Mode 0700 because /mnt/backup is shared over Samba to
      # nas-users and the backup contains secrets.
      oci-nixos-backup-dir = {
        description = "Create the oci-nixos backup directory";
        after = ["zfs-mount.service" "nas-storage-permissions.service"];
        wantedBy = ["multi-user.target"];
        unitConfig.RequiresMountsFor = "/mnt/backup";
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
        };
        script = ''
          ${pkgs.coreutils}/bin/mkdir -p /mnt/backup/systems/server
          ${pkgs.coreutils}/bin/install -d -m 0700 -o ${myvars.user.username} -g users /mnt/backup/systems/server/oci-nixos
        '';
      };

      # Set up Samba users after samba service starts
      samba-user-setup = {
        description = "Set up Samba users";
        after = ["samba-smbd.service"];
        wantedBy = ["multi-user.target"];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
        };
        script = ''
          # Add service user to Samba user database if not already present
          if ! ${pkgs.samba}/bin/pdbedit -L | ${pkgs.gnugrep}/bin/grep -q "^nas-user:"; then
            echo "Setting up Samba service user: nas-user"
            # Note: This creates the user but requires manual password setup
            # Run: sudo smbpasswd -a nas-user
            ${pkgs.samba}/bin/pdbedit -a -u nas-user -t || true
          fi

          # Also add main user to Samba user database if not already present
          if ! ${pkgs.samba}/bin/pdbedit -L | ${pkgs.gnugrep}/bin/grep -q "^${myvars.user.username}:"; then
            echo "Setting up Samba user: ${myvars.user.username}"
            # Note: This creates the user but requires manual password setup
            # Run: sudo smbpasswd -a ${myvars.user.username}
            ${pkgs.samba}/bin/pdbedit -a -u ${myvars.user.username} -t || true
          fi
        '';
      };
    };
  };

  # Network configuration - Simple bridge setup
  networking = {
    # Host identification
    hostName = myvars.hosts.nas.hostname;
    # Required for ZFS - matches system hostId
    hostId = "8425e349";

    # Disable NetworkManager in favor of simple bridge configuration
    networkmanager.enable = false;
    # Use systemd-networkd for bridge management
    useNetworkd = true;
    # Required for Incus networking
    nftables.enable = true;
    # Disable firewall for simplified setup (local network only)
    firewall.enable = false;

    # Create bridge interface with NixOS
    bridges.br0 = {
      interfaces = ["eno1"];
    };

    # Configure bridge with DHCP
    interfaces.br0 = {
      useDHCP = true;
    };
  };

  environment = {
    systemPackages = with pkgs; [
      # NAS-specific tools
      iotop # I/O monitoring
      ncdu # Disk usage analyzer
      rsync # File synchronization
      rclone # Cloud storage sync
      ffmpeg # Media transcoding (NVENC)
      # Disk performance
      zfs
      fio
      sysstat
      hdparm
      smartmontools
      nvme-cli
      btop
      util-linux
      gptfdisk
      # System administration
      htop
      tmux
      tree
      wget
      curl
      # Virtualization packages
      qemu_kvm # qemu-kvm equivalent
      virt-manager # virt-manager (same name)
      libvirt # libvirt-clients equivalent
      bridge-utils # bridge-utils (same name)
    ];
  };

  programs = {
    dconf.enable = true; # Enable dconf for GNOME/GTK application settings
    # GnuPG agent for encryption and SSH key management
    gnupg.agent = {
      enable = true;
      enableSSHSupport = true; # Use GPG agent for SSH authentication
    };
  };

  users = {
    # Group configuration for NAS storage access
    groups.nas-users = {
      gid = 1000; # Fixed GID for consistent SMB/NFS sharing
    };

    # Service user for Samba access
    users.nas-user = {
      isSystemUser = true;
      description = "NAS Samba service user";
      group = "nas-users";
      extraGroups = [
        "storage" # Access to storage devices
      ];
      createHome = false;
    };

    # User configuration specific to this host
    users.${myvars.user.username} = {
      isNormalUser = true;
      description = myvars.user.fullName;
      extraGroups = [
        "wheel" # sudo access
        "networkmanager"
        "audio"
        "video"
        "storage" # Access to storage devices
        "nas-users" # Access to NAS storage datasets
        "incus-admin" # Access to Incus management
        "libvirtd" # Access to libvirt
      ];

      # Allow setting passwords manually after first boot
      hashedPassword = null;

      # Keep the user systemd manager running without a login session, so
      # rootless Docker starts at boot and containers survive logout.
      linger = true;
    };
  };

  # Security configuration
  security = {
    # Passwordless, matching oci-nixos
    sudo.wheelNeedsPassword = lib.mkForce false;
  };

  # Host-specific localization
  time.timeZone = lib.mkForce "America/Los_Angeles";
  i18n.defaultLocale = lib.mkForce "en_US.UTF-8";

  # Unattended upgrades from the CI-validated deployment branch.
  #
  # Same mechanism as oci-nixos: `deploy` only advances after GitHub Actions
  # has run `nix flake check` and built both hosts' toplevels, and the
  # committed flake.lock is consumed as-is (`upgrade = false`).
  #
  # `allowReboot = false` matters more here than on oci-nixos: root is on ZFS
  # and GRUB lives on the internal SD card, so a boot that fails unattended
  # needs physical access to recover. A kernel or ZFS update therefore leaves
  # the old kernel and zfs module loaded until an operator reboots.
  #
  # The upgrade window (00:00-00:45 local) stays clear of the oci-nixos backup
  # that writes to this host at 03:00. Garbage collection is left to the weekly
  # `nix.gc` timer in modules/nixos/default.nix.
  system.autoUpgrade = {
    enable = true;
    flake = "github:b4lisong/nix-config/deploy#nas";
    operation = "switch";
    upgrade = false;
    allowReboot = false;
    dates = "daily";
    randomizedDelaySec = "45min";
    fixedRandomDelay = true;
  };

  # This value determines the NixOS release from which the default
  # settings for stateful data, like file locations and database versions
  # on your system were taken. Don't change this after initial installation.
  system.stateVersion = "25.05";
}
