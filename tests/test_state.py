import json
import tempfile
import unittest
from pathlib import Path

import playlist


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "tracks.json"
TEMPO_FIXTURE = ROOT / "fixtures" / "tracks_tempo.json"


class FixtureAndBaselineTests(unittest.TestCase):
    def test_default_fixture_has_16_valid_illustrative_tracks(self):
        tracks = playlist.load_tracks(FIXTURE)
        self.assertEqual(len(tracks), 16)
        self.assertEqual(len({track.id for track in tracks}), 16)
        for track in tracks:
            self.assertRegex(track.id, playlist.TRACK_ID_RE)
            self.assertTrue(playlist.track_url(track.id).startswith(
                "https://www.youtube.com/watch?v="
            ))

    def test_duplicate_ids_are_rejected(self):
        payload = [
            {"id": "TempoTrk001", "artist": "A", "title": "One"},
            {"id": "TempoTrk001", "artist": "B", "title": "Two"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tracks.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate track id"):
                playlist.load_tracks(path)

    def test_invalid_ids_and_energy_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tracks.json"
            path.write_text(
                json.dumps([{"id": "too-short", "artist": "A", "title": "T"}]),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "invalid track id"):
                playlist.load_tracks(path)

            path.write_text(
                json.dumps(
                    [
                        {
                            "id": "TempoTrk001",
                            "artist": "A",
                            "title": "T",
                            "energy": 1.4,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "energy"):
                playlist.load_tracks(path)

    def test_missing_features_use_stale_defaults_when_no_same_source_data(self):
        tracks = playlist.load_tracks(FIXTURE)
        baseline, resolved = playlist.resolve_features(tracks)
        self.assertEqual(baseline.bpm_source, "stale default")
        self.assertEqual(baseline.energy_source, "stale default")
        self.assertEqual(baseline.bpm, playlist.STALE_DEFAULTS["bpm"])
        self.assertEqual(baseline.energy, playlist.STALE_DEFAULTS["energy"])
        self.assertEqual(baseline.imputed, 16)
        self.assertTrue(all(item.bpm_imputed for item in resolved.values()))
        self.assertTrue(all(item.energy_imputed for item in resolved.values()))

    def test_missing_features_use_same_source_median(self):
        tracks = playlist.load_tracks(TEMPO_FIXTURE)
        known_bpm = [track.bpm for track in tracks if track.bpm is not None]
        known_energy = [track.energy for track in tracks if track.energy is not None]
        baseline, resolved = playlist.resolve_features(tracks)

        self.assertEqual(baseline.bpm_source, "same-source median")
        self.assertEqual(baseline.energy_source, "same-source median")
        self.assertAlmostEqual(baseline.bpm, playlist.median(known_bpm))
        self.assertAlmostEqual(baseline.energy, playlist.median(known_energy))
        self.assertEqual(baseline.imputed, 1)

        missing = resolved["TempoTrk015"]
        self.assertTrue(missing.bpm_imputed)
        self.assertTrue(missing.energy_imputed)
        self.assertAlmostEqual(missing.bpm, baseline.bpm)
        self.assertAlmostEqual(missing.energy, baseline.energy)

        known = resolved["TempoTrk004"]
        self.assertFalse(known.bpm_imputed)
        self.assertFalse(known.energy_imputed)
        self.assertEqual(known.bpm, 148)
        self.assertEqual(known.energy, 0.88)

    def test_baseline_falls_back_per_feature_when_thin(self):
        tracks = [
            playlist.Track("TempoTrk001", "A", "One", 100, 0.2),
            playlist.Track("TempoTrk002", "A", "Two", 120, 0.4),
            playlist.Track("TempoTrk003", "A", "Three", None, 0.6),
            playlist.Track("TempoTrk004", "A", "Four", None, None),
        ]
        baseline, resolved = playlist.resolve_features(tracks)
        self.assertEqual(baseline.bpm_source, "stale default")
        self.assertEqual(baseline.bpm, playlist.STALE_DEFAULTS["bpm"])
        self.assertEqual(baseline.energy_source, "same-source median")
        self.assertAlmostEqual(baseline.energy, 0.4)
        self.assertAlmostEqual(resolved["TempoTrk003"].bpm, playlist.STALE_DEFAULTS["bpm"])
        self.assertAlmostEqual(resolved["TempoTrk003"].energy, 0.6)
        self.assertAlmostEqual(resolved["TempoTrk004"].energy, 0.4)


class ModeAndBuildTests(unittest.TestCase):
    def setUp(self):
        self.tracks = playlist.load_tracks(FIXTURE)

    def test_five_mode_bands_and_hard_gym_override(self):
        self.assertEqual(
            set(playlist.MODES),
            {"morning", "gym", "drive", "study", "wind-down"},
        )
        normal = playlist.mode_band("gym")
        hard = playlist.mode_band("gym", hard=True)
        self.assertGreaterEqual(hard.bpm_lo, normal.bpm_lo)
        self.assertGreaterEqual(hard.energy_lo, normal.energy_lo)
        with self.assertRaisesRegex(ValueError, "only supported"):
            playlist.mode_band("study", hard=True)

    def test_build_returns_12_to_20_unique_direct_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "playlist.sqlite"
            result = playlist.build_playlist(self.tracks, "morning", db_path=db)
            self.assertGreaterEqual(result.delivered, 12)
            self.assertLessEqual(result.delivered, 20)
            self.assertEqual(result.delivered, len(result.tracks))
            ids = [item.track.id for item in result.tracks]
            self.assertEqual(len(ids), len(set(ids)))
            for item in result.tracks:
                self.assertEqual(
                    item.url,
                    "https://www.youtube.com/watch?v=" + item.track.id,
                )

    def test_build_is_deterministic_and_records_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "playlist.sqlite"
            first = playlist.build_playlist(self.tracks, "drive", db_path=db)
            second = playlist.build_playlist(self.tracks, "drive", db_path=db)
            self.assertEqual(
                [item.track.id for item in first.tracks],
                [item.track.id for item in second.tracks],
            )
            report = playlist.status_report(db, FIXTURE)
            self.assertEqual(report["runs"]["total"], 2)
            self.assertEqual(report["runs"]["by_mode"]["drive"], 2)
            self.assertEqual(report["runs"]["last"]["delivered"], 16)

    def test_build_rejects_small_fixtures_bad_counts_and_unknown_seeds(self):
        small = self.tracks[:11]
        with self.assertRaisesRegex(ValueError, "at least 12"):
            playlist.build_playlist(small, "morning")
        with self.assertRaisesRegex(ValueError, "12 and 20"):
            playlist.build_playlist(self.tracks, "morning", count=11)
        with self.assertRaisesRegex(ValueError, "unknown liked"):
            playlist.build_playlist(self.tracks, "morning", liked_ids=["nope1234567"])

    def test_stale_fixture_reports_imputation_honestly(self):
        result = playlist.build_playlist(self.tracks, "wind-down")
        self.assertEqual(result.baseline.imputed, 16)
        self.assertEqual(result.baseline.bpm_source, "stale default")
        self.assertEqual(result.run_id, None)

    def test_status_before_database_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = playlist.status_report(Path(tmp) / "missing.sqlite", FIXTURE)
            self.assertFalse(report["db_exists"])
            self.assertEqual(report["runs"]["total"], 0)
            self.assertEqual(report["feedback"]["total"], 0)


if __name__ == "__main__":
    unittest.main()
