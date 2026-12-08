import csv
import json
import re
import tempfile
import unittest
from pathlib import Path

from heatmap import generate


class HeatmapTest(unittest.TestCase):
    def make_sweep(self, root):
        schedule = []
        for repetition in range(3):
            schedule.append(dict(cell_id="cell-a", rtt_ms=50, d1_pct=25,
                                 p1_basis_points=10, p2_basis_points=0,
                                 repetition=repetition, modes=["direct", "split"]))
        sweep = dict(
            schema_version=1,
            grid=dict(rtt_ms=[50], d1_pct=[25], p1_basis_points=[0, 10, 100],
                      p2_basis_points=0),
            workload="gaming", backend="quiche", profile="live", duration_s=20,
            repeats=3, seed=7, schedule=schedule,
            builds={"b1": {"revision": "abc123"}}, default_build_id="b1", invocations=[])
        (root / "sweep.json").write_text(json.dumps(sweep))

    def write_trial(self, root, repetition, mode, status, p99_us=None, attempt=1):
        # Deliberately use non-semantic names to prove grouping comes from metadata.
        path = root / f"case-{repetition}" / f"arbitrary-{mode}" / f"attempt-{attempt}"
        path.mkdir(parents=True)
        trial = dict(schema_version=1, cell_id="cell-a", rtt_ms=50, d1_pct=25,
                     p1_basis_points=10, p2_basis_points=0, repetition=repetition,
                     mode=mode, attempt=attempt, build_id="b1", status=status, jobs=[])
        (path / "trial.json").write_text(json.dumps(trial))
        if status == "complete":
            artifacts = path / "artifacts"
            artifacts.mkdir()
            distribution = dict(count=0 if p99_us is None else 10, p50=p99_us,
                                p95=p99_us, p99=p99_us)
            summary = dict(tracks={"tos--video": dict(
                encoder_to_play_us=distribution,
                join_coverage=dict(joined_playout=9, player_playout=10,
                                   source_fraction=.9, player_fraction=.9))})
            (artifacts / "summary.json").write_text(json.dumps(summary))

    def test_paired_partial_metrics_provenance_and_pdf(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_sweep(root)
            self.write_trial(root, 0, "direct", "complete", 10_000)
            self.write_trial(root, 0, "split", "complete", 8_000)
            self.write_trial(root, 1, "direct", "complete", 0)
            self.write_trial(root, 1, "split", "complete", 3_000)
            self.write_trial(root, 2, "direct", "failed", attempt=1)
            self.write_trial(root, 2, "direct", "complete", attempt=2)
            self.assertEqual(generate(root), (6, 3))

            with (root / "cells.csv").open(newline="") as source:
                cells = list(csv.DictReader(source))
            cell = next(row for row in cells if row["p1_basis_points"] == "10")
            self.assertEqual(cell["direct_expected"], "3")
            self.assertEqual(cell["split_expected"], "3")
            self.assertEqual(cell["direct_n"], "2")
            self.assertEqual(cell["split_n"], "2")
            self.assertEqual(cell["pair_n"], "2")
            self.assertEqual(cell["relative_n"], "1")
            self.assertEqual(float(cell["split_median_ms"]), 5.5)
            self.assertEqual(float(cell["relative_median_pct"]), 20)
            self.assertEqual(float(cell["paired_median_ms"]), -0.5)
            self.assertAlmostEqual(float(cell["direct_sd_ms"]), 10 / 2 ** 0.5)
            self.assertAlmostEqual(float(cell["split_sd_ms"]), 5 / 2 ** 0.5)
            self.assertAlmostEqual(float(cell["paired_sd_ms"]), 5 / 2 ** 0.5)

            with (root / "runs.csv").open(newline="") as source:
                runs = list(csv.DictReader(source))
            failed = next(row for row in runs if row["repetition"] == "2" and row["mode"] == "direct")
            self.assertEqual(failed["status"], "complete")
            self.assertEqual(failed["failed_attempts"], "1")
            self.assertEqual(failed["summary_count"], "0")
            self.assertEqual(failed["metric_available"], "False")
            missing = next(row for row in runs if row["repetition"] == "2" and row["mode"] == "split")
            self.assertEqual(missing["status"], "missing")
            complete = next(row for row in runs if row["repetition"] == "0" and row["mode"] == "direct")
            self.assertEqual(complete["summary_count"], "10")
            self.assertEqual(complete["joined_playout"], "9")
            self.assertEqual(complete["player_playout"], "10")

            pdf = (root / "heatmaps.pdf").read_bytes()
            self.assertTrue(pdf.startswith(b"%PDF"))
            self.assertEqual(len(re.findall(rb"/Type\s*/Page\b", pdf)), 4)

    def test_duplicate_complete_attempts_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_sweep(root)
            self.write_trial(root, 0, "direct", "complete", 10_000, attempt=1)
            self.write_trial(root, 0, "direct", "complete", 11_000, attempt=2)
            with self.assertRaisesRegex(ValueError, "multiple complete attempts"):
                generate(root)

    def test_mixed_completed_builds_require_explicit_permission(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_sweep(root)
            sweep = json.loads((root / "sweep.json").read_text())
            sweep["builds"]["b2"] = {"revision": "def456"}
            (root / "sweep.json").write_text(json.dumps(sweep))
            self.write_trial(root, 0, "direct", "complete", 10_000)
            path = next(root.glob("case-0/arbitrary-direct/attempt-1/trial.json"))
            trial = json.loads(path.read_text())
            trial["build_id"] = "b2"
            path.write_text(json.dumps(trial))
            self.write_trial(root, 0, "split", "complete", 8_000)
            with self.assertRaisesRegex(ValueError, "multiple build IDs"):
                generate(root)
            generate(root, allow_version_mismatch=True)
            with (root / "runs.csv").open(newline="") as source:
                rows = list(csv.DictReader(source))
            self.assertEqual({row["build_mismatch"] for row in rows}, {"True"})
            self.assertTrue(all("cross-build" in row["comparison_label"] for row in rows))


if __name__ == "__main__":
    unittest.main()
