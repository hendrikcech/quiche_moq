import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from summary import distribution, percentile, summarize, underruns


def fixture(root):
    rows, events = [], []
    for track, latencies, duration in (
            ("video", [100, 100, 140, 141, 100], 40),
            ("audio", [1000, 1000], 20)):
        events.append(dict(event="buffer", track=track, observed_us=10,
                           reason="startup", underrun=False))
        for index, latency in enumerate(latencies):
            row = dict(track=track, status="played", payload_byte_offset=index,
                       encoded_us=100, jitter_us=-3 if index else "", duration_us=duration)
            rows.append(row)
            events.append(dict(event="playout", track=track, outcome="played",
                               payload_byte_offset=index, played_us=100 + latency,
                               decoded_ready_us=150, duration_us=duration))
    rows.extend(dict(track="video", status=status, encoded_us=100,
                     payload_byte_offset="", jitter_us="")
                for status in ("before_subscription", "playout_missing", "ingest_missing"))
    events.extend([
        dict(event="playout", track="video", outcome="played", payload_byte_offset=99,
             played_us=9000, decoded_ready_us=8999, duration_us=40),
        dict(event="playout", track="video", outcome="late_drop", payload_byte_offset=100,
             decoded_ready_us=200, duration_us=40)])
    rows.append(dict(track="video", status="late_drop", payload_byte_offset=100,
                     encoded_us=100, jitter_us="", duration_us=40))
    (root / "client").mkdir()
    (root / "client/player.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events))
    with (root / "frames.csv").open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


class SummaryTest(unittest.TestCase):
    def test_percentile_convention_and_empty(self):
        self.assertEqual(percentile([40, 10, 30, 20], .5), 25)
        self.assertAlmostEqual(percentile([10, 20, 30, 40], .95), 38.5)
        self.assertAlmostEqual(percentile([10, 20, 30, 40], .99), 39.7)
        self.assertEqual(distribution([]), dict(count=0, median=None, p95=None, p99=None))
        self.assertEqual(percentile([7], .99), 7)

    def test_tracks_strict_outliers_missing_joins_and_no_inferred_losses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture(root)
            tracks = summarize(root)["tracks"]
        video, audio = tracks["video"], tracks["audio"]
        self.assertEqual(video["played_frames"], 6)
        self.assertEqual(video["late_drop"], 1)
        self.assertEqual(video["encoder_to_play_us"]["count"], 5)
        self.assertEqual(video["encoder_to_play_us"]["median"], 100)
        self.assertEqual(video["latency_outliers"],
                         dict(threshold_us=140, count=1, sample_count=5, fraction=.2))
        self.assertEqual(audio["encoder_to_play_us"]["median"], 1000)
        self.assertEqual(audio["nominal_frame_duration_us"], 20)
        self.assertEqual(audio["latency_outliers"]["fraction"], 0)
        self.assertEqual(video["encoder_to_decoded_ready_us"]["count"], 6)
        self.assertEqual(video["join_coverage"]["joined_playout"], 6)
        self.assertEqual(video["join_coverage"]["player_playout"], 7)
        self.assertEqual(video["join_coverage"]["source_fraction"], 6 / 9)
        self.assertEqual(video["export_status_counts"]["before_subscription"], 1)
        self.assertEqual(video["export_status_counts"]["playout_missing"], 1)
        self.assertNotIn("network_drops", video)
        self.assertEqual(video["playout_jitter_us"]["median"], -3)
        self.assertEqual(video["absolute_playout_jitter_us"]["median"], 3)

    def test_underrun_transitions_and_horizon_clipping(self):
        def event(time, state, reason="decoded"):
            return dict(observed_us=time, underrun=state, reason=reason)
        buffers = [event(0, True), event(100, False, "startup"),
                   event(200, True, "underrun"), event(250, True),
                   event(300, False, "recovered"), event(2_000_050, True),
                   event(2_100_000, True), event(2_200_000, False)]
        self.assertEqual(underruns(list(reversed(buffers))),
                         dict(count=2, duration_us=150, start_us=100, end_us=2_000_100))
        self.assertIsNone(underruns([])["duration_us"])
        self.assertEqual(underruns([event(100, False, "startup"),
                                   event(2_000_100, True)])["count"], 0)

    def test_ambiguous_or_invalid_latency_is_not_used(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture(root)
            path = root / "client/player.jsonl"
            events = [json.loads(line) for line in path.read_text().splitlines()]
            events.append(dict(events[1]))
            events[2]["played_us"] = 50
            events[2]["decoded_ready_us"] = 50
            path.write_text("".join(json.dumps(event) + "\n" for event in events))
            video = summarize(root)["tracks"]["video"]
        self.assertEqual(video["join_coverage"]["joined_playout"], 5)
        self.assertEqual(video["encoder_to_play_us"]["count"], 3)
        self.assertEqual(video["encoder_to_decoded_ready_us"]["count"], 4)

    def test_outlier_rate_without_valid_latency_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture(root)
            path = root / "frames.csv"
            with path.open(newline="") as source:
                reader = csv.DictReader(source)
                fields = reader.fieldnames
                rows = list(reader)
            for row in rows:
                row["encoded_us"] = ""
            with path.open("w", newline="") as output:
                writer = csv.DictWriter(output, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            tracks = summarize(root)["tracks"]
        for track in tracks.values():
            self.assertEqual(track["latency_outliers"],
                             dict(threshold_us=None, count=None, sample_count=0, fraction=None))

    def test_explicit_measurement_horizon_overrides_legacy_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture(root)
            path = root / "client/player.jsonl"
            with path.open("a") as output:
                for event in [
                    dict(event="measurement", start_us=100, end_us=120_000_100,
                         duration_us=120_000_000),
                    dict(event="buffer", track="video", observed_us=50, underrun=True),
                    dict(event="buffer", track="video", observed_us=200, underrun=False),
                    dict(event="buffer", track="video", observed_us=119_000_100, underrun=True),
                    dict(event="buffer", track="video", observed_us=121_000_100, underrun=False)]:
                    output.write(json.dumps(event) + "\n")
            result = summarize(root)
        self.assertEqual(result["horizon_source"], "measurement")
        self.assertEqual(result["tracks"]["video"]["underrun"],
                         dict(count=2, duration_us=1_000_100,
                              start_us=100, end_us=120_000_100))

    def test_cli_writes_each_run_and_prints_cross_run_json(self):
        with tempfile.TemporaryDirectory() as directory:
            roots = [Path(directory) / name for name in ("one", "two")]
            for root in roots:
                root.mkdir()
                fixture(root)
            process = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("summary.py")), *map(str, roots)],
                check=True, text=True, capture_output=True)
            results = json.loads(process.stdout)
            self.assertEqual(len(results), 2)
            for root, result in zip(roots, results):
                self.assertEqual(json.loads((root / "summary.json").read_text()), result)


if __name__ == "__main__":
    unittest.main()
