{ lib
, stdenvNoCC
, python3
, makeWrapper
, cdparanoia
, ffmpeg-headless
, util-linux
}:

let
  pythonEnv = python3.withPackages (ps: with ps; [
    discid
    musicbrainzngs
    mutagen
    rich
  ]);
in
stdenvNoCC.mkDerivation {
  pname = "cddump";
  version = "1.0.0";

  src = lib.fileset.toSource {
    root = ./.;
    fileset = ./cddump.py;
  };
  nativeBuildInputs = [ makeWrapper ];
  dontBuild = true;

  installPhase = ''
    runHook preInstall
    install -Dm755 cddump.py $out/libexec/cddump/cddump.py
    makeWrapper ${pythonEnv}/bin/python3 $out/bin/cddump \
      --add-flags "-I $out/libexec/cddump/cddump.py" \
      --prefix PATH : ${lib.makeBinPath [ cdparanoia ffmpeg-headless util-linux ]}
    runHook postInstall
  '';

  meta = {
    description = "Audio-CDs rippen mit MusicBrainz-Metadaten und Cover-Download";
    license = lib.licenses.mit;
    platforms = lib.platforms.linux;
    mainProgram = "cddump";
  };
}
