# cddump – Audio-CDs digitalisieren (NixOS)

Konsolen-Programm zum Rippen von Audio-CDs:

- liest die CD fehlerkorrigierend mit **cdparanoia**
- holt Interpret, Album, Jahr, Genre und Titel von **MusicBrainz** (über die Disc-ID)
- lädt das **Cover** (Cover Art Archive, Fallback iTunes) → `cover.jpg` und eingebettet in jede Datei
- Formate: **mp3, flac, ogg, opus, m4a (AAC), alac, wav**, jeweils mit Qualitätsstufen
- speichert im **aktuellen Verzeichnis** unter `Interpret - Album (Jahr)/01 - Titel.mp3`
- erzeugt zusätzlich eine `.m3u`-Playlist und `cdinfo.txt`

## Starten

```bash
cd ~/Musik
cddump                                 # wenn installiert
nix run github:Memurame/cddump-nixos   # ohne Installation
```

Ohne Optionen fragt das Programm nach Format und Qualität.

Bei `nix run` müssen Optionen nach einem `--` stehen, sonst hält Nix sie für eigene Optionen:

```bash
nix run github:Memurame/cddump-nixos -- -f mp3 -q 320
nix run github:Memurame/cddump-nixos -- -o ~/Musik/Hörspiele
nix run github:Memurame/cddump-nixos -- --help
```

Die Beispiele unten gelten genauso: einfach `cddump` durch
`nix run github:Memurame/cddump-nixos --` ersetzen.

### Beispiele

```bash
cddump                       # interaktiv
cddump -f mp3 -q 320         # MP3 mit 320 kbit/s
cddump -f flac               # verlustfrei archivieren
cddump -f opus -q 128 -t 1-5 # nur Titel 1–5
cddump -f mp3 -y             # ohne Rückfragen (erster Treffer)
cddump -d /dev/sr1           # anderes Laufwerk
cddump -o ~/Musik/Hörspiele   # Zielordner selbst wählen (Standard: aktueller Ordner)
cddump -f flac -o /mnt/hdd    # Format + Zielordner kombiniert
cddump --fast                # schneller, ohne Paranoia-Korrektur
```

Qualitätsstufen (`-q`):

| Format | Stufen (Standard fett) |
|---|---|
| mp3  | **v0**, v2, 320, 256, 192, 128 |
| flac | **8**, 5 |
| ogg  | q8, **q6**, q4 |
| opus | 192, **160**, 128, 96 |
| m4a  | **256**, 192, 128 |
| alac / wav | lossless |

Kennt MusicBrainz die CD nicht, kannst du nach Interpret/Album suchen oder alles von Hand eingeben.
Vor dem Rippen lassen sich die Daten mit `b` bearbeiten.

**Optional GnuDB** (früher FreeDB) als zweite Quelle: GnuDB verlangt eine E-Mail-Adresse als Kennung.
Wenn du das möchtest, setze `export CDDUMP_GNUDB_EMAIL=deine@adresse`.

## Dauerhaft in NixOS installieren (Flake)

In `/etc/nixos/flake.nix` als Input eintragen:

```nix
inputs = {
  # ...
  cddump = {
    url = "github:Memurame/cddump-nixos";
    inputs.nixpkgs.follows = "nixpkgs";
  };
};

outputs = { nixpkgs, home-manager, cddump, ... }: {
  # ...
  nixpkgs.overlays = [
    cddump.overlays.default
  ];
};
```

Danach in `home.packages` (oder `environment.systemPackages`) einfach `cddump` eintragen
und `sudo nixos-rebuild switch --flake /etc/nixos` ausführen.

Alternativ gibt es Module: `cddump.nixosModules.default` bzw.
`cddump.homeManagerModules.default` mit `programs.cddump.enable = true;`.

Ohne Installation ausprobieren: `nix run github:Memurame/cddump-nixos` (Optionen nach `--`, siehe oben).

Zugriff auf das Laufwerk: Normalerweise gibt NixOS dem angemeldeten Benutzer das Recht automatisch.
Falls nicht: `users.users.tom.extraGroups = [ "cdrom" ];`

## Alle Optionen

| Option | Bedeutung |
|---|---|
| `-f`, `--format` | Ausgabeformat: mp3, flac, ogg, opus, m4a, alac, wav (ohne Angabe: Auswahlmenü) |
| `-q`, `--quality` | Qualitätsstufe (siehe Tabelle oben) |
| `-o`, `--output` | Zielordner (Standard: aktueller Ordner); wird bei Bedarf angelegt |
| `-d`, `--device` | CD-Laufwerk (Standard: `/dev/cdrom`, oder Umgebungsvariable `CDDUMP_DEVICE`) |
| `-t`, `--tracks` | nur bestimmte Titel, z. B. `1-3,7` |
| `-y`, `--yes` | keine Rückfragen (erster Treffer, Standardwerte) |
| `--fast` | ohne Paranoia-Fehlerkorrektur rippen (schneller) |
| `--no-cover` | kein Cover herunterladen |
| `--no-embed` | Cover nur als `cover.jpg`, nicht in die Dateien einbetten |
| `--offline` | keine Online-Abfragen |
| `--no-eject` | CD am Ende nicht auswerfen |
| `--version` | Version anzeigen |
