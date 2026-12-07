import csv
import json
import tempfile
import unittest
from pathlib import Path

from compare import parse_run, plot_line
import matplotlib.pyplot as plt


class CompareTest(unittest.TestCase):
    def test_samples_and_forward_direction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "moq-remote-stl2_fra_sto-split-123"
            root.mkdir()
            (root / "client").mkdir()
            track = dict(played_frames=2, catchup_drop=1, late_drop=0,
                         underrun=dict(count=1, duration_us=5000))
            connection = dict(id="server--client", role="measured_path",
                              endpoints=[dict(node="server"), dict(node="client")],
                              directions=[
                                  dict(**{"from": "client", "to": "server"},
                                       quic=dict(repeated_stream_bytes=999)),
                                  dict(**{"from": "server", "to": "client"},
                                       quic=dict(repeated_stream_bytes=12)),
                              ])
            (root / "summary.json").write_text(json.dumps(dict(
                tracks={"tos--video": track}, gaming={},
                moq_connections=dict(connections=[connection]))))
            rows = [
                dict(track="tos--video", status="played", payload_byte_offset=1,
                     encoded_us=1000, jitter_us=-2000),
                dict(track="tos--video", status="played", payload_byte_offset=2,
                     encoded_us=5000, jitter_us=1000),
                dict(track="tos--video", status="played", payload_byte_offset=2,
                     encoded_us=5000, jitter_us=1000),
            ]
            with (root / "frames.csv").open("w") as file:
                writer = csv.DictWriter(file, fieldnames=rows[0])
                writer.writeheader()
                writer.writerows(rows)
            events = [dict(event="playout", track="tos--video", outcome="played",
                           payload_byte_offset=i, played_us=t) for i, t in [(1, 4000), (2, 6000)]]
            (root / "client/player.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
            (root / "probes.csv").write_text("play_latency_us\n9000\n\n")
            topology, workload, mode, values, repeated, warnings = parse_run(root)
            self.assertEqual((topology, workload, mode), ("stl2_fra_sto", "gaming", "split"))
            self.assertEqual(values["latency"], [3])
            self.assertEqual(values["jitter"], [2])
            self.assertEqual(values["probe"], [9])
            self.assertEqual(values["underrun_duration"], 5)
            self.assertEqual(list(repeated.values()), [12])
            self.assertEqual(warnings, [])

    def test_single_sample_ecdf_and_percentiles(self):
        fig, ax = plt.subplots()
        try:
            plot_line(ax, [4], "direct", 1, "blue")
            self.assertEqual(list(ax.lines[0].get_ydata()), [0, 1])
            self.assertIn("p99=4", ax.lines[0].get_label())
        finally:
            plt.close(fig)


if __name__ == "__main__":
    unittest.main()
