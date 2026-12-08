import copy
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sweep


class SweepTest(unittest.TestCase):
    def write_artifacts(self, attempt_dir, entry, mode):
        artifacts = Path(attempt_dir) / "artifacts"
        (artifacts / "client").mkdir(parents=True)
        links = [
            {"from": "client", "to": "relay", "interface": "veth1"},
            {"from": "relay", "to": "server", "interface": "veth2"},
        ]
        (artifacts / "netem.json").write_text(json.dumps({
            "endpoints": [
                {"node": node, "interface": link["interface"], "qdisc": []}
                for link in links for node in (link["from"], link["to"])
            ],
        }))
        (artifacts / "topology.json").write_text(json.dumps({
            "links": links,
            "workload": "gaming",
            "mode": mode,
            "sweep": {
                "rtt_ms": entry["rtt_ms"],
                "d1_pct": entry["d1_pct"],
                "p1_basis_points": entry["p1_basis_points"],
                "p2_basis_points": entry["p2_basis_points"],
                "duration_s": 20,
            },
        }))
        (artifacts / "client" / "player.jsonl").write_text(json.dumps({
            "event": "measurement", "profile": "live", "target_us": 0,
            "start_us": 100, "end_us": 20_000_100, "duration_us": 20_000_000,
        }) + "\n")
        (artifacts / "summary.json").write_text(json.dumps({
            "profile": "live", "horizon_source": "measurement", "gaming": {},
        }))

    def test_names_and_delay_metadata_use_integer_units(self):
        self.assertEqual(
            sweep.cell_id(25, 10, 10),
            "rtt-025ms_d1-010pct_p1-0p1pct",
        )
        self.assertEqual(sweep.cell_id(25, 10, 0), "rtt-025ms_d1-010pct_p1-0pct")
        self.assertEqual(sweep.cell_id(25, 10, 100), "rtt-025ms_d1-010pct_p1-1pct")
        self.assertEqual(sweep.delay_metadata({
            "rtt_ms": 25, "d1_pct": 10,
        }), {
            "d1_rtt_us": 2500,
            "d2_rtt_us": 22500,
            "s1_one_way_us": 1250,
            "s2_one_way_us": 11250,
        })

    def test_defaults_are_one_job_and_grid_repeats(self):
        args = sweep.parser().parse_args(["run"])
        self.assertEqual(args.jobs, 1)
        self.assertIsNone(args.repeats)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sweep-grid.json"
            path.write_text(json.dumps({
                "rtt_ms": [25], "d1_pct": [10], "p1_basis_points": [10],
                "p2_basis_points": 0, "repeats": 3, "duration_s": 20,
            }))
            with patch.object(sweep, "GRID_PATH", path):
                self.assertEqual(sweep.read_grid()["repeats"], 3)

    def test_schedule_is_seeded_and_mode_order_alternates(self):
        cells = [
            {"cell_id": f"case-{i}", "rtt_ms": 25, "d1_pct": 10,
             "p1_basis_points": 10, "p2_basis_points": 0}
            for i in range(5)
        ]
        first = sweep.round_schedule(cells, 1, 123)
        self.assertEqual(first, sweep.round_schedule(cells, 1, 123))
        second = sweep.round_schedule(cells, 2, 123)
        self.assertTrue(all(item["modes"] == ["direct", "split"] for item in first))
        self.assertTrue(all(item["modes"] == ["split", "direct"] for item in second))

    def test_resume_appends_rounds_and_recovers_only_stale_running_attempts(self):
        cells = [
            {"cell_id": f"case-{i}", "rtt_ms": 25, "d1_pct": 10,
             "p1_basis_points": 10, "p2_basis_points": 0}
            for i in range(2)
        ]
        schedule = sweep.round_schedule(cells, 1, 123)
        old_schedule = copy.deepcopy(schedule)
        state = {
            "repeats": 1,
            "schedule": schedule,
            "seed": 123,
            "grid": {
                "rtt_ms": [25],
                "d1_pct": [10],
                "p1_basis_points": [10],
            },
        }
        sweep.append_schedule(state, 3)
        self.assertEqual(state["schedule"][:len(old_schedule)], old_schedule)
        self.assertEqual([item["repetition"] for item in state["schedule"]], [1, 1, 2, 2, 3, 3])
        extended = copy.deepcopy(state["schedule"])
        sweep.append_schedule(state, 3)
        self.assertEqual(state["schedule"], extended)

        with tempfile.TemporaryDirectory() as tmp:
            attempt = Path(tmp) / "case-0" / "rep-01" / "direct" / "attempt-01"
            attempt.mkdir(parents=True)
            case = next(item for item in schedule if item["cell_id"] == "case-0")
            self.assertEqual(sweep.next_attempt(tmp, case, "direct"), 2)
            stale = attempt / "trial.json"
            stale.write_text(json.dumps({"status": "running"}))
            complete = Path(tmp) / "case-1" / "rep-01" / "direct" / "attempt-01" / "trial.json"
            complete.parent.mkdir(parents=True)
            complete.write_text(json.dumps({"status": "complete"}))
            sweep.recover_running(tmp)
            recovered = json.loads(stale.read_text())
            self.assertEqual(recovered["status"], "interrupted")
            self.assertIn("finished_at", recovered)
            self.assertEqual(json.loads(complete.read_text()), {"status": "complete"})

    def test_jobs_allow_distinct_pairs_to_overlap_but_keep_each_pair_ordered(self):
        schedule = [
            {"cell_id": f"case-{i}", "repetition": 1, "modes": ["direct", "split"]}
            for i in range(2)
        ]
        lock = threading.Lock()
        barrier = threading.Barrier(2)
        active_pairs = set()
        maximum = 0
        failures = []

        def fake_run_mode(_sweep_dir, entry, mode, *_args):
            nonlocal maximum
            pair = (entry["cell_id"], entry["repetition"])
            with lock:
                if pair in active_pairs:
                    failures.append(f"overlapping modes for {pair}")
                active_pairs.add(pair)
                maximum = max(maximum, len(active_pairs))
            if mode == "direct":
                barrier.wait(timeout=2)
            time.sleep(0.01)
            with lock:
                active_pairs.remove(pair)
            return True

        with patch.object(sweep, "run_mode", side_effect=fake_run_mode):
            failed, interrupted = sweep.run_schedule(
                "/unused", schedule, "build", {}, 2, 0,
            )
        self.assertFalse(failed)
        self.assertIsNone(interrupted)
        self.assertEqual(maximum, 2)
        self.assertEqual(failures, [])

    def test_nonzero_attempt_is_retained_and_retry_uses_next_attempt(self):
        entry = {
            "cell_id": "rtt-025ms_d1-010pct_p1-0p1pct",
            "rtt_ms": 25, "d1_pct": 10, "p1_basis_points": 10,
            "p2_basis_points": 0, "repetition": 1,
        }
        build = {"launchers": {
            f"sweep-{entry['cell_id']}-direct": {"path": "/nix/store/fake/bin/launcher"},
        }}
        calls = []

        class Process:
            def __init__(self, pid, returncode):
                self.pid = pid
                self.returncode = returncode

            def wait(self, timeout=None):
                return self.returncode

        def launch(argv, **kwargs):
            calls.append((argv, kwargs))
            if len(calls) == 1:
                return Process(1, 7)
            self.write_artifacts(kwargs["cwd"], entry, "direct")
            return Process(2, 0)

        with tempfile.TemporaryDirectory() as tmp:
            active = {}
            active_lock = threading.Lock()
            stop_event = threading.Event()
            with patch.object(sweep.subprocess, "Popen", side_effect=launch):
                self.assertFalse(sweep.run_mode(
                    tmp, entry, "direct", "build", build, 2, 0, active,
                    active_lock, stop_event,
                ))
                self.assertTrue(sweep.run_mode(
                    tmp, entry, "direct", "build", build, 4, 0, active,
                    active_lock, stop_event,
                ))
            first = json.loads((Path(tmp) / entry["cell_id"] / "rep-01" / "direct"
                                / "attempt-01" / "trial.json").read_text())
            second = json.loads((Path(tmp) / entry["cell_id"] / "rep-01" / "direct"
                                 / "attempt-02" / "trial.json").read_text())
        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["exit_code"], 7)
        self.assertEqual(second["status"], "complete")
        self.assertEqual(second["jobs"], 4)
        self.assertEqual(second["d1_rtt_us"], 2500)
        self.assertEqual(second["s2_one_way_us"], 11250)
        self.assertEqual(calls[0][0], [build["launchers"][
            f"sweep-{entry['cell_id']}-direct"
        ]["path"]])
        self.assertEqual(Path(calls[0][1]["cwd"]).name, "attempt-01")

    def test_pinning_keeps_path_directory_dirty_identity_and_archive_root(self):
        metadata = {
            "resolvedUrl": "path:/tmp/source?dir=moq_cli/nixnet",
            "resolved": {"type": "path", "path": "/tmp/source", "dir": "moq_cli/nixnet"},
            "locked": {"type": "git", "dirtyRev": "abc-dirty", "narHash": "sha256-x"},
            "dirtyRevision": "abc-dirty",
        }
        archive = {"path": "/nix/store/source", "inputs": {"moq": {"type": "path"}}}
        results = iter((
            SimpleNamespace(stdout=json.dumps(metadata)),
            SimpleNamespace(stdout=json.dumps(archive)),
        ))
        with patch.object(sweep, "command", side_effect=lambda *a, **k: next(results)):
            build_id, build = sweep.pin_flake(
                "path:/tmp/source?dir=moq_cli/nixnet",
            )
        self.assertEqual(build["flake_ref"], "path:/nix/store/source?dir=moq_cli/nixnet")
        self.assertEqual(build["resolved_commit"], "abc-dirty")
        self.assertEqual(build["dirty_revision"], "abc-dirty")
        self.assertEqual(build["archive"]["inputs"]["moq"], {"type": "path"})
        self.assertEqual(build["build_id"], build_id)

    def test_interrupted_initial_build_can_resume_using_the_recorded_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = sweep.parser().parse_args([
                "run", "--results-dir", tmp, "--rtt-ms", "25", "--d1-pct", "10",
                "--p1-bps", "10", "--repeats", "1",
            ])
            with patch.object(sweep, "pin_flake", return_value=("original", {"launchers": {}})):
                with patch.object(sweep, "build_launchers", side_effect=KeyboardInterrupt):
                    self.assertEqual(sweep.run_new(args), 130)
            directory, = Path(tmp).iterdir()
            manifest = directory / "sweep.json"
            previous = json.loads(manifest.read_text())
            self.assertEqual(previous["invocations"][0]["status"], "interrupted")

            args = sweep.parser().parse_args(["resume", str(directory), "--repeats", "2"])
            with (
                patch.object(sweep, "pin_flake") as pin,
                patch.object(sweep, "build_launchers") as build,
                patch.object(sweep, "run_schedule", return_value=(False, None)) as run,
            ):
                self.assertEqual(sweep.resume(args), 0)
            pin.assert_not_called()
            self.assertEqual(len(build.call_args.args[2]), 2)
            self.assertEqual(run.call_args.args[2], "original")
            updated = json.loads(manifest.read_text())
            self.assertEqual(updated["invocations"][-1]["status"], "complete")
            self.assertEqual(updated["schedule"][:1], previous["schedule"])
            self.assertEqual(len(updated["schedule"]), 2)

    def test_explicit_version_override_preserves_the_original_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            manifest = path / "sweep.json"
            original = {
                "schema_version": 1, "repeats": 3, "schedule": [], "invocations": [],
                "default_build_id": "original", "builds": {"original": {"launchers": {}}},
            }
            manifest.write_text(json.dumps(original))
            argv = ["resume", tmp, "--flake", "another-ref"]
            with (
                patch.object(sweep, "pin_flake", return_value=("new", {"launchers": {}})),
                patch.object(sweep, "run_schedule", return_value=(False, None)) as run,
            ):
                with self.assertRaisesRegex(ValueError, "different pinned source"):
                    sweep.resume(sweep.parser().parse_args(argv))
                self.assertEqual(json.loads(manifest.read_text()), original)
                self.assertEqual(
                    sweep.resume(sweep.parser().parse_args([*argv, "--allow-version-mismatch"])), 0,
                )
            updated = json.loads(manifest.read_text())
            self.assertEqual(updated["default_build_id"], "original")
            self.assertEqual(updated["invocations"][-1]["build_id"], "new")
            self.assertEqual(run.call_args.args[2], "new")

    def test_completion_checks_sweep_artifacts_not_run_json_or_p99(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifacts = Path(tmp) / "artifacts"
            entry = {
                "rtt_ms": 25, "d1_pct": 10, "p1_basis_points": 10,
                "p2_basis_points": 0,
            }
            self.write_artifacts(tmp, entry, "direct")
            (artifacts / "run.json").write_text('{"sysctl": 00}')
            self.assertIsNone(sweep.artifact_error(Path(tmp), entry, "direct"))
            netem = json.loads((artifacts / "netem.json").read_text())
            netem["endpoints"].pop()
            (artifacts / "netem.json").write_text(json.dumps(netem))
            self.assertIn("four path endpoints", sweep.artifact_error(Path(tmp), entry, "direct"))


if __name__ == "__main__":
    unittest.main()
