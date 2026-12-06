{
  description = "cddump – Audio-CDs digitalisieren (MusicBrainz-Tags + Cover)";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems f;
    in
    {
      packages = forAll (system: rec {
        cddump = nixpkgs.legacyPackages.${system}.callPackage ./package.nix { };
        default = cddump;
      });

      apps = forAll (system: rec {
        cddump = {
          type = "app";
          program = "${self.packages.${system}.cddump}/bin/cddump";
        };
        default = cddump;
      });

      # Overlay: danach steht `pkgs.cddump` zur Verfügung
      overlays.default = final: _prev: {
        cddump = final.callPackage ./package.nix { };
      };

      # NixOS-Modul: `programs.cddump.enable = true;`
      nixosModules.default = { config, lib, pkgs, ... }: {
        options.programs.cddump.enable = lib.mkEnableOption "cddump CD-Ripper";
        config = lib.mkIf config.programs.cddump.enable {
          environment.systemPackages = [ (pkgs.callPackage ./package.nix { }) ];
        };
      };

      # Home-Manager-Modul: `programs.cddump.enable = true;`
      homeManagerModules.default = { config, lib, pkgs, ... }: {
        options.programs.cddump.enable = lib.mkEnableOption "cddump CD-Ripper";
        config = lib.mkIf config.programs.cddump.enable {
          home.packages = [ (pkgs.callPackage ./package.nix { }) ];
        };
      };
    };
}
