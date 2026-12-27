import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("JELLYFIN_KEY", "test")
os.environ.setdefault("PROWLARR_KEY", "test")
import main


class EpisodeNumberTests(unittest.TestCase):
    def setUp(self):
        main._tvdb_cache.clear()
        self.series = {"ProviderIds": {"Tvdb": " Naruto "}}

    def lookup(self, item):
        episodes = [
            {"title": "The Summoning Jutsu Wisdom of the Pervy Sage!", "seasonNumber": 2,
             "episodeNumber": 19, "absoluteEpisodeNumber": 54},
            {"title": "The Eye of the Hawk", "seasonNumber": 2,
             "episodeNumber": 20, "absoluteEpisodeNumber": 55},
            {"title": "Light vs. Darkness: The Two Faces of Gaara", "seasonNumber": 2,
             "episodeNumber": 21, "absoluteEpisodeNumber": 56},
        ]
        with patch.object(main, "tvdb_episodes", return_value=episodes):
            return main.episode_numbers(item, self.series)

    def test_naruto_direct_numbers_do_not_gain_conflicting_tvdb_order(self):
        cases = [
            (2, 2, "The Summoning Jutsu Wisdom of the Pervy Sage!", 54, 19,
             "[Anime Time] Naruto - 054 - The Summoning Jutsu Wisdom of the Toad Sage!.mkv"),
            (2, 3, "The Eye of the Hawk", 55, 20,
             "[Anime Time] Naruto - 055 - The Eye of the Hawk.mkv"),
            (2, 4, "Light vs. Darkness: The Two Faces of Gaara", 56, 21,
             "[Anime Time] Naruto - 056 - Light vs. Darkness The Two Faces of Gaara.mkv"),
        ]
        for season, direct, title, absolute, wrong_tvdb, matched_path in cases:
            with self.subTest(direct=direct):
                nums = self.lookup({"ParentIndexNumber": season, "IndexNumber": direct,
                                    "Name": title})
                self.assertEqual(nums["se"], {(season, direct)})
                self.assertNotIn((season, wrong_tvdb), nums["se"])
                self.assertEqual(nums["abs"], absolute)
                files = [{"index": 1, "name": f"Naruto S02E{wrong_tvdb:02d}.mkv"},
                         {"index": 2, "name": os.path.join(
                             "/release/Season 01", matched_path)}]
                self.assertNotIn(1, main.match_files(files, nums))
                self.assertIn(2, main.match_files(files, nums))

    def test_ordinary_direct_se_match(self):
        nums = self.lookup({"ParentIndexNumber": 3, "IndexNumber": 7, "Name": "Not in TVDB"})
        self.assertEqual(nums["se"], {(3, 7)})
        self.assertIn(4, main.match_files([{"index": 4, "name": "Show S03E07.mkv"}], nums))

    def test_true_multi_episode_preserves_each_direct_pair(self):
        items = [
            {"ParentIndexNumber": 2, "IndexNumber": 2, "Name": "The Summoning Jutsu Wisdom of the Pervy Sage!"},
            {"ParentIndexNumber": 2, "IndexNumber": 3, "Name": "The Eye of the Hawk"},
        ]
        with patch.object(main, "tvdb_episodes", return_value=[
            {"title": items[0]["Name"], "seasonNumber": 2, "episodeNumber": 19, "absoluteEpisodeNumber": 54},
            {"title": items[1]["Name"], "seasonNumber": 2, "episodeNumber": 20, "absoluteEpisodeNumber": 55},
        ]):
            main._tvdb_cache.clear()
            nums = main.multi_episode_numbers({"ParentIndexNumber": 2, "IndexNumber": 2,
                                               "IndexNumberEnd": 3}, self.series)
        self.assertEqual(nums[0]["se"], {(2, 2)})
        self.assertEqual(nums[1]["se"], {(2, 3)})
        self.assertNotIn((2, 19), nums[0]["se"])
        self.assertNotIn((2, 20), nums[1]["se"])


if __name__ == "__main__":
    unittest.main()
