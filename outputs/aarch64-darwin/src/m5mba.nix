{
  inputs,
  lib,
  mylib,
  myvars,
  system,
  genSpecialArgs,
  ...
}: let
  name = "m5mba";
  modules = {
    darwin-modules =
      (map mylib.relativeToRoot [
        "modules/base.nix"
        "modules/darwin"
        "hosts/darwin-${name}"
      ])
      ++ [
        {
          nixpkgs.hostPlatform = system;
          system.primaryUser = myvars.user.username;
        }
      ];
    home-modules = map mylib.relativeToRoot [
      "hosts/darwin-${name}/home.nix"
    ];
  };
  systemArgs =
    modules
    // {
      inherit inputs lib myvars system genSpecialArgs;
    };
in {
  darwinConfigurations.${name} = mylib.macosSystem systemArgs;
}
