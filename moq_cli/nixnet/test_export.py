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

from export import export


def write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


class ExportTest(unittest.TestCase):
    def test_fifo_collector(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pipes = [root / str(i) for i in range(4)]
            for pipe in pipes:
                os.mkfifo(pipe)
            process = subprocess.Popen([sys.executable, str(Path(__file__).with_name("collect.py")),
                                        str(root / "source.jsonl"), *map(str, pipes)])
            opened = threading.Barrier(5)
            interrupted = threading.Barrier(5)

            def send(pipe):
                with pipe.open("w") as output:
                    opened.wait(timeout=5)
                    interrupted.wait(timeout=5)
                    output.write("0 1/48000 -1024 -1024 123 K\n")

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
            self.assertEqual(len(records), 4)
            self.assertTrue(all(r["dts"] == -1024 and r["timebase_den"] == 48000 and r["keyframe"] and r["observed_us"] > 0
                                for r in records))

    def test_shift_drop_and_extra_relay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            track = "tos--audio"
            packets = []
            ingests = []
            for i in range(6):
                for stage in ("enc_post", "mux_pre"):
                    packets.append(dict(stage=stage, track=track, seq=i, dts=i * 1024 - 1024,
                                        pts=i * 1024 - 1024, timebase_num=1, timebase_den=48000,
                                        payload_bytes=100 + i, observed_us=1000 + i * 100))
                ingests.append(dict(event="ingest", track=track, group_id=0 if i == 5 else 1,
                                    object_id=10 if i == 4 else i + 7, accepted=i != 4,
                                    source_dts_ticks=i * 1024, source_timescale=48000,
                                    payload_bytes=100 + i, observed_us=1100 + i * 100))
            for stage in ("enc_post", "mux_pre"):
                packets.append(dict(stage=stage, track="tos--video", seq=0, dts=0,
                                    pts=0, timebase_num=1, timebase_den=25,
                                    payload_bytes=200, observed_us=1000))
            write(root / "server/source.jsonl", packets)
            apps = {"server": ingests, "client": [], "relay": [], "relay2": []}
            apps["client"].append(dict(event="subscription", state="accepted", track=track,
                                       start_group_id=1, start_object_id=7))
            for i in (0, 1, 3):
                apps["client"].extend([
                    dict(event="cache_ready", track=track, group_id=1, object_id=i + 7, observed_us=1200 + i),
                    dict(event="output_staged", track=track, group_id=1, object_id=i + 7,
                         observed_us=1300 + i, payload_byte_offset=1000 + i, fragment_seq=i,
                         output_dts=i * 1024, output_timescale=48000, declared_duration_ticks=1024),
                    dict(event="fifo_written", track=track, group_id=1, object_id=i + 7,
                         observed_us=1400 + i, payload_byte_offset=1000 + i)])
            write(root / "client/player.jsonl", [
                dict(event="playout", track=track, payload_byte_offset=1000 + i,
                     outcome="played", played_us=1500 + i * 100 + (7 if i == 1 else 0),
                     playout_due_us=1490 + i * 100, media_pts_us=i * 100, duration_us=100)
                for i in (0, 1, 3)] + [dict(event="playout", track="tos--video", payload_byte_offset=1, played_us=1500)])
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
            export(root)
            with (root / "frames.csv").open() as f:
                rows = [r for r in csv.DictReader(f) if r["track"] == track]
            self.assertEqual(len(rows), 6)
            self.assertEqual(rows[0]["played_us"], "1500")
            self.assertEqual(rows[1]["jitter_us"], "7")
            self.assertEqual(rows[1]["playout_lateness_us"], "17")
            self.assertEqual(rows[0]["cache_ready_us"], "1200")
            self.assertEqual(rows[1]["fragment_seq"], "1")
            self.assertEqual(rows[1]["output_dts"], "1024")
            self.assertEqual(rows[2]["status"], "output_missing")
            self.assertEqual(rows[3]["jitter_us"], "")
            self.assertEqual(rows[4]["status"], "ingest_rejected")
            self.assertEqual(rows[4]["played_us"], "")
            self.assertEqual(rows[5]["status"], "before_subscription")
            with (root / "transport.csv").open() as f:
                rows = list(csv.DictReader(f))
            objects = [r for r in rows if r["event"] in ("moqt:subgroup_object_created", "moqt:subgroup_object_parsed")]
            self.assertEqual(len(objects), 6)
            self.assertEqual({r["hop_id"] for r in objects}, {"rx0|tx0", "rx1|tx1", "rx2|tx2"})
            self.assertEqual({(r["stream_id"], r["track_alias"]) for r in objects}, {("4", "9"), ("8", "10"), ("12", "11")})
            self.assertTrue(all(r["group_id"] == "1" and r["object_id"] == "7" and r["subgroup_id"] == "7" and r["track"] == track for r in objects))
            headers = [r for r in rows if r["event"] in ("moqt:subgroup_header_created", "moqt:subgroup_header_parsed")]
            self.assertTrue(all(r["subgroup_id"] == "7" and r["track"] == track for r in headers))
            self.assertTrue(all(r["observed_us"] == ("" if r["local_cid"] == "rx2" else "1767323045125956") for r in objects))
            player_path = root / "client/player.jsonl"
            playback = [json.loads(line) for line in player_path.read_text().splitlines()]
            playback[1]["media_pts_us"] += 10
            playback.append(dict(event="buffer", track="tos--video", observed_us=1550, underrun=True))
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
