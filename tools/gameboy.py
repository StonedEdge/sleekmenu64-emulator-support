# SPDX-License-Identifier: AGPL-3.0-only
"""Game Boy and Game Boy Color games: boxes, facts and descriptions.

A .gb or .gbc file on the card plays through the gb64 emulator (the
browser loads it beside the emulator; src/launch.c), and none of the
N64 sources know it: it has no N64 header, no game code, and the
collection is N64 only. So the facts and pictures come from elsewhere,
fetched onto the card by this module and kept there:

  * libretro-database (metadat/, CC BY-SA 4.0) names the dump by the
    CRC32 of the file and gives its genre, publisher, year and players.
    The DATs are fetched once into sleekmenu/art/gameboy/db/.
  * libretro-thumbnails keeps a box per No-Intro name, as it does for the
    N64 (tools/hires.py), in Nintendo_-_Game_Boy and _Color.
  * Wikipedia (CC BY-SA 4.0) gives the description: the summary of the
    article about the game, found by searching for its title.

What is fetched for a ROM is written as the files tools/custom_art.py
already reads, but in their own folder so they are never mistaken for the
card owner's:

    sleekmenu/art/gameboy/<ROM name>.png    the box
    sleekmenu/art/gameboy/<ROM name>.txt    the facts and the description

The owner's own picture or text for the ROM (beside it, or in
sleekmenu/art/) wins over these, and a ROM that has its own is not
fetched for. What was fetched, and what was looked for and not found, is
recorded in downloads.json so a second run asks for nothing it asked for
before; --rebuild asks again.

A dump the DATs do not know by its CRC is matched by its file name: the
No-Intro name exactly, then the title without its tags, preferring the
regions the file name gives, then USA, World, Europe and Japan.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
import urllib.error
import urllib.parse
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from tools import card_layout, custom_art, fetch, hires, provenance
from tools.progress import Cancelled

SUFFIXES = (".gb", ".gbc")
FOLDER = "gameboy"
DB_FOLDER = "db"
MANIFEST = "downloads.json"
MANIFEST_VERSION = 1

SYSTEMS = {".gb": "Nintendo - Game Boy", ".gbc": "Nintendo - Game Boy Color"}
SYSTEM_WORDS = {".gb": "Game Boy", ".gbc": "Game Boy Color"}
THUMBNAILS = {".gb": "Nintendo_-_Game_Boy", ".gbc": "Nintendo_-_Game_Boy_Color"}
DB_URL = "https://raw.githubusercontent.com/libretro/libretro-database/master/metadat/"
THUMB_URL = "https://raw.githubusercontent.com/libretro-thumbnails/{repo}/master/Named_Boxarts/"
#: metadat/ folder -> the key inside its game blocks.
FACTS = {"genre": "genre", "publisher": "publisher", "developer": "developer",
         "releaseyear": "releaseyear", "maxusers": "users"}
DAT_FOLDERS = ("no-intro",) + tuple(FACTS)

WIKI_API = "https://en.wikipedia.org/w/api.php"
WIKI_SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary/"
#: Search hits read before a title is given up on.
WIKI_TRIES = 6
#: Japanese releases are filed under their Japanese names; Wikipedia's
#: articles are under the English ones. The few that differ in a word.
JAPANESE_WORDS = {"pocket monsters": "pokemon", "kin": "gold", "gin": "silver", "aka": "red",
                  "midori": "green", "ao": "blue", "pikachu": "yellow"}
#: Of a title's words, the share an article must carry to be taken as its.
WIKI_COVERAGE = 0.6
#: Words that say nothing about which game it is.
STOPWORDS = {"the", "a", "an", "of", "and", "version", "edition", "de", "no", "to", "in",
             "game", "boy", "color", "colour", "gb", "gbc", "dx"}

#: Connection failures in a row before the fetch gives up, as tools/hires.py.
GIVE_UP_AFTER = 3
#: Regions in the order a match by title prefers them, after the file's own.
REGION_ORDER = ("USA", "World", "Europe", "Japan")

GAME_BLOCK = re.compile(r"game \(\s*(.*?)\s*\n\)", re.S)
NAME = re.compile(r'^\s*name "([^"]*)"', re.M)
COMMENT = re.compile(r'comment "([^"]*)"')
ROM_CRC = re.compile(r'rom\s*\((?:"[^"]*"|[^)"])*?\bcrc\s+([0-9A-Fa-f]{1,8})')
TAG = re.compile(r"\s*\(([^()]*)\)")


class GameBoyError(Exception):
    pass


def is_gameboy(path: str) -> bool:
    return PurePosixPath(path).suffix.casefold() in SUFFIXES


def folder(card: Path | None) -> Path | None:
    art = custom_art.art_dir(card)
    return None if art is None else art / FOLDER


# -- names -----------------------------------------------------------------------

def _fold(text: str) -> str:
    """Accents off, case off: Pokémon and POKEMON are one word here."""
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).casefold()


def loose(name: str) -> str:
    """A name with everything but letters and digits taken out."""
    return re.sub(r"[^0-9a-z]+", "", _fold(name))


def base_title(name: str) -> str:
    """The name without its tags: "Pokemon - Crystal Version (USA)" ->
    "Pokemon - Crystal Version"."""
    return TAG.sub("", name).strip()


def tags(name: str) -> list[str]:
    return [part.strip() for group in TAG.findall(name) for part in group.split(",")]


def readable_title(name: str) -> str:
    """The title the way a person would type it into a search: tags off,
    No-Intro's "Legend of Zelda, The" turned round, dashes as spaces."""
    title = base_title(name)
    title = re.sub(r"^(.*?), (The|A|An)\b(?= - |$)", r"\2 \1", title)
    return title.replace(" - ", " ").strip()


def words(text: str) -> list[str]:
    return [word for word in re.findall(r"[0-9a-z]+", _fold(text)) if word not in STOPWORDS]


# -- the database ----------------------------------------------------------------

@dataclass
class Entry:
    name: str
    system: str                     # ".gb" or ".gbc": which DAT knew it
    crc: str
    genre: str = ""
    publisher: str = ""
    developer: str = ""
    year: int = 0
    players: int = 0

    def facts(self) -> dict:
        found: dict = {}
        if self.genre:
            found["genre"] = self.genre
        if self.publisher or self.developer:
            found["publisher"] = self.publisher or self.developer
        if 1970 <= self.year <= 2100:
            found["year"] = self.year
        if 1 <= self.players <= 8:
            found["players"] = self.players
        return found


def dat_path(db_folder: Path, kind: str, system: str) -> Path:
    return db_folder / kind / f"{SYSTEMS[system]}.dat"


def dat_url(kind: str, system: str) -> str:
    return DB_URL + urllib.parse.quote(f"{kind}/{SYSTEMS[system]}.dat")


def parse_names(text: str, system: str) -> list[Entry]:
    """A No-Intro DAT: one Entry per game block that names a dump."""
    entries = []
    for block in GAME_BLOCK.findall(text):
        name, crc = NAME.search(block), ROM_CRC.search(block)
        if name and crc:
            entries.append(Entry(name.group(1), system, crc.group(1).upper().zfill(8)))
    return entries


def parse_facts(text: str, key: str) -> dict[str, str]:
    """A metadat DAT: CRC -> the value of `key` in its block."""
    pattern = re.compile(r'\b' + re.escape(key) + r'\s+(?:"([^"]*)"|(\S+))')
    found = {}
    for block in GAME_BLOCK.findall(text):
        crc, value = ROM_CRC.search(block), pattern.search(block.replace("\n", " "))
        if crc and value:
            found[crc.group(1).upper().zfill(8)] = (value.group(1) or value.group(2) or "").strip()
    return found


class Database:
    """Both systems' DATs, read from the card's copy."""

    def __init__(self, entries: list[Entry]) -> None:
        self.entries = entries
        self.by_crc = {entry.crc: entry for entry in entries}
        self.by_name: dict[str, Entry] = {}
        self.by_title: dict[str, list[Entry]] = {}
        for entry in entries:
            self.by_name.setdefault(loose(entry.name), entry)
            self.by_title.setdefault(loose(base_title(entry.name)), []).append(entry)

    @classmethod
    def load(cls, db_folder: Path) -> "Database":
        entries: list[Entry] = []
        for system in SYSTEMS:
            path = dat_path(db_folder, "no-intro", system)
            if not path.is_file():
                continue
            found = parse_names(path.read_text(encoding="utf-8", errors="replace"), system)
            by_crc = {entry.crc: entry for entry in found}
            for kind, key in FACTS.items():
                facts_path = dat_path(db_folder, kind, system)
                if not facts_path.is_file():
                    continue
                for crc, value in parse_facts(facts_path.read_text(encoding="utf-8", errors="replace"),
                                              key).items():
                    entry = by_crc.get(crc)
                    if entry is None or not value:
                        continue
                    if kind == "releaseyear":
                        entry.year = int(value) if value.isdigit() else 0
                    elif kind == "maxusers":
                        entry.players = int(value) if value.isdigit() else 0
                    else:
                        setattr(entry, kind, value)
            entries.extend(found)
        database = cls(entries)
        database.borrow_facts()
        return database

    def borrow_facts(self) -> None:
        """A revision or another region's dump is often missing a fact its
        game has elsewhere in the DATs (only the first release carries the
        year, say): take it from the nearest dump of the same title."""
        for entry in self.entries:
            if entry.genre and (entry.publisher or entry.developer) and entry.year and entry.players:
                continue
            for other in [o for o in self.relatives(entry)] + [
                    o for o in self.by_title.get(loose(base_title(entry.name)), [])
                    if o is not entry and o.system != entry.system]:
                entry.genre = entry.genre or other.genre
                entry.publisher = entry.publisher or other.publisher
                entry.developer = entry.developer or other.developer
                entry.year = entry.year or other.year
                entry.players = entry.players or other.players

    def identify(self, rom_path: str, crc: str) -> tuple[Entry | None, str]:
        """The dump, and how it was known: "crc", "name", "title" or ""."""
        entry = self.by_crc.get(crc.upper())
        if entry is not None:
            return entry, "crc"
        stem = PurePosixPath(rom_path).stem
        entry = self.by_name.get(loose(stem))
        if entry is not None:
            return entry, "name"
        suffix = PurePosixPath(rom_path).suffix.casefold()
        candidates = self.by_title.get(loose(base_title(stem)))
        if candidates:
            return prefer(candidates, stem, suffix), "title"
        candidates = self.by_words(base_title(stem))
        if candidates:
            return prefer(candidates, stem, suffix), "words"
        return None, ""

    def by_words(self, title: str) -> list[Entry]:
        """A loose file name ("Zelda DX") against the titles: those that
        carry every one of its words, those with the fewest extra words.
        A tie is usually one game under its English and Japanese names
        ("Zelda DX"), so the dumps of all of them go to prefer(); more than
        two tied titles is a name too loose to guess from. Two words at
        least, so "Mario" alone names nothing."""
        wanted = set(re.findall(r"[0-9a-z]+", _fold(title)))
        if len(wanted) < 2:
            return []
        best, extra = [], None
        for key, entries in self.by_title.items():
            have = set(re.findall(r"[0-9a-z]+", _fold(base_title(entries[0].name))))
            if not wanted <= have:
                continue
            more = len(have - wanted)
            if extra is None or more < extra:
                best, extra = [key], more
            elif more == extra:
                best.append(key)
        if not best or len(best) > 2:
            return []
        return [entry for key in best for entry in self.by_title[key]]

    def relatives(self, entry: Entry) -> list[Entry]:
        """Every other dump of the same title on the same system, the best
        first: where a box filed under the dump's own name is missing, one
        of these usually has it."""
        same = [other for other in self.by_title.get(loose(base_title(entry.name)), [])
                if other is not entry and other.system == entry.system]
        return sorted(same, key=lambda other: _rank(other, tags(entry.name)))


def _rank(entry: Entry, wanted: list[str]) -> tuple:
    have = tags(entry.name)
    first = next((i for i, tag in enumerate(wanted) if tag in have), len(wanted))
    order = next((i for i, region in enumerate(REGION_ORDER) if region in have), len(REGION_ORDER))
    return (first, order, len(have), entry.name)


def prefer(candidates: list[Entry], stem: str, suffix: str) -> Entry:
    """Of the dumps sharing a title, the one the file most likely is: its
    own tags first, then the region order, the same system as its
    extension before the other."""
    wanted = tags(stem)
    return min(candidates, key=lambda entry: (entry.system != suffix,) + _rank(entry, wanted))


def crc_of(path: Path) -> str:
    crc = 0
    with path.open("rb") as handle:
        for piece in iter(lambda: handle.read(1 << 16), b""):
            crc = zlib.crc32(piece, crc)
    return f"{crc & 0xFFFFFFFF:08X}"


# -- fetching --------------------------------------------------------------------

def _get(url: str) -> bytes | None:
    return hires._get(url)


def fetch_database(db_folder: Path, log=None, refresh: bool = False) -> int:
    """The DATs the card lacks, into db/. Returns how many were fetched. A
    DAT that will not come is left out: the facts it gives are missing, the
    rest still works."""
    fetched = 0
    for system in SYSTEMS:
        for kind in DAT_FOLDERS:
            target = dat_path(db_folder, kind, system)
            if target.is_file() and not refresh:
                continue
            try:
                fetch.download(dat_url(kind, system), target)
                fetched += 1
            except fetch.FetchError as error:
                if kind == "no-intro":
                    raise GameBoyError(f"the {SYSTEM_WORDS[system]} list would not come ({error})")
                if log:
                    log(f"gameboy:  {kind} for {SYSTEM_WORDS[system]} not fetched ({error})")
    return fetched


def box(entry: Entry, database: Database) -> tuple[bytes, str] | None:
    """libretro's box for the dump, or for another dump of the same title."""
    base = THUMB_URL.format(repo=THUMBNAILS[entry.system])
    for candidate in [entry] + database.relatives(entry):
        found = hires.box_for(candidate.name, base)
        if found is not None:
            return found
    return None


def _json(url: str) -> dict | None:
    data = _get(url)
    if data is None:
        return None
    try:
        value = json.loads(data.decode("utf-8"))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


#: Consoles an article's opening can name. The first one named is the
#: game's: a Game Boy game's article names the Game Boy before any other.
PLATFORMS = ("game boy advance", "game boy color", "game boy", "nintendo 64", "nintendo ds",
             "nintendo 3ds", "nintendo switch", "gamecube", "super nintendo", "super nes", "snes",
             "nintendo entertainment system", "wii", "game gear", "playstation", "mega drive",
             "sega genesis", "virtual boy", "pc", "arcade")


def about_a_game_for(system: str, about: str, extract: str) -> bool:
    """Whether an article is about a game for this handheld: Wikipedia's
    short description names a game ("1993 video game", "1999 video
    games" -- not "Video game character" or "Video game series"), and the
    first console its opening names is a Game Boy -- not the N64 game of
    the same series."""
    if not re.search(r"\bgames?$", about.strip().casefold()):
        return False
    opening = _fold(extract[:600])
    first, at = None, len(opening) + 1
    for platform in PLATFORMS:
        found = re.search(r"\b" + re.escape(platform) + r"\b", opening)
        if found and found.start() < at:
            first, at = platform, found.start()
    return first in ("game boy", "game boy color")


def search_title(title: str) -> str:
    """A No-Intro title with Japanese words Wikipedia files in English;
    any other title as it is, punctuation and all, which the search
    reads best."""
    folded = " " + loose_words(title) + " "
    if not folded.startswith(" pocket monsters "):
        return title
    for japanese, english in JAPANESE_WORDS.items():
        folded = folded.replace(f" {japanese} ", f" {english} ")
    return folded.strip()


def loose_words(text: str) -> str:
    return " ".join(re.findall(r"[0-9a-z]+", _fold(text)))


ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10"}


def numbers(text: str) -> set[str]:
    """The sequel numbers in a title, Roman or not: "Metroid II" -> {"2"}."""
    found = set()
    for word in re.findall(r"[0-9a-z]+", _fold(text)):
        if word.isdigit():
            found.add(str(int(word)))
        elif word in ROMAN and word != "x":
            found.add(ROMAN[word])
    return found


def covers_title(title: str, page_title: str, extract: str) -> bool:
    """Whether an article is about this game: most of the title's words
    are in the article's title or its first lines, and every sequel number
    in it is in the article's title -- Wario Land 3 is not Wario Land II."""
    wanted = set(words(title))
    if not wanted:
        return False
    if not numbers(title) <= numbers(page_title):
        return False
    have = set(words(page_title)) | set(words(extract[:400]))
    return len(wanted & have) / len(wanted) >= WIKI_COVERAGE


YEAR = re.compile(r"\b(19[7-9]\d|20\d\d)\b")


def released_by(about: str, year: int, extract: str = "") -> bool:
    """Whether the article's game came out by the dump's year (a year's
    slack for regions): a 2019 remake is not the 1998 cartridge. The year
    is the short description's ("2019 video game"), else the first in the
    article's opening sentence ("is a 2019 action-adventure game")."""
    found = YEAR.search(about) or YEAR.search(extract.split(". ")[0] if extract else "")
    return not year or not found or int(found.group(1)) <= year + 1


def description(entry_or_title, system: str) -> tuple[str, str] | None:
    """Wikipedia's summary of the game, and the article it came from."""
    title = readable_title(entry_or_title.name if isinstance(entry_or_title, Entry) else entry_or_title)
    if not words(title):
        return None
    title = search_title(title)
    year = entry_or_title.year if isinstance(entry_or_title, Entry) else 0
    seen: set[str] = set()
    fallback = None
    for query in (f"{title} {SYSTEM_WORDS[system]} video game", f"{title} video game", title):
        found, named = _article(query, title, system, year, seen)
        if named:
            return found
        fallback = fallback or found
    return fallback


def _article(query: str, title: str, system: str, year: int, seen: set) -> tuple[tuple[str, str] | None, bool]:
    """The first search hit for `query` that is this game's article, and
    whether its title names the game outright. One whose title does not
    (Pokemon Yellow found in Red and Blue's) is kept while the hits are
    read on for one that does."""
    fallback = None
    found = _json(WIKI_API + "?" + urllib.parse.urlencode(
        {"action": "query", "list": "search", "srsearch": query, "srlimit": WIKI_TRIES,
         "srnamespace": 0, "format": "json", "formatversion": 2}))
    hits = ((found or {}).get("query") or {}).get("search") or []
    debug = os.environ.get("SLEEKMENU_DEBUG_GAMEBOY")
    if debug:
        print(f"wiki:     {query!r} -> {[hit.get('title') for hit in hits[:WIKI_TRIES]]}")
    for hit in hits[:WIKI_TRIES]:
        page = hit.get("title") if isinstance(hit, dict) else None
        if not page or page in seen:
            continue
        seen.add(page)
        summary = _json(WIKI_SUMMARY + urllib.parse.quote(page.replace(" ", "_"), safe=""))
        if not summary or summary.get("type") != "standard":
            continue
        extract = " ".join(str(summary.get("extract") or "").split())
        about = str(summary.get("description") or "")
        if not about_a_game_for(system, about, extract):
            if debug:
                print(f"wiki:       not a {SYSTEM_WORDS[system]} game: {page!r} ({about!r})")
            continue
        if not covers_title(title, page, extract):
            if debug:
                print(f"wiki:       not about {title!r}: {page!r}")
            continue
        if not released_by(about, year, extract):
            if debug:
                print(f"wiki:       later than {year}: {page!r} ({about!r})")
            continue
        found = (extract, str(summary.get("content_urls", {}).get("desktop", {}).get("page")
                              or "https://en.wikipedia.org/wiki/" + urllib.parse.quote(page.replace(" ", "_"))))
        if set(words(title)) <= set(words(page)):
            return found, True
        fallback = fallback or found
    return fallback, False


# -- the card --------------------------------------------------------------------

def load_manifest(target: Path | None) -> dict:
    try:
        document = json.loads((target / MANIFEST).read_text(encoding="utf-8")) if target else {}
    except (OSError, ValueError):
        return {"games": {}, "missing": {}}
    if not isinstance(document, dict) or document.get("schema_version") != MANIFEST_VERSION:
        return {"games": {}, "missing": {}}
    return {"games": document.get("games") if isinstance(document.get("games"), dict) else {},
            "missing": document.get("missing") if isinstance(document.get("missing"), dict) else {}}


def save_manifest(target: Path, games: dict, missing: dict) -> None:
    target.mkdir(parents=True, exist_ok=True)
    (target / MANIFEST).write_text(json.dumps({
        "schema_version": MANIFEST_VERSION,
        "sources": {"database": "https://github.com/libretro/libretro-database (CC BY-SA 4.0)",
                    "boxes": "https://github.com/libretro-thumbnails",
                    "descriptions": "https://en.wikipedia.org (CC BY-SA 4.0)"},
        "games": games, "missing": missing}, indent=1, sort_keys=True) + "\n", encoding="utf-8")


@dataclass
class Report:
    games: int = 0
    identified: int = 0
    boxes: int = 0
    texts: int = 0
    unreached: int = 0
    failed: list = field(default_factory=list)


def find_fetched_art(index: custom_art.Index, card: Path | None, rom_path: str) -> Path | None:
    target = folder(card)
    stem = PurePosixPath(rom_path).stem
    for suffix in custom_art.ART_SUFFIXES:
        found = index.lookup(target, stem + suffix)
        if found is not None:
            return found
    return None


def find_fetched_text(index: custom_art.Index, card: Path | None, rom_path: str):
    target = folder(card)
    found = index.lookup(target, PurePosixPath(rom_path).stem + custom_art.TEXT_SUFFIX)
    if found is None:
        return None
    try:
        raw = found.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    title, text, facts = custom_art.parse_text(raw)
    return custom_art.Text(title, text, facts, found)


def fetch_for_card(card: Path, roms_root: Path, rom_paths: list[str], progress_factory=None,
                   cancel=None, log=None, rebuild: bool = False) -> Report:
    """Box, facts and description for every Game Boy ROM on the card that
    lacks them. Nothing the owner made is touched or fetched over."""
    log = log or (lambda line: None)
    report = Report()
    games = [path for path in rom_paths if is_gameboy(path)]
    report.games = len(games)
    if not games:
        return report
    target = folder(card)
    db_folder = target / DB_FOLDER
    try:
        fetched = fetch_database(db_folder, log, refresh=rebuild)
    except GameBoyError as error:
        log(f"gameboy:  {error}; boxes and descriptions not fetched")
        report.unreached = len(games)
        return report
    if fetched:
        log(f"gameboy:  {fetched} libretro-database files fetched into {db_folder.relative_to(card)}/")
    database = Database.load(db_folder)
    manifest = load_manifest(target)
    done, missing = manifest["games"], ({} if rebuild else manifest["missing"])
    index = custom_art.Index()
    bar = progress_factory(len(games), "gameboy") if progress_factory else None
    failures = 0
    try:
        for rom_path in games:
            if cancel is not None and cancel():
                raise Cancelled("stopped while fetching Game Boy art")
            stem = PurePosixPath(rom_path).stem
            key = card_layout.fold(stem)
            path = roms_root / rom_path
            own_art = custom_art.find_art(index, roms_root, rom_path, custom_art.art_dir(card), "")
            own_text = custom_art.find_text(index, roms_root, rom_path, custom_art.art_dir(card), "")
            want_box = own_art is None and find_fetched_art(index, card, rom_path) is None \
                and "box" not in missing.get(key, {})
            want_text = own_text is None and find_fetched_text(index, card, rom_path) is None \
                and "text" not in missing.get(key, {})
            if bar is not None:
                bar.step(stem)
            if not want_box and not want_text:
                continue
            try:
                crc = crc_of(path)
            except OSError:
                continue
            entry, how = database.identify(rom_path, crc)
            if entry is not None:
                report.identified += 1
            record = dict(done.get(key) or {})
            record.update(crc=crc, name=entry.name if entry else "", how=how)
            gone = dict(missing.get(key) or {})
            try:
                if want_box:
                    found = box(entry, database) if entry is not None else None
                    if found is not None:
                        target.mkdir(parents=True, exist_ok=True)
                        (target / (stem + ".png")).write_bytes(found[0])
                        record["box"] = found[1]
                        report.boxes += 1
                    else:
                        gone["box"] = "no box"
                if want_text:
                    system = entry.system if entry is not None else PurePosixPath(rom_path).suffix.casefold()
                    found_text = description(entry if entry is not None else stem, system)
                    facts = entry.facts() if entry is not None else {}
                    if found_text is not None or facts:
                        target.mkdir(parents=True, exist_ok=True)
                        (target / (stem + custom_art.TEXT_SUFFIX)).write_text(
                            custom_art.format_text("", found_text[0] if found_text else "", facts),
                            encoding="utf-8")
                        record["text"] = found_text[1] if found_text else ""
                        report.texts += 1
                    if found_text is None:
                        gone["text"] = "no article"
                failures = 0
            except (urllib.error.URLError, OSError, TimeoutError) as error:
                failures += 1
                report.failed.append(rom_path)
                if failures >= GIVE_UP_AFTER:
                    log(f"gameboy:  stopped after {failures} failures in a row ({getattr(error, 'reason', error)})")
                    break
                continue
            record["date"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            done[key] = record
            if gone:
                missing[key] = gone
            else:
                missing.pop(key, None)
    finally:
        if bar is not None:
            bar.done(f"gameboy:  {report.games} games, {report.identified} identified, "
                     f"{report.boxes} boxes and {report.texts} descriptions fetched")
        if done or missing:
            save_manifest(target, done, missing)
    report.unreached = len(report.failed)
    if bar is None:
        log(f"gameboy:  {report.games} games, {report.identified} identified, "
            f"{report.boxes} boxes and {report.texts} descriptions fetched")
    return report


def origin_of_art(card: Path | None, path: Path) -> str:
    return provenance.COVER_LIBRETRO
