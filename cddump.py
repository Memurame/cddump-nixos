#!/usr/bin/env python3
"""cddump – Audio-CDs rippen, Metadaten online holen, Cover herunterladen.

Speichert alles im aktuellen Verzeichnis (oder --output) unter
"<Interpret> - <Album> (<Jahr>)/".
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

import discid
import musicbrainzngs
from mutagen.flac import FLAC, Picture
from mutagen.id3 import (APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS,
                         TRCK, TXXX, ID3NoHeaderError)
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from rich.console import Console
from rich.panel import Panel
from rich.progress import (BarColumn, Progress, SpinnerColumn, TextColumn,
                           TimeElapsedColumn)
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table

VERSION = "1.0.0"
USER_AGENT = f"cddump/{VERSION}"
SECTOR_BYTES = 2352  # Bytes pro CD-Audio-Sektor

console = Console()

# --------------------------------------------------------------------------- #
# Formate
# --------------------------------------------------------------------------- #

# name -> (Dateiendung, {Qualitätsstufe: ffmpeg-Argumente}, Standardstufe)
FORMATS: dict[str, tuple[str, dict[str, list[str]], str]] = {
    "mp3": ("mp3", {
        "v0": ["-c:a", "libmp3lame", "-q:a", "0"],
        "v2": ["-c:a", "libmp3lame", "-q:a", "2"],
        "320": ["-c:a", "libmp3lame", "-b:a", "320k"],
        "256": ["-c:a", "libmp3lame", "-b:a", "256k"],
        "192": ["-c:a", "libmp3lame", "-b:a", "192k"],
        "128": ["-c:a", "libmp3lame", "-b:a", "128k"],
    }, "v0"),
    "flac": ("flac", {
        "8": ["-c:a", "flac", "-compression_level", "8"],
        "5": ["-c:a", "flac", "-compression_level", "5"],
    }, "8"),
    "ogg": ("ogg", {
        "q8": ["-c:a", "libvorbis", "-q:a", "8"],
        "q6": ["-c:a", "libvorbis", "-q:a", "6"],
        "q4": ["-c:a", "libvorbis", "-q:a", "4"],
    }, "q6"),
    "opus": ("opus", {
        "192": ["-c:a", "libopus", "-b:a", "192k"],
        "160": ["-c:a", "libopus", "-b:a", "160k"],
        "128": ["-c:a", "libopus", "-b:a", "128k"],
        "96": ["-c:a", "libopus", "-b:a", "96k"],
    }, "160"),
    "m4a": ("m4a", {
        "256": ["-c:a", "aac", "-b:a", "256k"],
        "192": ["-c:a", "aac", "-b:a", "192k"],
        "128": ["-c:a", "aac", "-b:a", "128k"],
    }, "256"),
    "alac": ("m4a", {
        "lossless": ["-c:a", "alac"],
    }, "lossless"),
    "wav": ("wav", {
        "lossless": ["-c:a", "pcm_s16le"],
    }, "lossless"),
}

FORMAT_DESCRIPTIONS = {
    "mp3": "MP3 – überall abspielbar",
    "flac": "FLAC – verlustfrei, komprimiert (empfohlen zum Archivieren)",
    "ogg": "Ogg Vorbis – offen, gute Qualität",
    "opus": "Opus – modern, sehr effizient",
    "m4a": "AAC (m4a) – Apple/Smartphones",
    "alac": "ALAC (m4a) – verlustfrei für Apple",
    "wav": "WAV – unkomprimiert, keine Tags-Unterstützung überall",
}

QUALITY_DESCRIPTIONS = {
    ("mp3", "v0"): "VBR V0 (~245 kbit/s, beste VBR-Qualität)",
    ("mp3", "v2"): "VBR V2 (~190 kbit/s)",
    ("flac", "8"): "maximale Kompression",
    ("flac", "5"): "Standardkompression (schneller)",
    ("ogg", "q8"): "~256 kbit/s",
    ("ogg", "q6"): "~192 kbit/s",
    ("ogg", "q4"): "~128 kbit/s",
}

# --------------------------------------------------------------------------- #
# Datenmodell
# --------------------------------------------------------------------------- #


@dataclass
class Track:
    number: int
    title: str
    artist: str
    sectors: int = 0
    recording_id: str = ""
    track_id: str = ""


@dataclass
class AlbumInfo:
    artist: str
    title: str
    date: str = ""
    genre: str = ""
    tracks: list[Track] = field(default_factory=list)
    release_id: str = ""
    release_group_id: str = ""
    artist_id: str = ""
    disc_number: int = 1
    disc_total: int = 1
    source: str = "manuell"

    @property
    def year(self) -> str:
        return self.date[:4] if self.date else ""

    @property
    def is_compilation(self) -> bool:
        return any(t.artist != self.artist for t in self.tracks)


# --------------------------------------------------------------------------- #
# Hilfsfunktionen
# --------------------------------------------------------------------------- #


def sanitize(name: str, maxlen: int = 120) -> str:
    """Macht einen String als Datei-/Ordnernamen tauglich."""
    name = name.replace("/", "-").replace("\\", "-").replace("\0", "")
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    return (name[:maxlen].rstrip() or "Unbekannt")


def http_get(url: str, timeout: float = 20.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fmt_duration(sectors: int) -> str:
    secs = sectors // 75
    return f"{secs // 60}:{secs % 60:02d}"


def check_tools() -> None:
    missing = [t for t in ("cdparanoia", "ffmpeg") if shutil.which(t) is None]
    if missing:
        console.print(f"[red]Fehlende Programme: {', '.join(missing)}[/red]")
        sys.exit(1)


# --------------------------------------------------------------------------- #
# Metadaten: MusicBrainz
# --------------------------------------------------------------------------- #


def _artist_credit(credit: list) -> str:
    out = ""
    for part in credit:
        if isinstance(part, str):
            out += part
        else:
            out += part.get("name") or part["artist"]["name"]
            out += part.get("joinphrase", "")
    return out


def _release_to_album(release: dict, disc: discid.Disc) -> AlbumInfo:
    """Wandelt ein MusicBrainz-Release in AlbumInfo um (passendes Medium wählen)."""
    media = release.get("medium-list", [])
    medium = None
    # Medium suchen, das unsere Disc-ID enthält
    for m in media:
        for d in m.get("disc-list", []):
            if d.get("id") == disc.id:
                medium = m
                break
        if medium:
            break
    # sonst: erstes Medium mit passender Trackanzahl
    if medium is None:
        for m in media:
            if int(m.get("track-count", 0)) == len(disc.tracks):
                medium = m
                break
    if medium is None and media:
        medium = media[0]

    album_artist = _artist_credit(release.get("artist-credit", []))
    artist_id = ""
    for part in release.get("artist-credit", []):
        if isinstance(part, dict):
            artist_id = part["artist"]["id"]
            break

    tracks: list[Track] = []
    mb_tracks = medium.get("track-list", []) if medium else []
    for i, dtrack in enumerate(disc.tracks):
        if i < len(mb_tracks):
            t = mb_tracks[i]
            rec = t.get("recording", {})
            title = t.get("title") or rec.get("title") or f"Track {i + 1}"
            credit = t.get("artist-credit") or rec.get("artist-credit")
            artist = _artist_credit(credit) if credit else album_artist
            tracks.append(Track(dtrack.number, title, artist, dtrack.sectors,
                                rec.get("id", ""), t.get("id", "")))
        else:
            tracks.append(Track(dtrack.number, f"Track {dtrack.number:02d}",
                                album_artist, dtrack.sectors))

    rg = release.get("release-group", {})
    return AlbumInfo(
        artist=album_artist,
        title=release.get("title", "Unbekanntes Album"),
        date=release.get("date", "") or rg.get("first-release-date", ""),
        tracks=tracks,
        release_id=release.get("id", ""),
        release_group_id=rg.get("id", ""),
        artist_id=artist_id,
        disc_number=int(medium.get("position", 1)) if medium else 1,
        disc_total=len(media) or 1,
        source="MusicBrainz",
    )


def _release_label(rel: dict) -> str:
    artist = _artist_credit(rel.get("artist-credit", [])) or rel.get("artist-credit-phrase", "")
    parts = [f"{artist} – {rel.get('title', '?')}"]
    extra = [x for x in (rel.get("date", ""), rel.get("country", "")) if x]
    fmt = ", ".join(sorted({m.get("format", "") for m in rel.get("medium-list", []) if m.get("format")}))
    if fmt:
        extra.append(fmt)
    labels = [li.get("label", {}).get("name", "") for li in rel.get("label-info-list", [])]
    labels = [x for x in labels if x]
    if labels:
        extra.append(labels[0])
    if rel.get("disambiguation"):
        extra.append(rel["disambiguation"])
    if extra:
        parts.append(f"[dim]({' · '.join(extra)})[/dim]")
    return " ".join(parts)


def lookup_musicbrainz(disc: discid.Disc, interactive: bool) -> AlbumInfo | None:
    includes = ["artists", "recordings", "artist-credits", "release-groups", "labels"]
    try:
        result = musicbrainzngs.get_releases_by_discid(
            disc.id, toc=disc.toc_string, includes=includes, cdstubs=True)
    except musicbrainzngs.ResponseError as e:
        if getattr(e.cause, "code", None) == 404:
            return None
        console.print(f"[yellow]MusicBrainz-Fehler: {e}[/yellow]")
        return None
    except musicbrainzngs.WebServiceError as e:
        console.print(f"[yellow]MusicBrainz nicht erreichbar: {e}[/yellow]")
        return None

    releases = []
    if "disc" in result:
        releases = result["disc"].get("release-list", [])
    elif "release-list" in result:  # Fuzzy-TOC-Treffer
        releases = result["release-list"]

    if releases:
        release = choose_release(releases, interactive)
        if release is None:
            return None
        # Vollständige Daten des gewählten Releases laden (Fuzzy-Treffer sind unvollständig)
        try:
            full = musicbrainzngs.get_release_by_id(
                release["id"], includes=includes + ["discids", "tags"])["release"]
        except musicbrainzngs.WebServiceError:
            full = release
        album = _release_to_album(full, disc)
        album.genre = _genre_from_tags(full)
        return album

    if "cdstub" in result:
        stub = result["cdstub"]
        tracks = []
        stub_tracks = stub.get("track-list", [])
        for i, dtrack in enumerate(disc.tracks):
            t = stub_tracks[i] if i < len(stub_tracks) else {}
            tracks.append(Track(dtrack.number, t.get("title", f"Track {dtrack.number:02d}"),
                                t.get("artist", stub.get("artist", "")), dtrack.sectors))
        return AlbumInfo(artist=stub.get("artist", "Unbekannt"),
                         title=stub.get("title", "Unbekanntes Album"),
                         tracks=tracks, source="MusicBrainz CD-Stub")
    return None


def _genre_from_tags(release: dict) -> str:
    tags = release.get("tag-list") or release.get("release-group", {}).get("tag-list") or []
    if not tags:
        return ""
    best = max(tags, key=lambda t: int(t.get("count", 0)))
    return best.get("name", "").title()


def choose_release(releases: list[dict], interactive: bool) -> dict | None:
    if len(releases) == 1 or not interactive:
        return releases[0]
    console.print(f"\n[bold]{len(releases)} passende Veröffentlichungen gefunden:[/bold]")
    for i, rel in enumerate(releases, 1):
        console.print(f"  [cyan]{i:2d}[/cyan]) {_release_label(rel)}")
    console.print("  [cyan] 0[/cyan]) keine davon (manuell eingeben)")
    choice = IntPrompt.ask("Auswahl", default=1,
                           choices=[str(i) for i in range(len(releases) + 1)],
                           show_choices=False)
    return None if choice == 0 else releases[choice - 1]


def search_musicbrainz(disc: discid.Disc) -> AlbumInfo | None:
    """Textsuche nach Interpret/Album, falls die Disc-ID unbekannt ist."""
    artist = Prompt.ask("Interpret")
    album = Prompt.ask("Album")
    try:
        res = musicbrainzngs.search_releases(artist=artist, release=album,
                                             tracks=len(disc.tracks), format="CD", limit=15)
    except musicbrainzngs.WebServiceError as e:
        console.print(f"[yellow]Suche fehlgeschlagen: {e}[/yellow]")
        return None
    releases = res.get("release-list", [])
    if not releases:
        console.print("[yellow]Nichts gefunden.[/yellow]")
        return None
    release = choose_release(releases, interactive=True)
    if release is None:
        return None
    full = musicbrainzngs.get_release_by_id(
        release["id"],
        includes=["artists", "recordings", "artist-credits", "release-groups", "discids", "tags"],
    )["release"]
    album_info = _release_to_album(full, disc)
    album_info.genre = _genre_from_tags(full)
    return album_info


# --------------------------------------------------------------------------- #
# Metadaten: GnuDB (Nachfolger von FreeDB) als Fallback
# --------------------------------------------------------------------------- #

GNUDB_URL = "https://gnudb.gnudb.org/~cddb/cddb.cgi"


def _gnudb_cmd(cmd: str, email: str) -> str:
    # GnuDB verlangt eine E-Mail-Adresse als Benutzerkennung (siehe gnudb.org/howtognudb.php)
    user, _, host = email.partition("@")
    params = urllib.parse.urlencode({
        "cmd": cmd,
        "hello": f"{user} {host or 'localhost'} cddump {VERSION}",
        "proto": "6",
    })
    return http_get(f"{GNUDB_URL}?{params}", timeout=15).decode("utf-8", "replace")


def lookup_gnudb(disc: discid.Disc, interactive: bool) -> AlbumInfo | None:
    email = os.environ.get("CDDUMP_GNUDB_EMAIL", "").strip()
    if not email:
        return None
    try:
        offsets = " ".join(str(t.offset) for t in disc.tracks)
        seconds = disc.sectors // 75
        resp = _gnudb_cmd(f"cddb query {disc.freedb_id} {len(disc.tracks)} {offsets} {seconds}",
                          email)
    except Exception:  # noqa: BLE001 – rein optionaler Fallback
        return None

    if "Unknown application" in resp:
        console.print("[yellow]GnuDB lehnt die Anfrage ab (E-Mail nicht akzeptiert).[/yellow]")
        return None
    lines = resp.strip().splitlines()
    if not lines:
        return None
    code = lines[0][:3]
    matches: list[tuple[str, str, str]] = []
    if code == "200":
        _, cat, did, title = lines[0].split(" ", 3)
        matches.append((cat, did, title))
    elif code in ("210", "211"):
        for line in lines[1:]:
            if line.strip() == ".":
                break
            cat, did, title = line.split(" ", 2)
            matches.append((cat, did, title))
    if not matches:
        return None

    idx = 0
    if len(matches) > 1 and interactive:
        console.print("\n[bold]GnuDB-Treffer:[/bold]")
        for i, (cat, _, title) in enumerate(matches, 1):
            console.print(f"  [cyan]{i:2d}[/cyan]) {title} [dim]({cat})[/dim]")
        idx = IntPrompt.ask("Auswahl", default=1,
                            choices=[str(i) for i in range(1, len(matches) + 1)],
                            show_choices=False) - 1
    cat, did, _ = matches[idx]
    try:
        data = _gnudb_cmd(f"cddb read {cat} {did}", email)
    except Exception:  # noqa: BLE001
        return None

    fields: dict[str, str] = {}
    for line in data.splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            fields[k] = fields.get(k, "") + v
    dtitle = fields.get("DTITLE", "Unbekannt / Unbekannt")
    artist, _, title = dtitle.partition(" / ")
    title = title or artist
    tracks = []
    for i, dtrack in enumerate(disc.tracks):
        ttitle = fields.get(f"TTITLE{i}", f"Track {dtrack.number:02d}")
        tartist = artist
        if " / " in ttitle and artist.lower() in ("various", "various artists", "diverse"):
            tartist, ttitle = ttitle.split(" / ", 1)
        tracks.append(Track(dtrack.number, ttitle.strip(), tartist.strip(), dtrack.sectors))
    return AlbumInfo(artist=artist.strip(), title=title.strip(),
                     date=fields.get("DYEAR", "").strip(),
                     genre=fields.get("DGENRE", "").strip(),
                     tracks=tracks, source="GnuDB")


# --------------------------------------------------------------------------- #
# Manuelle Eingabe / Bearbeiten
# --------------------------------------------------------------------------- #


def manual_album(disc: discid.Disc) -> AlbumInfo:
    console.print("\n[bold]Manuelle Eingabe[/bold] (Enter = Vorschlag übernehmen)")
    artist = Prompt.ask("Interpret", default="Unbekannter Interpret")
    title = Prompt.ask("Album", default="Unbekanntes Album")
    date = Prompt.ask("Jahr", default="")
    genre = Prompt.ask("Genre", default="")
    tracks = []
    name_titles = Confirm.ask("Titelnamen jetzt eingeben?", default=False)
    for t in disc.tracks:
        ttitle = f"Track {t.number:02d}"
        if name_titles:
            ttitle = Prompt.ask(f"  Titel {t.number:02d}", default=ttitle)
        tracks.append(Track(t.number, ttitle, artist, t.sectors))
    return AlbumInfo(artist, title, date, genre, tracks)


def edit_album(album: AlbumInfo) -> None:
    album.artist = Prompt.ask("Interpret", default=album.artist)
    album.title = Prompt.ask("Album", default=album.title)
    album.date = Prompt.ask("Jahr", default=album.date or "")
    album.genre = Prompt.ask("Genre", default=album.genre or "")
    if Confirm.ask("Titel bearbeiten?", default=False):
        for t in album.tracks:
            t.title = Prompt.ask(f"  Titel {t.number:02d}", default=t.title)
            if album.is_compilation:
                t.artist = Prompt.ask(f"  Interpret {t.number:02d}", default=t.artist)


def show_album(album: AlbumInfo) -> None:
    head = f"[bold]{album.artist}[/bold] – [bold cyan]{album.title}[/bold cyan]"
    meta = [x for x in (album.year, album.genre) if x]
    if album.disc_total > 1:
        meta.append(f"CD {album.disc_number}/{album.disc_total}")
    meta.append(f"Quelle: {album.source}")
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("#", justify="right", style="cyan")
    table.add_column("Titel")
    if album.is_compilation:
        table.add_column("Interpret", style="green")
    table.add_column("Dauer", justify="right", style="dim")
    for t in album.tracks:
        row = [f"{t.number:02d}", t.title]
        if album.is_compilation:
            row.append(t.artist)
        row.append(fmt_duration(t.sectors))
        table.add_row(*row)
    console.print()
    console.print(Panel(table, title=head, subtitle=" · ".join(meta), expand=False))


# --------------------------------------------------------------------------- #
# Cover
# --------------------------------------------------------------------------- #


def fetch_cover(album: AlbumInfo) -> bytes | None:
    candidates = []
    if album.release_id:
        candidates.append(f"https://coverartarchive.org/release/{album.release_id}/front-1200")
        candidates.append(f"https://coverartarchive.org/release/{album.release_id}/front")
    if album.release_group_id:
        candidates.append(f"https://coverartarchive.org/release-group/{album.release_group_id}/front-1200")
        candidates.append(f"https://coverartarchive.org/release-group/{album.release_group_id}/front")
    for url in candidates:
        try:
            data = http_get(url, timeout=30)
            if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
                return data
        except (urllib.error.URLError, TimeoutError, OSError):
            continue

    # Fallback: iTunes-Suche (öffentliche API, ohne Schlüssel) – nur bei echten Namen
    if album.artist.startswith("Unbekannt") or album.title.startswith("Unbekannt"):
        return None

    def norm(s: str) -> str:
        return re.sub(r"[^a-z0-9äöüß]", "", s.lower())

    try:
        term = urllib.parse.quote(f"{album.artist} {album.title}")
        res = json.loads(http_get(
            f"https://itunes.apple.com/search?term={term}&entity=album&limit=5", timeout=15))
        for item in res.get("results", []):
            name = norm(item.get("collectionName", ""))
            artist = norm(item.get("artistName", ""))
            want_t, want_a = norm(album.title), norm(album.artist)
            if not want_t or not want_a:
                break
            title_ok = want_t[:15] in name or name[:15] in want_t
            artist_ok = want_a[:10] in artist or artist[:10] in want_a or "various" in want_a
            if title_ok and artist_ok:
                art = item.get("artworkUrl100", "")
                if art:
                    return http_get(art.replace("100x100bb", "1200x1200bb"), timeout=30)
    except Exception:  # noqa: BLE001 – Fallback ist optional
        pass
    return None


def cover_mime(data: bytes) -> str:
    return "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"


# --------------------------------------------------------------------------- #
# Tagging
# --------------------------------------------------------------------------- #


def tag_file(path: str, fmt: str, album: AlbumInfo, track: Track, cover: bytes | None) -> None:
    total = str(len(album.tracks))
    common = {
        "title": track.title,
        "artist": track.artist,
        "album": album.title,
        "albumartist": album.artist,
        "date": album.date,
        "genre": album.genre,
        "tracknumber": str(track.number),
        "tracktotal": total,
        "discnumber": str(album.disc_number),
        "disctotal": str(album.disc_total),
        "musicbrainz_albumid": album.release_id,
        "musicbrainz_releasegroupid": album.release_group_id,
        "musicbrainz_albumartistid": album.artist_id,
        "musicbrainz_trackid": track.recording_id,
        "musicbrainz_releasetrackid": track.track_id,
    }
    common = {k: v for k, v in common.items() if v}
    if album.is_compilation:
        common["compilation"] = "1"

    if fmt == "mp3" or fmt == "wav":
        if fmt == "wav":
            from mutagen.wave import WAVE
            audio = WAVE(path)
            if audio.tags is None:
                audio.add_tags()
            tags = audio.tags
        else:
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                tags = ID3()
        tags.delall("TXXX")
        tags.add(TIT2(encoding=3, text=track.title))
        tags.add(TPE1(encoding=3, text=track.artist))
        tags.add(TALB(encoding=3, text=album.title))
        tags.add(TPE2(encoding=3, text=album.artist))
        tags.add(TRCK(encoding=3, text=f"{track.number}/{total}"))
        tags.add(TPOS(encoding=3, text=f"{album.disc_number}/{album.disc_total}"))
        if album.date:
            tags.add(TDRC(encoding=3, text=album.date))
        if album.genre:
            tags.add(TCON(encoding=3, text=album.genre))
        for key, desc in (("musicbrainz_albumid", "MusicBrainz Album Id"),
                          ("musicbrainz_releasegroupid", "MusicBrainz Release Group Id"),
                          ("musicbrainz_albumartistid", "MusicBrainz Album Artist Id"),
                          ("musicbrainz_releasetrackid", "MusicBrainz Release Track Id")):
            if key in common:
                tags.add(TXXX(encoding=3, desc=desc, text=common[key]))
        if cover:
            tags.add(APIC(encoding=3, mime=cover_mime(cover), type=3, desc="Cover", data=cover))
        if fmt == "wav":
            audio.save()
        else:
            tags.save(path, v2_version=3)
        return

    if fmt in ("m4a", "alac"):
        audio = MP4(path)
        audio["\xa9nam"] = track.title
        audio["\xa9ART"] = track.artist
        audio["\xa9alb"] = album.title
        audio["aART"] = album.artist
        audio["trkn"] = [(track.number, len(album.tracks))]
        audio["disk"] = [(album.disc_number, album.disc_total)]
        if album.date:
            audio["\xa9day"] = album.date
        if album.genre:
            audio["\xa9gen"] = album.genre
        if album.is_compilation:
            audio["cpil"] = True
        if cover:
            fmt_ = MP4Cover.FORMAT_PNG if cover_mime(cover) == "image/png" else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(cover, imageformat=fmt_)]
        audio.save()
        return

    # Vorbis-Comments: FLAC, Ogg Vorbis, Opus
    cls = {"flac": FLAC, "ogg": OggVorbis, "opus": OggOpus}[fmt]
    audio = cls(path)
    for k, v in common.items():
        audio[k.upper()] = v
    if cover:
        pic = Picture()
        pic.type = 3
        pic.mime = cover_mime(cover)
        pic.desc = "Cover"
        pic.data = cover
        if fmt == "flac":
            audio.clear_pictures()
            audio.add_picture(pic)
        else:
            audio["METADATA_BLOCK_PICTURE"] = [base64.b64encode(pic.write()).decode("ascii")]
    audio.save()


# --------------------------------------------------------------------------- #
# Rippen & Encodieren
# --------------------------------------------------------------------------- #


def rip_track(device: str, track: Track, wav_path: str, progress: Progress, task_id,
              paranoia_mode: str) -> None:
    cmd = ["cdparanoia", "-q", "-w", "-d", device]
    if paranoia_mode == "fast":
        cmd.append("-Z")  # keine Fehlerkorrektur – schnell
    cmd += [str(track.number), wav_path]

    expected = max(track.sectors * SECTOR_BYTES, 1)
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    while proc.poll() is None:
        try:
            size = os.path.getsize(wav_path)
        except OSError:
            size = 0
        progress.update(task_id, completed=min(size / expected * 100, 99.9))
        time.sleep(0.25)
    err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
    if proc.returncode != 0 or not os.path.exists(wav_path):
        raise RuntimeError(f"cdparanoia fehlgeschlagen (Track {track.number}): {err.strip()}")
    progress.update(task_id, completed=100)


def encode_track(wav_path: str, out_path: str, fmt: str, quality: str,
                 album: AlbumInfo, track: Track, cover: bytes | None) -> str:
    _, presets, _ = FORMATS[fmt]
    tmp_out = out_path + ".part" + os.path.splitext(out_path)[1]
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
           "-i", wav_path, "-map", "0:a", *presets[quality], tmp_out]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg fehlgeschlagen (Track {track.number}): {res.stderr.strip()}")
    tag_file(tmp_out, fmt, album, track, cover)
    os.replace(tmp_out, out_path)
    os.remove(wav_path)
    return out_path


def track_filename(album: AlbumInfo, track: Track, ext: str) -> str:
    if album.is_compilation:
        name = f"{track.number:02d} - {track.artist} - {track.title}"
    else:
        name = f"{track.number:02d} - {track.title}"
    return sanitize(name, 180) + "." + ext


def album_dirname(album: AlbumInfo) -> str:
    name = f"{album.artist} - {album.title}"
    if album.year:
        name += f" ({album.year})"
    if album.disc_total > 1:
        name += f" [CD {album.disc_number}]"
    return sanitize(name, 200)


# --------------------------------------------------------------------------- #
# Interaktive Auswahl
# --------------------------------------------------------------------------- #


def ask_format() -> tuple[str, str]:
    console.print("\n[bold]In welchem Format soll gespeichert werden?[/bold]")
    names = list(FORMATS)
    for i, name in enumerate(names, 1):
        console.print(f"  [cyan]{i}[/cyan]) {FORMAT_DESCRIPTIONS[name]}")
    idx = IntPrompt.ask("Format", default=1, choices=[str(i) for i in range(1, len(names) + 1)],
                        show_choices=False)
    fmt = names[idx - 1]
    _, presets, default = FORMATS[fmt]
    if len(presets) == 1:
        return fmt, default
    console.print(f"\n[bold]Qualität für {fmt.upper()}:[/bold]")
    keys = list(presets)
    for i, q in enumerate(keys, 1):
        desc = QUALITY_DESCRIPTIONS.get((fmt, q), f"{q} kbit/s" if q.isdigit() and fmt != "flac" else q)
        mark = " [green](Standard)[/green]" if q == default else ""
        console.print(f"  [cyan]{i}[/cyan]) {desc}{mark}")
    qidx = IntPrompt.ask("Qualität", default=keys.index(default) + 1,
                         choices=[str(i) for i in range(1, len(keys) + 1)], show_choices=False)
    return fmt, keys[qidx - 1]


def parse_tracks(spec: str, max_track: int) -> set[int]:
    result: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            result.update(range(int(a), int(b) + 1))
        else:
            result.add(int(part))
    return {t for t in result if 1 <= t <= max_track}


# --------------------------------------------------------------------------- #
# Hauptprogramm
# --------------------------------------------------------------------------- #


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="cddump",
        description="Audio-CD rippen, Metadaten + Cover online holen und im aktuellen "
                    "Verzeichnis speichern.")
    parser.add_argument("-f", "--format", choices=list(FORMATS),
                        help="Ausgabeformat (ohne Angabe: Auswahlmenü)")
    parser.add_argument("-q", "--quality",
                        help="Qualitätsstufe, z. B. mp3: v0,v2,320,256,192,128 · "
                             "opus: 192,160,128,96 · ogg: q8,q6,q4 · m4a: 256,192,128 · flac: 8,5")
    parser.add_argument("-d", "--device", default=os.environ.get("CDDUMP_DEVICE", "/dev/cdrom"),
                        help="CD-Laufwerk (Standard: /dev/cdrom)")
    parser.add_argument("-o", "--output", default=os.getcwd(),
                        help="Zielverzeichnis (Standard: aktuelles Verzeichnis)")
    parser.add_argument("-t", "--tracks", help="nur bestimmte Titel, z. B. 1-3,7")
    parser.add_argument("-y", "--yes", action="store_true",
                        help="keine Rückfragen (erster Treffer, Standardwerte)")
    parser.add_argument("--fast", action="store_true",
                        help="ohne Paranoia-Fehlerkorrektur rippen (schneller, für saubere CDs)")
    parser.add_argument("--no-cover", action="store_true", help="kein Cover herunterladen")
    parser.add_argument("--no-embed", action="store_true",
                        help="Cover nicht in die Dateien einbetten (nur cover.jpg)")
    parser.add_argument("--offline", action="store_true", help="keine Online-Abfragen")
    parser.add_argument("--no-eject", action="store_true", help="CD am Ende nicht auswerfen")
    parser.add_argument("--version", action="version", version=f"cddump {VERSION}")
    args = parser.parse_args()

    check_tools()
    interactive = not args.yes and sys.stdin.isatty()
    musicbrainzngs.set_useragent("cddump", VERSION)

    console.print(Panel.fit(f"[bold]cddump {VERSION}[/bold] – Audio-CD → Festplatte",
                            border_style="cyan"))

    # 1. CD lesen
    with console.status(f"Lese Inhaltsverzeichnis von {args.device} …"):
        try:
            disc = discid.read(args.device, features=["mcn", "isrc"])
        except discid.DiscError as e:
            console.print(f"[red]Konnte keine Audio-CD lesen ({args.device}): {e}[/red]")
            console.print("Ist eine CD eingelegt? Mit [bold]-d /dev/sr1[/bold] ein anderes "
                          "Laufwerk wählen.")
            return 1
    console.print(f"CD erkannt: [bold]{len(disc.tracks)}[/bold] Titel, "
                  f"{fmt_duration(disc.sectors)} min · Disc-ID [dim]{disc.id}[/dim]")

    # 2. Metadaten
    album: AlbumInfo | None = None
    if not args.offline:
        console.print("Suche CD bei MusicBrainz …")
        album = lookup_musicbrainz(disc, interactive)
        if album is None:
            album = lookup_gnudb(disc, interactive)
    if album is None:
        console.print("[yellow]Keine Online-Daten zu dieser CD gefunden.[/yellow]")
        if interactive and not args.offline and Confirm.ask(
                "Bei MusicBrainz nach Interpret/Album suchen?", default=True):
            album = search_musicbrainz(disc)
        if album is None:
            album = manual_album(disc) if interactive else AlbumInfo(
                "Unbekannter Interpret", f"Unbekanntes Album {disc.id[:8]}",
                tracks=[Track(t.number, f"Track {t.number:02d}", "Unbekannter Interpret",
                              t.sectors) for t in disc.tracks])

    show_album(album)
    if interactive:
        while True:
            action = Prompt.ask("[bold]Weiter?[/bold] [cyan]j[/cyan]=rippen, "
                                "[cyan]b[/cyan]=bearbeiten, [cyan]a[/cyan]=abbrechen",
                                choices=["j", "b", "a"], default="j", show_choices=False)
            if action == "a":
                return 0
            if action == "b":
                edit_album(album)
                show_album(album)
                continue
            break

    # 3. Format
    if args.format:
        fmt = args.format
        _, presets, default = FORMATS[fmt]
        quality = args.quality or default
        if quality not in presets:
            console.print(f"[red]Unbekannte Qualität '{quality}' für {fmt}. "
                          f"Möglich: {', '.join(presets)}[/red]")
            return 2
    elif interactive:
        fmt, quality = ask_format()
    else:
        fmt, quality = "flac", "8"
    ext = FORMATS[fmt][0]

    # Track-Auswahl
    selected = [t for t in album.tracks]
    if args.tracks:
        wanted = parse_tracks(args.tracks, len(album.tracks))
        selected = [t for t in album.tracks if t.number in wanted]
        if not selected:
            console.print("[red]Keine gültigen Titel ausgewählt.[/red]")
            return 2

    # 4. Zielordner
    target = os.path.join(os.path.abspath(args.output), album_dirname(album))
    os.makedirs(target, exist_ok=True)
    console.print(f"\nZiel: [bold]{target}[/bold]  ·  Format: [bold]{fmt.upper()}[/bold] ({quality})")

    # 5. Cover
    cover: bytes | None = None
    if not args.no_cover and not args.offline:
        with console.status("Lade Cover herunter …"):
            cover = fetch_cover(album)
        if cover:
            cover_name = "cover.png" if cover_mime(cover) == "image/png" else "cover.jpg"
            with open(os.path.join(target, cover_name), "wb") as fh:
                fh.write(cover)
            console.print(f"[green]✓[/green] Cover gespeichert ({len(cover) // 1024} KB)")
        else:
            console.print("[yellow]Kein Cover gefunden.[/yellow]")
    embed_cover = None if args.no_embed else cover

    # 6. Rippen (seriell, Laufwerk) + Encodieren (parallel)
    workdir = tempfile.mkdtemp(prefix="cddump-")
    errors: list[str] = []
    finished: list[tuple[Track, str]] = []
    lock = threading.Lock()
    started = time.time()

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(bar_width=30),
        TextColumn("{task.percentage:>5.1f}%"),
        TimeElapsedColumn(),
        console=console,
    )
    workers = max(1, min(4, (os.cpu_count() or 2) - 1))
    try:
        with progress, concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            overall = progress.add_task(f"[bold]Gesamt[/bold] (0/{len(selected)})",
                                        total=len(selected))
            futures = []

            def done_cb(fut, trk: Track):
                with lock:
                    try:
                        finished.append((trk, fut.result()))
                    except Exception as exc:  # noqa: BLE001
                        errors.append(str(exc))
                    n = len(finished) + len(errors)
                    progress.update(overall, completed=n,
                                    description=f"[bold]Gesamt[/bold] ({n}/{len(selected)})")

            for track in selected:
                label = f"Rippe {track.number:02d} {track.title[:35]}"
                tid = progress.add_task(label, total=100)
                wav = os.path.join(workdir, f"track{track.number:02d}.wav")
                try:
                    rip_track(args.device, track, wav, progress, tid,
                              "fast" if args.fast else "paranoia")
                except RuntimeError as exc:
                    errors.append(str(exc))
                    progress.update(tid, description=f"[red]✗ {track.number:02d} Fehler")
                    progress.update(overall, advance=1)
                    continue
                progress.update(tid, description=f"[green]✓[/green] {track.number:02d} "
                                                 f"{track.title[:35]}")
                out = os.path.join(target, track_filename(album, track, ext))
                fut = pool.submit(encode_track, wav, out, fmt, quality, album, track, embed_cover)
                fut.add_done_callback(lambda f, t=track: done_cb(f, t))
                futures.append(fut)
            concurrent.futures.wait(futures)
    except KeyboardInterrupt:
        console.print("\n[red]Abgebrochen.[/red]")
        shutil.rmtree(workdir, ignore_errors=True)
        return 130
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    # 7. Playlist + Infodatei
    finished.sort(key=lambda x: x[0].number)
    if finished:
        playlist = os.path.join(target, sanitize(f"{album.artist} - {album.title}") + ".m3u")
        with open(playlist, "w", encoding="utf-8") as fh:
            fh.write("#EXTM3U\n")
            for trk, path in finished:
                fh.write(f"#EXTINF:{trk.sectors // 75},{trk.artist} - {trk.title}\n")
                fh.write(os.path.basename(path) + "\n")
        with open(os.path.join(target, "cdinfo.txt"), "w", encoding="utf-8") as fh:
            fh.write(f"Interpret: {album.artist}\nAlbum:     {album.title}\n")
            if album.date:
                fh.write(f"Datum:     {album.date}\n")
            if album.genre:
                fh.write(f"Genre:     {album.genre}\n")
            fh.write(f"Quelle:    {album.source}\nDisc-ID:   {disc.id}\n"
                     f"FreeDB-ID: {disc.freedb_id}\n")
            if getattr(disc, "mcn", None):
                fh.write(f"EAN/UPC:   {disc.mcn}\n")
            if album.release_id:
                fh.write(f"MusicBrainz: https://musicbrainz.org/release/{album.release_id}\n")
            fh.write(f"Format:    {fmt} ({quality})\n\n")
            for t in album.tracks:
                fh.write(f"{t.number:02d}. {t.artist} - {t.title} [{fmt_duration(t.sectors)}]\n")

    elapsed = int(time.time() - started)
    console.print()
    if errors:
        console.print(f"[yellow]Fertig mit {len(errors)} Fehler(n):[/yellow]")
        for e in errors:
            console.print(f"  [red]•[/red] {e}")
    else:
        console.print(f"[bold green]✓ Fertig![/bold green] {len(finished)} Titel in "
                      f"{elapsed // 60}:{elapsed % 60:02d} min → [bold]{target}[/bold]")
        if album.source != "MusicBrainz" and not args.offline:
            console.print(f"[dim]Tipp: Diese CD fehlt bei MusicBrainz. Hinzufügen: "
                          f"{disc.submission_url}[/dim]")

    if not args.no_eject and shutil.which("eject"):
        subprocess.run(["eject", args.device], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    return 1 if errors else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        console.print("\n[red]Abgebrochen.[/red]")
        sys.exit(130)
