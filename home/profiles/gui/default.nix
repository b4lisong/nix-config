/*
`home/profiles/gui/default.nix`
Desktop/GUI applications profile for cross-platform use

This profile provides the foundation for graphical desktop environments
by importing the TUI profile and adding GUI-specific applications and
configurations. It serves as a base for desktop systems across platforms.

Architecture:
- Inherits all CLI tools and utilities from ../tui profile
- Adds cross-platform GUI applications
- Provides baseline kitty terminal configuration
- Intended to be extended by platform-specific profiles (like darwin)

Usage:
- Imported by platform-specific GUI profiles (profiles/darwin)
- Can also be imported directly by hosts that need cross-platform GUI
- Forms the middle layer: base → tui → gui → platform-specific

This profile focuses on applications that work consistently across
Linux and macOS, avoiding platform-specific implementations.
*/
{
  pkgs,
  config,
  lib,
  ...
}: {
  imports = [
    ../tui # Import TUI profile for CLI foundation
    ../../modules/terminal/kitty.nix # Cross-platform kitty terminal baseline
  ];

  # i3 window manager configuration for Linux desktop environments only
  # i3 now includes gaps support by default (i3-gaps was merged into i3)
  xsession.windowManager.i3 = lib.mkIf pkgs.stdenv.hostPlatform.isLinux {
    enable = true;
    package = pkgs.i3; # i3 now includes gaps support by default
    config = {
      terminal = "kitty";
      bars = []; # Disable i3bar completely
      gaps = {
        inner = 10;
        outer = 10;
        top = 15;
      };
      # Mod1 = Alt; default, explicit
      # Mod4 = Win
      modifier = "Mod1";
      keybindings = let
        mod = config.xsession.windowManager.i3.config.modifier;
      in
        lib.mkOptionDefault {
          # Open kitty terminal with mod+Return
          "${mod}+Return" = "exec ${pkgs.kitty}/bin/kitty";
          # Change focus, vim-style direction (hjkl)
          "${mod}+h" = "focus left";
          "${mod}+j" = "focus down";
          "${mod}+k" = "focus up";
          "${mod}+l" = "focus right";
          # Move focused window, vim-style direction (hjkl)
          "${mod}+Shift+h" = "move left";
          "${mod}+Shift+j" = "move down";
          "${mod}+Shift+k" = "move up";
          "${mod}+Shift+l" = "move right";
        };
      window = {
        border = 3;
        titlebar = false;
      };
      colors = {
        background = "#1e1e2e";
        focused = {
          background = "#1e1e2e";
          border = "#b4befe";
          childBorder = "#b4befe";
          indicator = "#f5e0dc";
          text = "#cdd6f4";
        };
        focusedInactive = {
          background = "#1e1e2e";
          border = "#6c7086";
          childBorder = "#6c7086";
          indicator = "#f5e0dc";
          text = "#cdd6f4";
        };
        unfocused = {
          background = "#1e1e2e";
          border = "#6c7086";
          childBorder = "#6c7086";
          indicator = "#f5e0dc";
          text = "#cdd6f4";
        };
        urgent = {
          background = "#1e1e2e";
          border = "#fab387";
          childBorder = "#fab387";
          indicator = "#6c7086";
          text = "#fab387";
        };
        placeholder = {
          background = "#1e1e2e";
          border = "#6c7086";
          childBorder = "#6c7086";
          indicator = "#6c7086";
          text = "#cdd6f4";
        };
      };
    };
  };

  home.packages = with pkgs; [
    # Cross-platform GUI applications
    # These packages should work consistently on both Linux and macOS

    # Web browsers (cross-platform versions)
    # firefox # Uncomment when needed

    # Development tools with GUI
    # vscode # Uncomment when needed - prefer platform-specific variants

    # Media and graphics
    # vlc # Uncomment when needed
    # gimp # Uncomment when needed

    # Communication
    # discord # Uncomment when needed
    # slack # Uncomment when needed

    # Utilities
    # keepassxc # Password manager
    # obs-studio # Screen recording/streaming

    # Note: Platform-specific applications (like Mac App Store apps)
    # should be defined in platform-specific profiles (profiles/darwin)
    # or in host-specific configurations
  ];

  # Cross-platform GUI program configurations
  # These settings should work on both Linux and macOS
  programs = {
    # Example GUI program configuration
    # firefox = {
    #   enable = true;
    #   # Cross-platform Firefox settings
    # };
  };
}
