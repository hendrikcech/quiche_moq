import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from summary import distribution, percentile, summarize, underruns


def write_rows(path, rows):
    with path.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def fixture(root, drop="late_drop"):
    rows, events = [], []
    events.append(dict(event="buffer", track="video", observed_us=10,
                       reason="startup", underrun=False))
    for index, latency in enumerate([100, 100, 140, 141, 100]):
        rows.append(dict(track="video", status="played", payload_byte_offset=index,
                         encoded_us=100, jitter_us=-3 if index else "", duration_us=40))
        events.append(dict(event="playout", track="video", outcome="played",
                           payload_byte_offset=index, played_us=100 + latency,
                           decoded_ready_us=150, duration_us=40))
    rows.extend(dict(track="video", status=status, encoded_us=100,
                     payload_byte_offset="", jitter_us="")
                for status in ("before_subscription", "playout_missing", "ingest_missing"))
    events.extend([
        dict(event="playout", track="video", outcome="played", payload_byte_offset=99,
             played_us=9000, decoded_ready_us=8999, duration_us=40),
         dict(event="playout", track="video", outcome=drop, payload_byte_offset=100,
             decoded_ready_us=200, duration_us=40)])
    rows.append(dict(track="video", status=drop, payload_byte_offset=100,
                     encoded_us=100, jitter_us="", duration_us=40))
    events.append(dict(event="measurement", start_us=100, end_us=120_000_100))
    (root / "client").mkdir()
    (root / "client/player.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events))
    write_rows(root / "frames.csv", rows)


class SummaryTest(unittest.TestCase):
    def test_percentile_convention_and_empty(self):
        self.assertEqual(percentile([40, 10, 30, 20], .5), 25)
        self.assertAlmostEqual(percentile([10, 20, 30, 40], .95), 38.5)
        self.assertAlmostEqual(percentile([10, 20, 30, 40], .99), 39.7)
        self.assertEqual(distribution([]), dict(count=0, median=None, p95=None, p99=None))
        self.assertEqual(percentile([7], .99), 7)

    def test_strict_outliers_missing_joins_and_no_inferred_losses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture(root)
            result = summarize(root)
            self.assertNotIn("gaming", result)
            self.assertFalse((root / "probes.csv").exists())
            tracks = result["tracks"]
        self.assertEqual(set(tracks), {"video"})
        video = tracks["video"]
        self.assertNotIn("source_bitrate", video)
        self.assertEqual(video["played_frames"], 6)
        self.assertEqual(video["late_drop"], 1)
        self.assertEqual(video["encoder_to_play_us"]["count"], 5)
        self.assertEqual(video["encoder_to_play_us"]["median"], 100)
        self.assertEqual(video["latency_outliers"],
                         dict(threshold_us=140, count=1, sample_count=5, fraction=.2))
        self.assertEqual(video["nominal_frame_duration_us"], 40)
        self.assertEqual(video["encoder_to_decoded_ready_us"]["count"], 6)
        self.assertEqual(video["join_coverage"]["joined_playout"], 6)
        self.assertEqual(video["join_coverage"]["player_playout"], 7)
        self.assertEqual(video["join_coverage"]["source_fraction"], 6 / 9)
        self.assertEqual(video["export_status_counts"]["before_subscription"], 1)
        self.assertEqual(video["export_status_counts"]["playout_missing"], 1)
        self.assertNotIn("network_drops", video)
        self.assertEqual(video["playout_jitter_us"]["median"], -3)
        self.assertEqual(video["absolute_playout_jitter_us"]["median"], 3)

    def test_source_bitrate_uses_all_encoder_samples_and_only_source_time(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture(root)
            path = root / "frames.csv"
            with path.open() as source:
                rows = list(csv.DictReader(source))
            rows = rows[:3] + rows[5:8]
            for i, row in enumerate(rows):
                row.update(dts=-5 + 4 * i, timebase_num=2 if i == 3 else 1,
                           timebase_den=20 if i == 3 else 10, payload_bytes=(i + 1) * 100,
                           source_keyframe=i in (0, 5), duration_us=900_000 if i < 3 else "")
            write_rows(path, rows)
            video = summarize(root)["tracks"]["video"]
            self.assertEqual(video["join_coverage"]["joined_playout"], 3)
            self.assertEqual(video["source_bitrate"], dict(
                media_duration_seconds=2.4, mean_bits_per_second=7000,
                full_second_buckets_bits_per_second=[4800, 7200]))
            self.assertEqual(video["source_frame_size_bytes"]["count"], 6)
            self.assertEqual(video["source_frame_size_bytes"]["median"], 350)
            self.assertEqual(video["source_keyframe_size_bytes"]["count"], 2)
            self.assertEqual(video["source_keyframe_size_bytes"]["median"], 350)
            rows[-1]["timebase_den"] = ""
            write_rows(path, rows)
            video = summarize(root)["tracks"]["video"]
            self.assertIsNone(video["source_bitrate"]["mean_bits_per_second"])
            self.assertEqual(video["source_bitrate"]["full_second_buckets_bits_per_second"], [])
            self.assertEqual(video["source_frame_size_bytes"]["count"], 6)

    def test_gaming_uses_submission_deadline_and_render_matched_playout(self):
        def append(path, events):
            with path.open("a") as output:
                output.writelines(json.dumps(event) + "\n" for event in events)

        def app(event, group, offset, **fields):
            return dict(dict(event=event, track="game--input", group_id=group, object_id=0,
                             monotonic_us=100_000 + offset), **fields)

        def render(frame, probe, offset, missed=0):
            return dict(frame_id=frame, probe_id=probe, rendered_mono_us=100_000 + offset, missed_ticks=missed)

        def play(frame, probe, offset, outcome="played"):
            return dict(event="playout", track="video", outcome=outcome, frame_id=frame, probe_id=probe,
                        played_mono_us=100_000 + offset, played_us=500_000 + offset)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture(root)
            (root / "server").mkdir()
            append(root / "client/probes.jsonl", [
                dict(probe_id=i + 1, group_id=i, generated_mono_us=100_000) for i in range(10)])
            append(root / "client/app.jsonl", [
                *[app("line_ingested", i, 0, accepted=i != 4) for i in (0, 1, 2, 3, 4, 5, 7, 8, 9)],
                *[app("datagram_send", i, 10_000 if i in (0, 2, 7) else 0, outcome="submitted")
                  for i in (0, 1, 2, 3, 7, 9)],
                app("datagram_send", 8, 0, outcome="submitted", monotonic_us=None),
                app("datagram_send", 5, 0, outcome="dropped")])
            append(root / "server/app.jsonl", [
                app("datagram_received", 0, 70_000),
                app("datagram_received", 0, 60_000),
                app("datagram_received", 1, 100, object_id=1),
                app("datagram_received", 1, 200, track="other--input"),
                app("datagram_received", 2, 60_001),
                app("datagram_received", 3, 0),
                app("datagram_received", 7, 5_000),
                app("datagram_received", 8, 20_000),
                app("datagram_received", 9, 0, monotonic_us=None)])
            append(root / "server/render.jsonl", [
                render(1, 0, -100, missed=2), render(33, 1, 73_000), render(32, 1, 67_000, missed=3),
                render(30, 1, 60_000), render(40, 4, 70_000), render(80, 8, -1)])
            append(root / "client/player.jsonl", [
                play(1, 0, 0), play(33, 1, 75_000), play(32, 1, 72_000), play(32, 1, 70_000),
                play(40, 1, 66_000), play(30, 1, 65_000, "catchup_drop"),
                play(40, 4, 80_000, "late_drop"), play(None, 4, 85_000), play(999, 4, 87_000),
                play(80, 8, -1)])
            result = summarize(root)
            self.assertNotIn("synthetic_duplex", result)
            duplex = result["gaming"]
            with (root / "probes.csv").open() as source:
                rows = list(csv.DictReader(source))
        counts = dict(generated=10, admitted=8, submitted=7, received=6, received_on_time=2,
                      received_late=1, received_timing_unknown=3, local_unsent=3,
                      submitted_not_received_by_run_end=1, rendered=3, received_not_rendered=3,
                      played=2, rendered_not_played=1, on_time_deadline_us=50_000,
                      renderer_missed_ticks=5)
        self.assertEqual({key: duplex[key] for key in counts}, counts)
        self.assertEqual(duplex["played_markers"], dict(matched=5, invalid=7, unmatched=2))
        self.assertEqual(duplex["submitted_on_time_fraction"], 2 / 7)
        self.assertEqual(duplex["generation_to_first_receive_us"], distribution([60_000, 60_001, 0, 5_000, 20_000]))
        self.assertEqual(duplex["submission_to_first_receive_us"], distribution([50_000, 50_001, 0]))
        self.assertEqual(duplex["generation_to_first_play_us"], distribution([70_000]))
        self.assertEqual([row["probe_id"] for row in rows], list(map(str, range(1, 11))))
        self.assertEqual(rows[0]["generation_to_first_receive_us"], "60000")
        self.assertEqual(rows[0]["submission_to_first_receive_us"], "50000")
        self.assertEqual(rows[0]["received_on_time"], "True")
        self.assertEqual(rows[0]["first_rendered_frame_id"], "30")
        self.assertEqual(rows[0]["first_played_frame_id"], "32")
        self.assertEqual(rows[0]["play_latency_us"], "70000")
        self.assertEqual(rows[1]["first_received_mono_us"], "")
        self.assertEqual(rows[2]["received_on_time"], "False")
        self.assertEqual(rows[2]["first_rendered_mono_us"], "")
        self.assertEqual(rows[4]["admitted"], "False")
        self.assertEqual(rows[5]["send_outcome"], "dropped")
        self.assertEqual(rows[6]["admitted"], "")
        self.assertEqual(rows[7]["generation_to_first_receive_us"], "5000")
        self.assertEqual(rows[7]["play_latency_us"], "")
        self.assertEqual(rows[8]["generation_to_first_receive_us"], "20000")
        for row in rows[7:]:
            self.assertEqual(row["received_on_time"], "")
            self.assertEqual(row["submission_to_first_receive_us"], "")
        self.assertEqual(rows[9]["received"], "True")
        self.assertEqual(rows[9]["first_received_mono_us"], "")

    def test_cloud_timing_is_warning_only_and_playback_remains_monotonic(self):
        for server_error, client_error in ((200, 100), (200, 200), (None, None)):
            with self.subTest(server_error=server_error, client_error=client_error), \
                    tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                fixture(root)
                topology = dict(shared_clock=False)
                if server_error is not None:
                    topology["clock_sync"] = dict(
                        max_pair_error_us=300,
                        node_error_us=dict(server=server_error, relay=0, client=client_error))
                (root / "topology.json").write_text(json.dumps(topology))
                (root / "client/probes.jsonl").write_text(json.dumps(dict(
                    probe_id=1, group_id=0, generated_mono_us=100)) + "\n")
                (root / "client/app.jsonl").write_text(json.dumps(dict(
                    event="datagram_send", track="game--input", group_id=0, object_id=0,
                    outcome="submitted", monotonic_us=9000, observed_us=1_000_000)) + "\n")
                (root / "server").mkdir(exist_ok=True)
                (root / "server/app.jsonl").write_text(json.dumps(dict(
                    event="datagram_received", track="game--input", group_id=0, object_id=0,
                    monotonic_us=2, observed_us=1_050_000)) + "\n")
                (root / "server/render.jsonl").write_text(json.dumps(dict(
                    probe_id=1, frame_id=42, rendered_mono_us=1500)) + "\n")
                with (root / "client/player.jsonl").open("a") as output:
                    output.write(json.dumps(dict(
                        event="playout", track="video", outcome="played", probe_id=1, frame_id=42,
                        played_mono_us=2000, played_us=1_050_000)) + "\n")

                result = summarize(root)
                duplex = result["gaming"]
                with (root / "probes.csv").open(newline="") as source:
                    probe, = csv.DictReader(source)
                if server_error is not None:
                    self.assertEqual(result["clock_sync"]["max_pair_error_us"], 300)
                self.assertEqual(duplex["received"], 1)
                self.assertEqual(duplex["received_on_time"], 1)
                self.assertEqual(duplex["received_timing_unknown"], 0)
                self.assertEqual(duplex["submission_to_first_receive_us"]["count"], 1)
                self.assertEqual(duplex["submitted_on_time_fraction"], 1)
                self.assertEqual(result["tracks"]["video"]["encoder_to_play_us"]["count"], 5)
                self.assertEqual(result["tracks"]["video"]["encoder_to_decoded_ready_us"]["count"], 6)
                self.assertNotIn("generation_to_first_receive_us", duplex)
                self.assertEqual(duplex["generation_to_first_play_us"], distribution([1900]))
                self.assertEqual(probe["first_received_mono_us"], "2")
                self.assertEqual(probe["first_received_observed_us"], "1050000")
                self.assertEqual(probe["submission_to_first_receive_us"], "50000")
                self.assertEqual(probe["generation_to_first_receive_us"], "")

    def test_underrun_transitions_and_horizon_clipping(self):
        def event(time, state):
            return dict(observed_us=time, underrun=state)
        buffers = [event(0, True), event(100, False), event(200, True),
                   event(250, True), event(300, False), event(450, True),
                   event(550, False)]
        horizon = (100, 500)
        self.assertEqual(underruns(list(reversed(buffers)), horizon),
                         dict(count=2, duration_us=150, start_us=100, end_us=500))
        self.assertEqual(underruns([], horizon)["duration_us"], 0)
        self.assertEqual(underruns([event(500, True)], horizon)["count"], 0)

    def test_catchup_drops_are_not_late_drops_or_played(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture(root, drop="catchup_drop")
            video = summarize(root)["tracks"]["video"]
        self.assertEqual(video["catchup_drop"], 1)
        self.assertEqual(video["late_drop"], 0)
        self.assertEqual(video["encoder_to_play_us"]["count"], 5)
        self.assertEqual(video["encoder_to_decoded_ready_us"]["count"], 6)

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

    def test_explicit_measurement_horizon(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture(root)
            path = root / "client/player.jsonl"
            with path.open("a") as output:
                for event in [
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

    def test_requires_exactly_one_valid_measurement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture(root)
            path = root / "client/player.jsonl"
            playback, measurement = path.read_text().rstrip("\n").rsplit("\n", 1)
            for horizons, message in [
                ([], "expected one player measurement event"),
                ([measurement, measurement], "expected one player measurement event"),
                ([json.dumps(dict(event="measurement", start_us=100, end_us=100))],
                 "invalid player measurement horizon"),
            ]:
                with self.subTest(horizons=horizons):
                    path.write_text("\n".join([playback, *horizons]) + "\n")
                    with self.assertRaisesRegex(ValueError, message):
                        summarize(root)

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
