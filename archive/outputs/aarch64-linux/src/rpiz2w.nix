{
  inputs,
  lib,
  mylib,
  myvars,
  system,
  genSpecialArgs,
  ...
}: let
  name = "rpiz2w";
  modules = {
    nixos-modules =
      (map mylib.relativeToRoot [
        "modules/base.nix"
        "modules/nixos"
        "modules/nixos/raspberry-pi.nix"
        "hosts/linux-${name}"
      ])
      ++ [
        {
          nixpkgs.hostPlatform = system;
        }
      ];
    home-modules = map mylib.relativeToRoot [
      "hosts/linux-${name}/home.nix"
    ];
  };
  systemArgs =
    modules
    // {
      inherit inputs lib myvars system genSpecialArgs;
    };
in {
  nixosConfigurations.${name} = mylib.nixosSystem systemArgs;
}
