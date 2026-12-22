# Historical Machine Setup Notes

This guide covers the retired `rpi4b` host. Its commands and paths apply to the
revision recorded in the [archive index](../README.md), not to the current flake.

## Raspberry Pi 4B Setup Guide

### Prerequisites
- Raspberry Pi 4B (4GB+ RAM recommended)
- MicroSD card (32GB+ recommended)
- SSH access uses the public key in the [shared NixOS module](../../modules/nixos/default.nix).

### Initial Deployment

1. **Build SD Card Image**
   ```bash
   # From a Darwin machine with aarch64-linux binfmt support:
   nix build .#nixosConfigurations.rpi4b.config.system.build.sdImage

   # Image will be created in result/sd-image/
   ```

2. **Flash to SD Card**
   ```bash
   # Find SD card device
   diskutil list

   # Flash image (replace /dev/diskX with your SD card)
   sudo dd if=result/sd-image/nixos-sd-image-*.img of=/dev/diskX bs=1M status=progress
   ```

3. **Initial Boot and Access**
   ```bash
   # Insert SD card into Pi and boot
   # Find Pi IP address (check router or use network scanner)
   ssh root@<pi-ip-address>

   # Or if using .local resolution:
   ssh root@rpi4b.local
   ```

4. **Deploy Configuration**
   ```bash
   # On the Pi (as root initially):
   nix-shell -p git --run "git clone https://github.com/b4lisong/nix-config.git"
   cd nix-config

   # Apply full configuration
   nixos-rebuild switch --flake .#rpi4b

   # Set user password
   passwd balisong

   # Disable root SSH (edit system.nix and rebuild)
   # Change PermitRootLogin from "yes" to "no"
   ```

### Post-Setup Configuration

**Hardware Access:**
- GPIO, I2C, SPI access via `/dev/gpiomem`, `/dev/i2c-1`, `/dev/spidev0.0`
- User automatically added to `gpio`, `i2c`, `spi` groups

**Embedded Development Tools:**
- Serial communication: `minicom`, `picocom`
- Hardware interfacing: `i2c-tools`
- System monitoring: `iotop`, `bandwhich`, `htop`
- Development: `gcc`, `gdb`, `python3`

**Pi-Specific Aliases:**
```bash
temp          # Pi temperature monitoring
gpio-read     # GPIO state (if wiringPi available)
i2c-scan      # Scan I2C bus for devices
pi-info       # Pi system information
sd-health     # SD card health check
```

**Performance Optimizations:**
- SD card longevity (reduced swappiness, optimized write patterns)
- Automatic garbage collection
- Lightweight service configuration
- Resource-constrained Neovim setup

### Updating the Pi

```bash
# SSH to Pi
ssh balisong@rpi4b.local

# Update configuration
cd nix-config
git pull
sudo nixos-rebuild switch --flake .#rpi4b

# Or use Just commands
just rebuild
```

### Specialized Pi Configurations

The Pi configuration uses a modular architecture that enables easy customization:

**Base Hardware Module:** `modules/nixos/raspberry-pi.nix`
- Reusable across different Pi purposes
- Hardware optimization and driver support
- SD card longevity configurations

**Embedded Role:** `home/roles/embedded/`
- Hardware development tools
- Cross-platform embedded utilities
- Serial/I2C/GPIO interface tools

**Current Setup:** TUI + Dev + Embedded + Docker roles
- Headless operation optimized
- Full development environment
- Container support for services
- Hardware interfacing capabilities

**Creating Specialized Builds:**
```bash
# For IoT Gateway Pi:
# Remove dev role, add minimal networking
imports = [
  ../../home/profiles/base
  ../../home/profiles/tui
  ../../home/roles/embedded
  # Skip heavy dev tools
];

# For DMZ Security Pi:
# Add security role, minimize attack surface
imports = [
  ../../home/profiles/base
  ../../home/roles/security
  ../../home/roles/embedded
];
```
