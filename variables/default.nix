{
  /*
  Shared Variables and Constants

  This file contains configuration values that are used across multiple
  parts of the system. By centralizing these values, we ensure consistency
  and make it easy to update global preferences.

  These variables are designed to be imported and used throughout the
  configuration hierarchy (base → systems → hosts).
  */

  # Primary user configuration
  user = {
    username = "balisong";
    fullName = "balisong";
    shell = "zsh";
  };

  # Git configuration
  git = {
    defaultBranch = "main";
    userName = "b4lisong";
    userEmail = "5397809+b4lisong@users.noreply.github.com";
    pullRebase = true;
  };

  # System preferences
  system = {
    timeZone = "America/Los_Angeles"; # Adjust for your timezone
    locale = "en_US.UTF-8";
  };

  # Editor and terminal preferences
  preferences = {
    editor = "vim";
    terminal = "kitty"; # Can be overridden per host
    colorScheme = "catppuccin-mocha";
  };

  # Host-specific information
  hosts = {
    m5mba = {
      hostname = "m5mba";
      system = "aarch64-darwin";
      description = "Personal MacBook Air 15\" (M5)";
    };

    nas = {
      hostname = "nas";
      system = "x86_64-linux";
      description = "NAS Server";
    };

    oci-nixos = {
      hostname = "oci-nixos";
      system = "aarch64-linux";
      description = "Oracle Cloud Infrastructure ARM64 Instance";
    };
  };

  # Common directory paths
  paths = {
    configDir = "~/.config";
    cacheDir = "~/.cache";
  };
}
