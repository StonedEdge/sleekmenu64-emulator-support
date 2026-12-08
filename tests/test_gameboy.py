# SPDX-License-Identifier: AGPL-3.0-only
"""tools/gameboy.py: naming, the DATs, matching, and the fetch on a card."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from tools import custom_art, gameboy, hires

NAMES = '''clrmamepro (
\tname "Nintendo - Game Boy Color"
)

game (
\tname "Pokemon - Crystal Version (USA)"
\tregion "USA"
\trom ( name "Pokemon - Crystal Version (USA).gbc" size 2097152 crc EE6F5188 serial "BYTE" )
)

game (
\tname "Pokemon - Crystal Version (USA, Europe) (Rev 1)"
\trom ( name "Pokemon - Crystal Version (USA, Europe) (Rev 1).gbc" size 2097152 crc 3358E30A )
)

game (
\tname "Pokemon - Crystal Version (Japan)"
\trom ( name "Pokemon - Crystal Version (Japan).gbc" size 2097152 crc 270C4ECC )
)
'''

GENRE = '''game (
\tcomment "Pokemon - Crystal Version (USA)"
\tgenre "Role-playing (RPG)"
\trom ( crc EE6F5188 )
)
'''

YEAR = '''game (
\tcomment "Pokemon - Crystal Version (USA)"
\treleaseyear "2001"
\trom ( crc EE6F5188 )
)
'''

USERS = '''game (
\tcomment "Pokemon - Crystal Version (USA)"
\tusers 2
\trom ( crc EE6F5188 )
)
'''


def write_db(folder: Path) -> None:
    for kind, text in (("no-intro", NAMES), ("genre", GENRE), ("releaseyear", YEAR), ("maxusers", USERS)):
        path = gameboy.dat_path(folder, kind, ".gbc")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


class NamingTests(unittest.TestCase):
    def test_suffixes(self):
        self.assertTrue(gameboy.is_gameboy("ROMS/a.gb") and gameboy.is_gameboy("a.GBC"))
        self.assertFalse(gameboy.is_gameboy("a.gba") or gameboy.is_gameboy("a.z64"))

    def test_titles(self):
        self.assertEqual(gameboy.base_title("Pokemon - Crystal Version (USA, Europe) (Rev 1)"),
                         "Pokemon - Crystal Version")
        self.assertEqual(gameboy.readable_title("Legend of Zelda, The - Link's Awakening DX (USA)"),
                         "The Legend of Zelda Link's Awakening DX")
        self.assertEqual(gameboy.tags("X (USA, Europe) (Rev 1)"), ["USA", "Europe", "Rev 1"])
        self.assertEqual(gameboy.loose("Pokémon: Crystal!"), gameboy.loose("POKEMON crystal"))

    def test_an_article_must_be_about_the_game(self):
        self.assertTrue(gameboy.covers_title("Pokemon Crystal Version", "Pokémon Crystal",
                                             "Pokémon Crystal Version is a 2000 role-playing video game"))
        self.assertFalse(gameboy.covers_title("Pokemon Crystal Version", "Game Boy Color",
                                              "The Game Boy Color is a handheld game console"))

    def test_an_article_must_be_a_game_for_the_handheld(self):
        self.assertTrue(gameboy.about_a_game_for(".gbc", "2000 video game",
                                                 "Wario Land 3 is a platform game for the Game Boy Color."))
        # the character, not the game
        self.assertFalse(gameboy.about_a_game_for(".gbc", "Video game character",
                                                  "Wario first appeared in the 1992 Game Boy game"))
        self.assertTrue(gameboy.about_a_game_for(".gbc", "1999 video games",
                                                 "Gold and Silver are role-playing games for the Game Boy Color."))
        # a Game Boy game named after the N64 game it connects to is still the N64's article
        self.assertFalse(gameboy.about_a_game_for(".gb", "1999 video game",
                                                  "Pokemon Stadium is a game for the Nintendo 64, played with "
                                                  "teams from the Game Boy games."))
        # the N64 game of a Game Boy series
        self.assertFalse(gameboy.about_a_game_for(".gbc", "2000 video game",
                                                  "Pokemon Stadium 2 is a game for the Nintendo 64."))

    def test_sequel_numbers_and_years_must_agree(self):
        self.assertFalse(gameboy.covers_title("Wario Land 3", "Wario Land II", "Wario Land II is a game"))
        self.assertTrue(gameboy.covers_title("Metroid II Return of Samus", "Metroid II: Return of Samus",
                                             "Metroid II: Return of Samus is a 1991 game"))
        self.assertFalse(gameboy.released_by("2019 video game", 1998))
        self.assertTrue(gameboy.released_by("1993 video game", 1998))
        self.assertTrue(gameboy.released_by("1993 video game", 0))
        self.assertFalse(gameboy.released_by("Video game", 1998,
                                              "Link's Awakening is a 2019 action-adventure game. A remake."))

    def test_japanese_titles_are_searched_in_english(self):
        self.assertEqual(gameboy.search_title("Pocket Monsters Kin"), "pokemon gold")
        self.assertEqual(gameboy.search_title("The Legend of Zelda Link's Awakening DX"),
                         "The Legend of Zelda Link's Awakening DX")


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        write_db(self.folder)
        self.db = gameboy.Database.load(self.folder)

    def test_parses_names_and_facts(self):
        entry = self.db.by_crc["EE6F5188"]
        self.assertEqual(entry.name, "Pokemon - Crystal Version (USA)")
        self.assertEqual(entry.facts(), {"genre": "Role-playing (RPG)", "year": 2001, "players": 2})

    def test_a_revision_borrows_its_games_facts(self):
        self.assertEqual(self.db.by_crc["3358E30A"].year, 2001)

    def test_identify_by_crc_then_name_then_title(self):
        entry, how = self.db.identify("x/anything.gbc", "270c4ecc")
        self.assertEqual((entry.name, how), ("Pokemon - Crystal Version (Japan)", "crc"))
        entry, how = self.db.identify("Pokemon - Crystal Version (USA, Europe) (Rev 1).gbc", "0")
        self.assertEqual(how, "name")
        entry, how = self.db.identify("pokemon crystal version (japan).gbc", "0")
        self.assertEqual((entry.name, how), ("Pokemon - Crystal Version (Japan)", "name"))
        entry, how = self.db.identify("Pokemon - Crystal Version.gbc", "0")
        self.assertEqual((entry.name, how), ("Pokemon - Crystal Version (USA)", "title"))
        self.assertEqual(self.db.identify("Nothing Like It.gb", "0"), (None, ""))
        entry, how = self.db.identify("Crystal Pokemon.gbc", "0")
        self.assertEqual((entry.name, how), ("Pokemon - Crystal Version (USA)", "words"))
        self.assertEqual(self.db.identify("Crystal.gbc", "0"), (None, ""))

    def test_relatives_prefer_the_same_tags(self):
        entry = self.db.by_crc["270C4ECC"]
        names = [other.name for other in self.db.relatives(entry)]
        self.assertEqual(names[0], "Pokemon - Crystal Version (USA)")


class CardTests(unittest.TestCase):
    def test_fetch_writes_beside_and_never_over_the_owners(self):
        from PIL import Image
        card = Path(tempfile.mkdtemp())
        roms = card / "GB"
        roms.mkdir()
        (roms / "Pokemon - Crystal Version (USA).gbc").write_bytes(b"p" * 1024)
        (roms / "Mine.gbc").write_bytes(b"m" * 1024)
        (roms / "Mine.png").write_bytes(b"not fetched over")
        write_db(gameboy.folder(card) / gameboy.DB_FOLDER)
        picture = io.BytesIO()
        Image.new("RGB", (4, 4)).save(picture, "PNG")
        calls = []
        saved = hires.box_for, gameboy.description, gameboy.fetch_database
        hires.box_for = lambda name, base: calls.append(name) or (picture.getvalue(), base + "x.png")
        gameboy.description = lambda entry, system: ("A game.", "https://en.wikipedia.org/wiki/X")
        gameboy.fetch_database = lambda *args, **kwargs: 0
        try:
            report = gameboy.fetch_for_card(card, card, ["GB/Pokemon - Crystal Version (USA).gbc",
                                                         "GB/Mine.gbc"])
            self.assertEqual((report.games, report.identified), (2, 1))
            self.assertEqual(calls, ["Pokemon - Crystal Version (USA)"])
            target = gameboy.folder(card)
            self.assertTrue((target / "Pokemon - Crystal Version (USA).png").is_file())
            self.assertFalse((target / "Mine.png").exists())
            text = custom_art.parse_text((target / "Pokemon - Crystal Version (USA).txt").read_text())
            self.assertEqual(text[1], "A game.")
            self.assertEqual(text[2]["year"], 2001)
            calls.clear()
            gameboy.fetch_for_card(card, card, ["GB/Pokemon - Crystal Version (USA).gbc", "GB/Mine.gbc"])
            self.assertEqual(calls, [])
        finally:
            hires.box_for, gameboy.description, gameboy.fetch_database = saved


if __name__ == "__main__":
    unittest.main()
