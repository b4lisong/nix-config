{
  lib,
  pkgs,
  myvars,
  osConfig,
  ...
}: {
  # Import user configuration layers
  imports = [
    # Core profile with essential CLI tools
    ../../home/profiles/base

    # TUI profile for terminal interface
    ../../home/profiles/tui

    # Docker role for container management
    ../../home/roles/docker
  ];

  # Home Manager configuration
  home = {
    username = myvars.user.username;
    homeDirectory = lib.mkForce "/home/${myvars.user.username}";

    # Host-specific packages for NAS functionality
    packages = with pkgs; [
      # File management and monitoring
      dust # Better du alternative
      fd # Better find alternative
      ripgrep # Better grep alternative

      # Network tools
      iperf3 # Network performance testing
      nmap # Network discovery

      # Archive tools
      unzip
      zip
      p7zip
    ];
  };

  # NVENC device for rootless Docker. Declared here because RootlessKit's /run
  # is a stale copy, which breaks the stock generator's spec in /run/cdi.
  # Library paths target Torsher's Debian x86_64 image.
  xdg.configFile."cdi/nas-nvenc.json".text = builtins.toJSON {
    cdiVersion = "0.5.0";
    kind = "nas.local/nvenc";
    devices = [
      {
        name = "0";
        containerEdits = {
          deviceNodes =
            map (path: {
              inherit path;
              permissions = "rw";
            }) [
              "/dev/nvidia0"
              "/dev/nvidiactl"
              "/dev/nvidia-uvm"
            ];
          mounts =
            map (name: {
              hostPath = "${lib.getLib osConfig.hardware.nvidia.package}/lib/${name}";
              containerPath = "/usr/lib/x86_64-linux-gnu/${name}";
              options = ["ro" "bind"];
            }) [
              "libcuda.so.1"
              "libnvidia-encode.so.1"
              "libnvcuvid.so.1"
            ];
        };
      }
    ];
  };

  programs.gpg.enable = true;
  services.gpg-agent.enable = true;

  # Host-specific shell configuration
  programs.zsh = {
    # NAS-specific aliases
    shellAliases = {
      # Disk usage shortcuts
      duf = "du -sh * | sort -hr";
      # Network shortcuts
      myip = "curl -s https://ipinfo.io/ip";
    };

    # Auto-start tmux for SSH connections (safe version)
    initContent = ''
      # Auto-start tmux only for SSH connections
      if command -v tmux &> /dev/null && [ -n "$PS1" ] && \
         [[ ! "$TERM" =~ screen ]] && [[ ! "$TERM" =~ tmux ]] && [ -z "$TMUX" ] && \
         ([ -n "$SSH_CONNECTION" ] || [ -n "$SSH_TTY" ]); then
        # Check if any tmux sessions exist
        if tmux list-sessions &>/dev/null; then
          # Attach to the first available session (without exec)
          tmux attach-session
        else
          # Create a new session (without exec)
          tmux new-session
        fi
      fi
    '';
  };

  # This value determines the Home Manager release that your
  # configuration is compatible with. Don't change this after
  # the initial installation.
  home.stateVersion = "25.05";
}
