import tempfile
import unittest
from pathlib import Path

import playlist


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "tracks.json"


class FeedbackStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "playlist.sqlite"

    def tearDown(self):
        self.tmp.cleanup()

    def test_feedback_is_deduplicated_per_track_and_mode(self):
        first = playlist.record_feedback(self.db, "TempoTrk001", "gym", "like")
        second = playlist.record_feedback(self.db, "TempoTrk001", "gym", "like")
        third = playlist.record_feedback(self.db, "TempoTrk001", "gym", "dislike")

        self.assertEqual(first, "inserted")
        self.assertEqual(second, "unchanged")
        self.assertEqual(third, "updated")

        rows = playlist.load_feedback(self.db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].verdict, "dislike")

        playlist.record_feedback(self.db, "TempoTrk001", "study", "like")
        self.assertEqual(len(playlist.load_feedback(self.db)), 2)

    def test_rejects_bad_verdicts_modes_and_ids(self):
        with self.assertRaisesRegex(ValueError, "verdict"):
            playlist.record_feedback(self.db, "TempoTrk001", "gym", "meh")
        with self.assertRaisesRegex(ValueError, "mode"):
            playlist.record_feedback(self.db, "TempoTrk001", "commute", "like")
        with self.assertRaisesRegex(ValueError, "invalid track id"):
            playlist.record_feedback(self.db, "nope", "gym", "like")

    def test_contextual_and_overall_summary(self):
        playlist.record_feedback(self.db, "TempoTrk001", "gym", "like")
        playlist.record_feedback(self.db, "TempoTrk002", "gym", "dislike")
        playlist.record_feedback(self.db, "TempoTrk003", "study", "like")
        playlist.record_feedback(self.db, "TempoTrk003", "wind-down", "skip")

        rows = playlist.load_feedback(self.db)
        summary = playlist.feedback_summary(rows)

        self.assertEqual(summary["by_mode"]["gym"]["like"], 1)
        self.assertEqual(summary["by_mode"]["gym"]["dislike"], 1)
        self.assertEqual(summary["by_mode"]["study"]["like"], 1)
        self.assertEqual(summary["by_mode"]["wind-down"]["skip"], 1)
        self.assertEqual(summary["overall"], {"like": 2, "dislike": 1, "skip": 1})
        self.assertEqual(summary["tracks"], 3)

    def test_saved_feedback_changes_the_next_build(self):
        tracks = playlist.load_tracks(FIXTURE)
        first = playlist.build_playlist(tracks, "gym", db_path=self.db)
        disliked = first.tracks[0].track.id

        playlist.record_feedback(self.db, disliked, "gym", "dislike")
        second = playlist.build_playlist(tracks, "gym", db_path=self.db)

        self.assertNotEqual(second.tracks[0].track.id, disliked)
        self.assertGreaterEqual(second.feedback_contextual, 1)
        report = playlist.status_report(self.db, FIXTURE)
        self.assertEqual(report["feedback"]["total"], 1)
        self.assertEqual(report["feedback"]["tracks"], 1)
        self.assertEqual(report["runs"]["total"], 2)

    def test_runs_are_recorded_with_per_mode_status(self):
        tracks = playlist.load_tracks(FIXTURE)
        workplace = playlist.build_playlist(tracks, "morning", db_path=self.db)
        evening = playlist.build_playlist(tracks, "wind-down", db_path=self.db)
        self.assertEqual(workplace.run_id, 1)
        self.assertEqual(evening.run_id, 2)

        report = playlist.status_report(self.db, FIXTURE)
        self.assertTrue(report["db_exists"])
        self.assertEqual(report["runs"]["total"], 2)
        self.assertEqual(report["runs"]["by_mode"]["morning"], 1)
        self.assertEqual(report["runs"]["by_mode"]["wind-down"], 1)
        self.assertEqual(report["runs"]["last"]["id"], 2)
        self.assertEqual(report["runs"]["last"]["mode"], "wind-down")
        self.assertEqual(report["runs"]["last"]["delivered"], 16)
        self.assertEqual(report["fixture"]["tracks"], 16)


if __name__ == "__main__":
    unittest.main()
