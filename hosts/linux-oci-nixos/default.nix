{
  config,
  lib,
  pkgs,
  myvars,
  claude-code,
  codex-cli-nix,
  ...
}: {
  imports = [
    ./hardware-configuration.nix
    # Enable Docker support
    ../../modules/nixos/docker.nix
    # Daily backup of /home and /srv to the NAS
    ./nas-backup.nix
  ];

  nixpkgs.overlays = [
    claude-code.overlays.default
    codex-cli-nix.overlays.default
  ];

  # Host identification
  networking.hostName = myvars.hosts.oci-nixos.hostname;

  # Boot configuration
  boot = {
    loader = {
      systemd-boot = {
        enable = true;
        # Bounded by the 511 MB ESP, not by the rollback window. Each distinct
        # aarch64 kernel copied to /boot is about 64 MB plus a 26 MB initrd,
        # and the installer copies new files before pruning old ones. A limit
        # of 20 filled /boot after six kernel updates and broke every switch,
        # including unattended upgrades. The limit only prunes boot entries;
        # the system profile is trimmed to the same count by the nix-gc
        # preStart below.
        configurationLimit = 5;
      };
      efi = {
        canTouchEfiVariables = true;
        efiSysMountPoint = "/boot";
      };
    };
    # Allow rootless Docker to bind to privileged ports (80, 443, etc.)
    kernel.sysctl = {
      "net.ipv4.ip_unprivileged_port_start" = 80;
    };
  };

  systemd = {
    # Enable multi-user target for proper boot
    targets.multi-user.enable = true;

    # Nix rejects a build-dir with any world-writable ancestor, even a sticky
    # one, so /srv is group-writable instead: members of `users` can still
    # create top-level entries. The sticky bit stops them from renaming or
    # replacing entries they do not own, such as the root-owned build scratch.
    tmpfiles.rules = [
      "d /srv 1775 root users -"
      "d /srv/.nix-builds 0711 root root -"
    ];

    # The daemon's build-dir is on /srv, so never start it before the mount.
    services.nix-daemon.unitConfig.RequiresMountsFor = ["/srv"];

    # Rootless Docker's default "builtin" port driver rewrites every published
    # port's source address to the network gateway (until RootlessKit v3), so
    # Caddy can't tell Cloudflare's IPs apart and Authelia sees one client.
    # The slirp4netns port driver keeps the real source IP at lower throughput.
    user.services.docker.environment.DOCKERD_ROOTLESS_ROOTLESSKIT_PORT_DRIVER = "slirp4netns";

    # Keep the rollback window to the last 5 system generations. Daily upgrades
    # arrive in bursts, so the shared `--delete-older-than 30d` rule can retain
    # a dozen or more closures; nix-collect-garbage can only prune by age, so
    # trim the system profile by count just before the daily collection, which
    # then frees the dropped closures. Other profiles keep the 30-day rule.
    services.nix-gc.preStart = ''
      ${config.nix.package.out}/bin/nix-env -p /nix/var/nix/profiles/system --delete-generations +5
    '';
  };

  # Filesystem configuration matching actual disk layout
  fileSystems = {
    "/" = {
      device = "/dev/sda2";
      fsType = "ext4";
    };
    "/boot" = {
      device = "/dev/sda1";
      fsType = "vfat";
    };
    "/srv" = {
      device = "/dev/sdb1";
      fsType = "ext4";
    };
  };

  # Docker configuration
  virtualisation.docker = {
    enable = true;
    rootless = {
      enable = true;
      setSocketVariable = true;
      daemon.settings = {
        dns = ["1.1.1.1" "8.8.8.8"];
      };
    };
  };

  # Host-specific service configuration
  services = {
    # SSH configuration for remote management
    openssh.settings = {
      PermitRootLogin = lib.mkForce "no";
      PasswordAuthentication = false;
    };

    # Tailscale VPN configuration
    tailscale = {
      enable = true;
      useRoutingFeatures = "server"; # enables IP forwarding
    };

    # VS Code in the browser (behind auth proxy)
    code-server = {
      enable = true;
      host = "0.0.0.0";
      port = 4444;
      auth = "none";
      user = "balisong";
      # Without this the module creates and runs under a dedicated
      # code-server group, which nothing else uses.
      group = "users";
    };
  };

  # Network configuration
  networking = {
    # Firewall disabled - managed at OCI security list level
    firewall.enable = false;
  };

  # Essential packages for cloud server
  environment.systemPackages = with pkgs; [
    curl
    wget
    htop
    git
    # Docker tools
    docker-compose
    # Tailscale CLI
    tailscale
    # Claude Code CLI
    pkgs.claude-code
  ];

  programs = {
    # GnuPG agent for SSH key management
    gnupg.agent = {
      enable = true;
      enableSSHSupport = true;
    };

    # Run dynamically linked binaries that were not built by Nix.
    #
    # Project flakes and direnv do not need this; their dependencies come from
    # nixpkgs already linked against store paths. It is needed for prebuilt
    # executables that npm installs into node_modules and looks for a
    # /lib64/ld-linux interpreter that does not exist on NixOS:
    #
    #   - workerd, spawned by `wrangler dev`. Absent from nixpkgs 26.05, so
    #     there is no packaged substitute; patching the binary in place would
    #     be undone by every pnpm install.
    #   - The Chromium that Playwright downloads for end-to-end runs.
    #
    # Playwright can instead use pkgs.playwright-driver.browsers via
    # PLAYWRIGHT_BROWSERS_PATH, which avoids the Chromium libraries below but
    # ties the project to the driver version in nixpkgs. workerd needs nix-ld
    # either way, so both go through it here.
    nix-ld = {
      enable = true;
      libraries = with pkgs; [
        # workerd
        stdenv.cc.cc.lib

        # Playwright's Chromium
        alsa-lib
        at-spi2-atk
        at-spi2-core
        atk
        cairo
        cups
        dbus
        expat
        glib
        nspr
        nss
        pango
        libdrm
        libgbm
        libxkbcommon
        libx11
        libxcomposite
        libxdamage
        libxext
        libxfixes
        libxrandr
        libxcb
      ];
    };
  };

  # User configuration specific to this host
  users.users.${myvars.user.username} = {
    isNormalUser = true;
    description = myvars.user.fullName;
    extraGroups = [
      "wheel" # sudo access
      "docker" # Docker access
    ];

    hashedPassword = null;

    # Keep the user systemd manager running without a login session, so the
    # Hermes gateway (a user service, see hermes.nix) survives logout.
    linger = true;
  };

  # Security configuration
  security.sudo.wheelNeedsPassword = lib.mkForce false;

  # Host-specific localization
  time.timeZone = lib.mkForce "America/Los_Angeles";
  i18n.defaultLocale = lib.mkForce "en_US.UTF-8";

  nix = {
    # Overrides the shared weekly schedule; the 30-day age rule still applies.
    gc.dates = lib.mkForce "daily";

    settings = {
      # The repo's own Cachix cache. CI pushes what it builds that the public
      # caches lack, chiefly Hermes Agent (about 25 minutes from source on this
      # host's 4 cores), so upgrades substitute it instead of rebuilding locally.
      substituters = lib.mkAfter ["https://b4lisong.cachix.org"];
      trusted-public-keys = lib.mkAfter ["b4lisong.cachix.org-1:9BLGLTTbM01jwHrBQ8PPtH1FJyltZpqWiN+kzVkrPMY="];

      # Collect garbage during builds when the store's filesystem drops below
      # min-free, stopping once max-free is available.
      min-free = 8589934592; # 8 GiB
      max-free = 16106127360; # 15 GiB

      # Keep build scratch off the root filesystem.
      build-dir = "/srv/.nix-builds";
    };
  };

  # Unattended upgrades from the CI-validated deployment branch.
  #
  # The deployment branch only advances after GitHub Actions has run
  # `nix flake check` and built this host's toplevel, so the server never
  # picks a revision that has not been validated. It consumes the committed
  # flake.lock as-is: `upgrade = false` drops the `--upgrade` flag that would
  # otherwise let nixos-rebuild choose its own upstream revision.
  #
  # `allowReboot = false` means a kernel update activates userspace but leaves
  # the old kernel running until an operator reboots. Deliberate: this host
  # should never restart unattended.
  #
  # The module supplies `--refresh --flake <uri>` itself and only adds
  # `--no-build-output` on the channel code path, so build logs are already
  # captured in the journal without extra flags. Garbage collection is left to
  # the daily `nix.gc` timer (shared module, schedule overridden above) rather
  # than `runGarbageCollection`, to avoid a collection run after every upgrade.
  system.autoUpgrade = {
    enable = true;
    flake = "github:b4lisong/nix-config/deploy#oci-nixos";
    operation = "switch";
    upgrade = false;
    allowReboot = false;
    dates = "*-*-* 00,06,12,18:00:00";
    randomizedDelaySec = "45min";
    fixedRandomDelay = true;
  };

  # This value determines the NixOS release from which the default
  # settings for stateful data, like file locations and database versions
  # on your system were taken. Don't change this after initial installation.
  system.stateVersion = "25.05";
}
