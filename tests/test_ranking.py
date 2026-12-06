import unittest

import playlist


def make(track_id, bpm, energy, artist="Artist", instrumental=False, familiar=True):
    return playlist.Track(
        id=track_id,
        artist=artist,
        title="Title " + track_id[-1],
        bpm=bpm,
        energy=energy,
        instrumental=instrumental,
        familiar=familiar,
    )


class SeedAffinityTests(unittest.TestCase):
    def test_unknown_features_are_neutral_not_penalised(self):
        seed = make("TempoTrk100", 128, 0.9, artist="Seed Artist")
        exact_same = make("TempoTrk101", 128, 0.9, artist="Seed Artist")
        exact_other = make("TempoTrk102", 128, 0.9, artist="Other")
        unknown_other = make("TempoTrk103", None, None, artist="Other")
        bad_other = make("TempoTrk104", 190, 0.05, artist="Other")
        unknown_same = make("TempoTrk105", None, None, artist="Seed Artist")
        bad_same = make("TempoTrk106", 190, 0.05, artist="Seed Artist")

        exact_other_score = playlist.seed_affinity(exact_other, [seed])
        unknown_other_score = playlist.seed_affinity(unknown_other, [seed])
        bad_other_score = playlist.seed_affinity(bad_other, [seed])
        unknown_same_score = playlist.seed_affinity(unknown_same, [seed])
        bad_same_score = playlist.seed_affinity(bad_same, [seed])

        self.assertGreater(exact_other_score, unknown_other_score)
        self.assertGreater(unknown_other_score, bad_other_score)
        self.assertAlmostEqual(
            playlist.seed_affinity(exact_same, [seed]),
            playlist.ARTIST_SEED_BONUS + exact_other_score,
        )
        self.assertAlmostEqual(unknown_same_score, playlist.ARTIST_SEED_BONUS)
        self.assertLess(bad_same_score, playlist.ARTIST_SEED_BONUS)

    def test_liked_artist_beats_equal_features_from_another_artist(self):
        seed = make("TempoTrk100", 128, 0.9, artist="Seed Artist")
        same_artist = make("TempoTrk201", 85, 0.3, artist="Seed Artist")
        other_artist = make("TempoTrk202", 85, 0.3, artist="Other")
        result = playlist.rank_tracks(
            [seed, same_artist, other_artist],
            "study",
            liked_ids=[seed.id],
        )
        self.assertEqual(result.tracks[0].track.id, same_artist.id)


class BandRankingTests(unittest.TestCase):
    def setUp(self):
        self.low = make("TempoTrk301", 70, 0.15, artist="Low")
        self.mid = make("TempoTrk302", 105, 0.55, artist="Mid")
        self.high = make("TempoTrk303", 145, 0.90, artist="High")

    def test_modes_choose_different_winners(self):
        tracks = [self.low, self.mid, self.high]
        study = playlist.rank_tracks(tracks, "study")
        gym = playlist.rank_tracks(tracks, "gym")
        wind_down = playlist.rank_tracks(tracks, "wind-down")
        self.assertEqual(study.tracks[0].track.id, self.low.id)
        self.assertEqual(gym.tracks[0].track.id, self.high.id)
        self.assertEqual(wind_down.tracks[0].track.id, self.low.id)

    def test_hard_workout_raises_the_target_band(self):
        tracks = [
            make("TempoTrk401", 130, 0.70, artist="A"),
            make("TempoTrk402", 150, 0.85, artist="B"),
            make("TempoTrk403", 165, 0.95, artist="C"),
        ]
        normal = playlist.rank_tracks(tracks, "gym")
        hard = playlist.rank_tracks(tracks, "gym", hard=True)
        self.assertEqual(normal.tracks[0].track.id, "TempoTrk402")
        self.assertEqual(hard.tracks[0].track.id, "TempoTrk403")

    def test_study_prefers_instrumental_when_otherwise_equal(self):
        vocal = make("TempoTrk501", 85, 0.30, artist="A", instrumental=False)
        instrumental = make("TempoTrk502", 85, 0.30, artist="B", instrumental=True)
        result = playlist.rank_tracks([vocal, instrumental], "study")
        self.assertEqual(result.tracks[0].track.id, instrumental.id)

    def test_feedback_can_demote_the_top_track(self):
        top = make("TempoTrk401", 145, 0.95, artist="Top")
        runner = make("TempoTrk402", 132, 0.75, artist="Runner")
        rows = [playlist.FeedbackRow(top.id, "gym", "dislike")]
        result = playlist.rank_tracks([top, runner], "gym", feedback=rows)
        self.assertEqual(result.tracks[0].track.id, runner.id)

    def test_contextual_feedback_weighs_more_than_overall(self):
        rows = [
            playlist.FeedbackRow("TempoTrk301", "gym", "like"),
            playlist.FeedbackRow("TempoTrk301", "morning", "like"),
            playlist.FeedbackRow("TempoTrk301", "study", "dislike"),
            playlist.FeedbackRow("TempoTrk302", "morning", "skip"),
        ]
        boosts = playlist.feedback_boosts(rows, "gym")
        self.assertGreater(boosts["TempoTrk301"], boosts["TempoTrk302"])
        self.assertGreater(boosts["TempoTrk301"], 0)
        self.assertLess(boosts["TempoTrk302"], 0)
        self.assertAlmostEqual(
            boosts["TempoTrk301"],
            playlist.VERDICT_WEIGHTS["like"]
            + playlist.OVERALL_VERDICT_WEIGHTS["like"]
            + playlist.OVERALL_VERDICT_WEIGHTS["dislike"],
        )


if __name__ == "__main__":
    unittest.main()
