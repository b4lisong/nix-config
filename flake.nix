/*
FLAKE.NIX - Main Configuration Entry Point

This flake provides a modular, cross-platform Nix configuration supporting
both macOS (via nix-darwin) and NixOS systems. It implements a
layered architecture with clear separation of concerns.

ARCHITECTURE OVERVIEW:

System Configuration Layers (applied bottom-to-top):
1. Base Layer (modules/base.nix):
   - Core system packages (vim, git, archives, networking tools)
   - Essential fonts (Nerd Fonts, emoji, programming fonts)
   - Nix settings (experimental features, unfree packages)

2. Platform Layer (modules/darwin/ or modules/nixos/):
   - Platform-specific system configuration
   - Darwin: macOS defaults, Touch ID, Homebrew integration
   - NixOS: Hardware, systemd services, desktop environments

3. Host Layer (hosts/<platform>-<name>/default.nix):
   - Machine-specific system configuration
   - Host-specific Homebrew packages
   - Hardware-specific settings and overrides

User Configuration Layers (Home Manager):
4. Profile Layer (home/profiles/):
   - base: Core CLI tools and git configuration
   - tui: Terminal applications (btop, gping, yazi, etc.)
   - gui: Cross-platform desktop applications
   - darwin: macOS-specific applications and optimizations

5. Role Layer (home/roles/):
   - dev: Development tools (neovim, nodejs, claude-code)
   - personal: Entertainment and personal apps
   - work: Work-specific tools and compliance
   - security: Security and penetration testing tools
   - docker: Container and orchestration tools
   - embedded: Embedded development tools

6. Host Layer (hosts/<platform>-<name>/home.nix):
   - Host-specific user configuration
   - Combines profiles and roles for complete environment
   - Machine-specific overrides and customizations

DUAL PACKAGE SYSTEM:
- nixpkgs: Stable packages for reliability
- nixpkgs-unstable: Bleeding-edge packages for development
- Both available to all modules via specialArgs

CONFIGURATION FLOW:
flake.nix
  -> outputs/default.nix                   (specialArgs, merges all architectures)
  -> outputs/<arch>/default.nix            (haumea auto-discovers src/*.nix)
  -> outputs/<arch>/src/<name>.nix         (one file per host)
  -> mylib.macosSystem / mylib.nixosSystem (lib/)
  -> system modules + Home Manager module
  -> hosts/<platform>-<name>/home.nix -> home/profiles + home/roles

VARIABLES SYSTEM:
- Centralized in variables/default.nix
- User info, git settings, host metadata
- Shared across all configuration layers
- Enables consistent configuration

This architecture provides:
- Modular, composable configuration
- Clear separation between system and user levels
- Platform independence with specific optimizations
- Role-based package organization
- Reproducible, declarative system management
*/
{
  description = "Modular nix{-darwin,OS} config";

  # Declare external dependencies needed by this flake
  inputs = {
    # 26.05 is the final Nixpkgs release supporting x86_64-darwin (darwin-a2251).
    # Binaries are built until 26.05 goes out of support at the end of 2026; 26.11
    # drops the platform entirely, including source builds. Moving past 26.05 will
    # require a separate pinned nixpkgs for the Intel host or retiring it.
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-26.05-darwin"; # stable pkgs
    nixpkgs-unstable.url = "github:NixOS/nixpkgs/nixpkgs-unstable"; # bleeding-edge pkgs
    # Track the matching release branch, not master: nix-darwin asserts that its
    # release equals the Nixpkgs release, and master follows nixpkgs-unstable.
    nix-darwin.url = "github:nix-darwin/nix-darwin/nix-darwin-26.05";
    nix-darwin.inputs.nixpkgs.follows = "nixpkgs"; # nix-darwin nixpkgs version = nixpkgs version
    home-manager.url = "github:nix-community/home-manager/release-26.05";
    home-manager.inputs.nixpkgs.follows = "nixpkgs"; # home-manager nixpkgs version = nixpkgs version

    # Haumea for automatic module discovery
    haumea.url = "github:nix-community/haumea/v0.2.2";
    haumea.inputs.nixpkgs.follows = "nixpkgs";

    # Claude Code CLI
    claude-code.url = "github:sadjow/claude-code-nix/latest";
    claude-code.inputs.nixpkgs.follows = "nixpkgs-unstable";

    # Codex CLI
    codex-cli-nix.url = "github:sadjow/codex-cli-nix/latest";
    codex-cli-nix.inputs.nixpkgs.follows = "nixpkgs-unstable";

    # Hermes Agent (oci-nixos Home Manager module). No `follows`: it builds
    # against its own pinned nixos-unstable, which is what upstream tests, and
    # keeping it separate means the weekly nixpkgs bump never changes the
    # Hermes derivation. The OCI tool updater advances this stable release tag.
    hermes-agent.url = "github:NousResearch/hermes-agent/v0.23.6";
  };

  # Main function that generates what this flake provides
  # This function takes the declared inputs and produces the flake outputs
  # = inputs@{ ... } destructures inputs while keeping full set as `inputs`
  #   `self` refers to this flake itself for accessing git revision info
  # Simplified outputs - delegates to outputs/default.nix
  outputs = inputs: import ./outputs inputs;
}
