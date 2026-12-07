import csv
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from export import export
from summary import summarize


def write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


class ExportTest(unittest.TestCase):
    def test_call_joins_both_receivers_and_clips_to_common_window(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            topology = dict(workload="call", shared_clock=False,
                            clock_sync=dict(node_error_us=dict(client=100, server=200)))
            (root / "topology.json").write_text(json.dumps(topology))
            apps = {"client": [], "server": []}
            paths = [("client", "server", "peer-a--video", 200, 400),
                     ("server", "client", "peer-b--video", 300, 600)]
            for sender, receiver, track, start, late in paths:
                packets = []
                player = [dict(event="measurement", start_us=start, end_us=700,
                               profile="live", target_us=0)]
                for i, played in enumerate((start, late)):
                    for stage in ("enc_post", "mux_pre"):
                        packets.append(dict(stage=stage, track=track, seq=i, dts=i,
                                            timebase_num=1, timebase_den=30, payload_bytes=100 + i,
                                            observed_us=played - 100 - late // 100))
                    apps[sender].append(dict(event="ingest", track=track, group_id=0,
                                             object_id=i, accepted=True, source_dts_ticks=i,
                                             source_timescale=30, payload_bytes=100 + i))
                    apps[receiver].append(dict(event="output_staged", track=track, group_id=0,
                                               object_id=i, payload_byte_offset=1000 + i))
                    player.append(dict(event="playout", track=track, payload_byte_offset=1000 + i,
                                       outcome="played", played_us=played, decoded_ready_us=played - 1,
                                       playout_due_us=played, media_pts_us=i * 33_333, duration_us=33_333))
                write(root / sender / "source.jsonl", packets)
                write(root / receiver / "player.jsonl", player)
            for node, app in apps.items():
                write(root / node / "app.jsonl", app)
            with patch("export.validate_qlogs"):
                export(root)
            with (root / "frames.csv").open() as source:
                rows = list(csv.DictReader(source))
            self.assertEqual([(r["track"], r["payload_byte_offset"], r["played_us"]) for r in rows], [
                ("peer-a--video", "1000", "200"), ("peer-a--video", "1001", "400"),
                ("peer-b--video", "1000", "300"), ("peer-b--video", "1001", "600")])
            with patch("summary.report", return_value={"missing_connections": []}):
                result = summarize(root)
            self.assertEqual(result["common_window"], dict(start_us=300, end_us=700))
            self.assertEqual(result["endpoint_clock_error_bound_us"], 300)
            self.assertEqual(result["tracks"]["peer-a--video"]["played_frames"], 1)
            self.assertEqual(result["tracks"]["peer-a--video"]["encoder_to_play_us"]["median"], 104)
            self.assertEqual(result["tracks"]["peer-b--video"]["played_frames"], 2)
            self.assertEqual(result["tracks"]["peer-b--video"]["encoder_to_play_us"]["median"], 106)

    def test_fifo_collector(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pipes = [root / str(i) for i in range(2)]
            for pipe in pipes:
                os.mkfifo(pipe)
            process = subprocess.Popen([sys.executable, str(Path(__file__).parent.parent / "workloads" / "collect.py"),
                                        str(root / "source.jsonl"), *map(str, pipes)])
            opened = threading.Barrier(3)
            interrupted = threading.Barrier(3)

            def send(pipe):
                with pipe.open("w") as output:
                    opened.wait(timeout=5)
                    interrupted.wait(timeout=5)
                    output.write("0 1/24 1 1 123 K\n")

            writers = [threading.Thread(target=send, args=(pipe,)) for pipe in pipes]
            for writer in writers:
                writer.start()
            opened.wait(timeout=5)
            os.kill(process.pid, signal.SIGINT)
            interrupted.wait(timeout=5)
            for writer in writers:
                writer.join(timeout=5)
                self.assertFalse(writer.is_alive())
            self.assertEqual(process.wait(timeout=5), 0)
            records = [json.loads(line) for line in (root / "source.jsonl").read_text().splitlines()]
            self.assertEqual(len(records), 2)
            self.assertEqual({(r["track"], r["stage"]) for r in records},
                             {("tos--video", "enc_post"), ("tos--video", "mux_pre")})
            self.assertTrue(all(r["dts"] == 1 and r["timebase_den"] == 24 and r["keyframe"] and r["observed_us"] > 0
                                for r in records))

    def test_shift_drop_and_extra_relay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            track = "tos--video"
            packets = []
            ingests = []
            for i in range(6):
                for stage in ("enc_post", "mux_pre"):
                    packets.append(dict(stage=stage, track=track, seq=i, dts=i + 1,
                                        pts=i + 1, timebase_num=1, timebase_den=24,
                                        payload_bytes=100 + i, observed_us=1000 + i * 100))
                ingests.append(dict(event="ingest", track=track, group_id=0 if i == 5 else 1,
                                    object_id=10 if i == 4 else i + 7, accepted=i != 4,
                                    source_dts_ticks=i * 512, source_timescale=12288,
                                    payload_bytes=100 + i, observed_us=1100 + i * 100))
            write(root / "server/source.jsonl", packets)
            apps = {"server": ingests, "client": [], "relay": [], "relay2": []}
            apps["client"].append(dict(event="subscription", state="accepted", track=track,
                                       start_group_id=1, start_object_id=7))
            apps["relay"].append(dict(event="buffer", observed_us=900))
            apps["client"].append(dict(event="buffer", observed_us=1000))
            for i in (0, 1, 3):
                apps["client"].extend([
                    dict(event="cache_ready", track=track, group_id=1, object_id=i + 7, observed_us=1200 + i),
                    dict(event="output_staged", track=track, group_id=1, object_id=i + 7,
                         observed_us=1300 + i, payload_byte_offset=1000 + i, fragment_seq=i,
                         output_dts=i * 512, output_timescale=12288, declared_duration_ticks=512),
                    dict(event="fifo_written", track=track, group_id=1, object_id=i + 7,
                         observed_us=1400 + i, payload_byte_offset=1000 + i)])
            write(root / "client/player.jsonl", [
                dict(event="playout", track=track, payload_byte_offset=1000 + i,
                     outcome="played", played_us=1500 + i * 100 + (7 if i == 1 else 0),
                     playout_due_us=1490 + i * 100, media_pts_us=i * 100, duration_us=100)
                 for i in (0, 1, 3)] + [dict(event="buffer", observed_us=950)])
            for index, (sender, receiver) in enumerate((("server", "relay"), ("relay", "relay2"), ("relay2", "client"))):
                tx, rx = f"tx{index}", f"rx{index}"
                stream, alias = 4 + index * 4, 9 + index
                for node, local, peer, direction in ((sender, tx, rx, "tx"), (receiver, rx, tx, "rx")):
                    apps[node].append(dict(event="track_alias", track=track, local_cid=local,
                                           direction=direction, track_alias=alias))
                    header = "created" if direction == "tx" else "parsed"
                    reference = [] if local == "rx2" else [
                        dict(trace=dict(common_fields=dict(reference_time=dict(wall_clock_time="2026-01-02T03:04:05.123456789Z"))))]
                    write(root / node / "qlog" / f"{local}.qlog", reference + [
                        dict(name="moq_cli:connection_ids", data=dict(scid=local, peer_scid=peer)),
                        dict(name=f"moqt:subgroup_header_{header}", time=1.25,
                             data=dict(stream_id=stream, track_alias=alias, group_id=1, subgroup_id=None)),
                        dict(name=f"moqt:subgroup_object_{header}", time=2.5,
                             data=dict(stream_id=stream, group_id=1, subgroup_id=None, object_id=7))])
            for node, records in apps.items():
                write(root / node / "app.jsonl", records)
            archive = root / "server/qlog/tx0.qlog"
            subprocess.run(["zstd", "-q", "--rm", "--", str(archive)], check=True)
            export(root)
            self.assertFalse(archive.exists())
            with (root / "frames.csv").open() as f:
                rows = [r for r in csv.DictReader(f) if r["track"] == track]
            self.assertEqual(len(rows), 6)
            self.assertEqual(rows[0]["played_us"], "1500")
            self.assertEqual(rows[1]["jitter_us"], "7")
            self.assertEqual(rows[1]["playout_lateness_us"], "17")
            self.assertEqual(rows[0]["cache_ready_us"], "1200")
            self.assertEqual(rows[1]["fragment_seq"], "1")
            self.assertEqual(rows[1]["output_dts"], "512")
            self.assertEqual(rows[2]["status"], "output_missing")
            self.assertEqual(rows[3]["jitter_us"], "")
            self.assertEqual(rows[4]["status"], "ingest_rejected")
            self.assertEqual(rows[4]["played_us"], "")
            self.assertEqual(rows[5]["status"], "before_subscription")
            self.assertFalse((root / "transport.csv").exists())
            with (root / "buffers.csv").open() as f:
                self.assertEqual([(r["observed_us"], r["node"], r["source"]) for r in csv.DictReader(f)],
                                 [("900", "relay", "app"), ("950", "client", "player"),
                                  ("1000", "client", "app")])
            (root / "topology.json").write_text(json.dumps(dict(
                shared_clock=False,
                clock_sync=dict(max_pair_error_us=1000, node_error_us=dict(
                    server=700, relay=0, client=400)))))
            export(root)
            with (root / "frames.csv").open() as f:
                self.assertEqual(next(csv.DictReader(f))["latency_us"], "500")
            player_path = root / "client/player.jsonl"
            playback = [json.loads(line) for line in player_path.read_text().splitlines()]
            playback[1]["media_pts_us"] += 10
            playback.append(dict(event="buffer", track=track, observed_us=1608, underrun=True))
            write(player_path, playback)
            export(root)
            with (root / "frames.csv").open() as f:
                self.assertEqual([r for r in csv.DictReader(f) if r["track"] == track][1]["jitter_us"], "7")
            playback.extend([dict(event="buffer", track=track, observed_us=1800, underrun=True),
                             dict(event="buffer", track=track, observed_us=1550, reason="underrun", underrun=True)])
            write(player_path, playback)
            export(root)
            with (root / "frames.csv").open() as f:
                self.assertEqual([r for r in csv.DictReader(f) if r["track"] == track][1]["jitter_us"], "")
            playback = [e for e in playback if e.get("event") != "buffer"]
            playback[1]["media_pts_us"] = playback[0]["media_pts_us"]
            write(player_path, playback)
            export(root)
            with (root / "frames.csv").open() as f:
                self.assertEqual([r for r in csv.DictReader(f) if r["track"] == track][1]["jitter_us"], "")
            for path in root.glob("*/qlog/rx*.qlog"):
                records = [json.loads(line) for line in path.read_text().splitlines()]
                for record in records:
                    if record.get("name", "").startswith("moqt:"):
                        record["data"]["stream_id"] += 100
                write(path, records)
            with self.assertRaisesRegex(ValueError, "no reciprocal MoQT"):
                export(root)
            self.assertTrue((root / "frames.csv").exists())
            write(root / "server/app.jsonl", [r for r in apps["server"] if r.get("event") != "ingest"])
            with self.assertRaisesRegex(ValueError, "no source packet joined"):
                export(root)


if __name__ == "__main__":
    unittest.main()
