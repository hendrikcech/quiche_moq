#!/usr/bin/env python3
"""Run resumable paired local-path MoQ sweeps."""

import argparse
import concurrent.futures
import fcntl
import hashlib
import json
import os
import random
import re
import signal
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from tqdm import tqdm

NIXNET = Path(__file__).resolve().parent
GRID_PATH = NIXNET / "sweep-grid.json"
DEFAULT_RESULTS = NIXNET / "results"
MODES = ("direct", "split")
DURATION_S = 20


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def read_grid():
    grid = json.loads(GRID_PATH.read_text())
    for key in ("rtt_ms", "d1_pct", "p1_basis_points"):
        if not isinstance(grid.get(key), list) or not grid[key]:
            raise ValueError(f"sweep-grid.json needs a nonempty {key} array")
        if any(type(value) is not int or value < 0 for value in grid[key]):
            raise ValueError(f"sweep-grid.json {key} values must be nonnegative integers")
        if len(set(grid[key])) != len(grid[key]):
            raise ValueError(f"sweep-grid.json {key} values must be unique")
    if any(value == 0 for value in grid["rtt_ms"]):
        raise ValueError("sweep-grid.json rtt_ms values must be positive")
    if any(value > 100 for value in grid["d1_pct"]):
        raise ValueError("sweep-grid.json d1_pct values must be at most 100")
    if any(value > 10000 for value in grid["p1_basis_points"]):
        raise ValueError("sweep-grid.json p1_basis_points values must be at most 10000")
    if grid.get("p2_basis_points") != 0:
        raise ValueError("sweep-grid.json p2_basis_points must be zero")
    if type(grid.get("repeats")) is not int or grid["repeats"] < 1:
        raise ValueError("sweep-grid.json repeats must be a positive integer")
    if type(grid.get("duration_s")) is not int or grid["duration_s"] != DURATION_S:
        raise ValueError(f"sweep-grid.json duration_s must be {DURATION_S}")
    return grid


def cell_id(rtt_ms, d1_pct, p1_basis_points):
    whole, fraction = divmod(p1_basis_points, 100)
    p1_label = str(whole) if not fraction else f"{whole}p{fraction:02d}".rstrip("0")
    return f"rtt-{rtt_ms:03d}ms_d1-{d1_pct:03d}pct_p1-{p1_label}pct"


def select_values(values, selected, name):
    if selected is None:
        return list(values)
    invalid = set(selected) - set(values)
    if invalid:
        raise ValueError(f"unknown {name}: {', '.join(map(str, sorted(invalid)))}")
    requested = set(selected)
    return [value for value in values if value in requested]


def selected_cells(grid, args):
    rtts = select_values(grid["rtt_ms"], args.rtt_ms, "--rtt-ms")
    d1s = select_values(grid["d1_pct"], args.d1_pct, "--d1-pct")
    p1s = select_values(grid["p1_basis_points"], args.p1_bps, "--p1-bps")
    return [
        {
            "cell_id": cell_id(rtt, d1, p1),
            "rtt_ms": rtt,
            "d1_pct": d1,
            "p1_basis_points": p1,
            "p2_basis_points": 0,
        }
        for rtt in rtts for d1 in d1s for p1 in p1s
    ]


def round_schedule(cells, repetition, seed):
    cells = list(cells)
    random.Random(seed + repetition).shuffle(cells)
    modes = list(MODES if repetition % 2 else reversed(MODES))
    return [
        {**cell, "repetition": repetition, "modes": modes.copy()}
        for cell in cells
    ]


def timestamped_name(parent):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    base = f"moq-path-sweep-{stamp}"
    for suffix in range(1000):
        name = base if suffix == 0 else f"{base}-{suffix:02d}"
        path = parent / name
        try:
            path.mkdir(parents=True, exist_ok=False)
            return path
        except FileExistsError:
            continue
    raise FileExistsError(f"could not choose a unique sweep directory under {parent}")


def command(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def pin_flake(reference=None):
    reference = reference or str(NIXNET)
    if "#" in reference:
        raise ValueError("--flake must name a flake, not a package output")
    metadata = json.loads(command(
        "nix", "flake", "metadata", "--json", "--no-write-lock-file", reference,
        stdout=subprocess.PIPE, text=True,
    ).stdout)
    resolved_url = metadata.get("resolvedUrl")
    if not isinstance(resolved_url, str):
        raise ValueError("nix flake metadata did not return a resolved flake URL")
    archive = json.loads(command(
        "nix", "flake", "archive", "--json", "--no-write-lock-file", resolved_url,
        stdout=subprocess.PIPE, text=True,
    ).stdout)
    archive_path = archive.get("path")
    if not isinstance(archive_path, str) or not archive_path.startswith("/nix/store/"):
        raise ValueError("nix flake archive did not return an immutable store path")
    if metadata.get("path") is not None and metadata["path"] != archive_path:
        raise ValueError("flake source changed while it was being pinned; try again")
    resolved = metadata.get("resolved", {})
    directory = resolved.get("dir") if isinstance(resolved, dict) else None
    if directory is not None and (
        not isinstance(directory, str) or PurePosixPath(directory).is_absolute()
        or ".." in PurePosixPath(directory).parts
    ):
        raise ValueError("nix flake metadata returned an invalid source directory")
    flake_ref = f"path:{archive_path}" + (
        f"?dir={quote(directory, safe='/')}" if directory else ""
    )
    source_dir = Path(archive_path) / (directory or "")
    lock_path = source_dir / "flake.lock"
    lock_bytes = lock_path.read_bytes() if lock_path.is_file() else None
    locked = metadata.get("locked")
    resolved_commit = None
    for item in (locked, metadata.get("resolved")):
        if isinstance(item, dict):
            resolved_commit = item.get("rev") or item.get("dirtyRev")
            if resolved_commit:
                break
    identity = {
        "resolved_url": resolved_url,
        "resolved_commit": resolved_commit,
        "locked": locked,
        "dirty_revision": metadata.get("dirtyRevision"),
        "archive_path": archive_path,
        "source_dir": directory or "",
        "source_lock_sha256": (
            hashlib.sha256(lock_bytes).hexdigest() if lock_bytes is not None else None
        ),
    }
    build_id = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]
    return build_id, {
        "build_id": build_id,
        "reference": reference,
        "flake_ref": flake_ref,
        "resolved_url": resolved_url,
        "resolved_commit": resolved_commit,
        "dirty_revision": metadata.get("dirtyRevision"),
        "locked": locked,
        "metadata": metadata,
        "archive": archive,
        "archive_path": archive_path,
        "source_dir": directory or "",
        "source_lock": json.loads(lock_bytes) if lock_bytes is not None else None,
        "source_lock_sha256": identity["source_lock_sha256"],
        "launchers": {},
    }


def launcher_names(schedule):
    return list(dict.fromkeys(
        f"sweep-{entry['cell_id']}-{mode}"
        for entry in schedule for mode in entry["modes"]
    ))


def build_launchers(build_dir, build, names):
    build_dir = Path(build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)
    source_root = build_dir / "source"
    if not source_root.is_symlink():
        command("nix-store", "--realise", "--add-root", str(source_root), build["archive_path"],
                stdout=subprocess.DEVNULL)
    roots_dir = build_dir / "roots"
    roots_dir.mkdir(exist_ok=True)
    for index in range(1000):
        batch_dir = roots_dir / f"batch-{index:03d}"
        try:
            batch_dir.mkdir()
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError(f"could not choose a build root directory under {roots_dir}")
    prefix = batch_dir / "launcher"
    installables = [f"{build['flake_ref']}#{name}" for name in names]
    results = json.loads(command(
        "nix", "build", "--json", "--no-write-lock-file", "--out-link", str(prefix),
        *installables, stdout=subprocess.PIPE, text=True, cwd=build_dir,
    ).stdout)
    if len(results) != len(names):
        raise ValueError("nix build returned a different number of launcher outputs")
    launchers = {}
    for index, (name, result) in enumerate(zip(names, results)):
        output = result.get("outputs", {}).get("out")
        if not isinstance(output, str) or not output.startswith("/nix/store/"):
            raise ValueError(f"nix build returned no immutable output for {name}")
        root = Path(str(prefix) + (f"-{index}" if index else ""))
        executable = Path(output) / "bin" / name
        if not root.is_symlink() or root.resolve() != Path(output):
            raise ValueError(f"nix build did not create its expected GC root for {name}")
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError(f"built launcher is missing or not executable: {executable}")
        launchers[name] = {
            "path": str(executable),
            "output": output,
            "root": str(root),
        }
    build.setdefault("launchers", {}).update(launchers)
    build["built_at"] = timestamp()


def trial_path(sweep_dir, entry, mode, attempt):
    return (
        Path(sweep_dir) / entry["cell_id"] / f"rep-{entry['repetition']:02d}"
        / mode / f"attempt-{attempt:02d}"
    )


def trial_files(sweep_dir, entry, mode):
    directory = (
        Path(sweep_dir) / entry["cell_id"] / f"rep-{entry['repetition']:02d}" / mode
    )
    if not directory.exists():
        return []
    return sorted(directory.glob("attempt-*/trial.json"))


def next_attempt(sweep_dir, entry, mode):
    directory = (
        Path(sweep_dir) / entry["cell_id"] / f"rep-{entry['repetition']:02d}" / mode
    )
    attempts = [
        int(path.name.removeprefix("attempt-"))
        for path in directory.glob("attempt-*")
        if path.exists() and re.fullmatch(r"attempt-[0-9]+", path.name)
    ] if directory.exists() else []
    return max(attempts, default=0) + 1


def completed_trial(sweep_dir, entry, mode):
    for path in reversed(trial_files(sweep_dir, entry, mode)):
        try:
            if json.loads(path.read_text()).get("status") == "complete":
                return True
        except (OSError, ValueError):
            continue
    return False


def recover_running(sweep_dir, sweep=None):
    for path in Path(sweep_dir).glob("*/*/*/attempt-*/trial.json"):
        trial = json.loads(path.read_text())
        if trial.get("status") == "running":
            trial.update(
                status="interrupted",
                finished_at=timestamp(),
                error="controller exited before recording the launcher result",
            )
            atomic_json(path, trial)
    if sweep is not None:
        for invocation in sweep["invocations"]:
            if invocation.get("status") == "running":
                invocation.update(
                    status="interrupted",
                    finished_at=timestamp(),
                    error="controller exited before recording the invocation result",
                )


def delay_metadata(entry):
    total = entry["rtt_ms"] * 1000
    d1 = total * entry["d1_pct"] // 100
    d2 = total - d1
    return {
        "d1_rtt_us": d1,
        "d2_rtt_us": d2,
        "s1_one_way_us": d1 // 2,
        "s2_one_way_us": d2 // 2,
    }


def artifact_error(attempt_dir, entry, mode):
    artifacts = attempt_dir / "artifacts"
    if not artifacts.is_dir():
        return "launcher did not create ./artifacts"
    paths = {
        "netem": artifacts / "netem.json",
        "topology": artifacts / "topology.json",
        "player": artifacts / "client" / "player.jsonl",
        "summary": artifacts / "summary.json",
    }
    missing = [name for name, path in paths.items() if not path.is_file()]
    if missing:
        return "artifacts missing: " + ", ".join(missing)
    try:
        netem = json.loads(paths["netem"].read_text())
        topology = json.loads(paths["topology"].read_text())
        summary = json.loads(paths["summary"].read_text())
        events = [
            json.loads(line)
            for line in paths["player"].read_text().splitlines() if line.strip()
        ]
    except (OSError, ValueError) as exc:
        return f"invalid sweep artifact JSON: {exc}"

    if not isinstance(netem, dict) or not isinstance(topology, dict) or not isinstance(summary, dict):
        return "netem/topology/summary metadata must be JSON objects"
    links = topology.get("links")
    endpoints = netem.get("endpoints")
    if not isinstance(links, list) or not isinstance(endpoints, list):
        return "netem/topology metadata has no links or endpoints array"
    if any(not isinstance(endpoint, dict) for endpoint in endpoints) or any(
        not isinstance(event, dict) for event in events
    ):
        return "netem/player metadata has an invalid shape"
    if any(
        not isinstance(link, dict)
        or not isinstance(link.get("from"), str)
        or not isinstance(link.get("to"), str)
        or not isinstance(link.get("interface"), str)
        for link in links
    ) or any(
        not isinstance(endpoint.get("node"), str)
        or not isinstance(endpoint.get("interface"), str)
        for endpoint in endpoints
    ):
        return "netem/topology endpoint metadata has an invalid shape"
    expected_endpoints = {
        (node, link.get("interface"))
        for link in links if isinstance(link, dict)
        for node in (link.get("from"), link.get("to"))
    }
    observed_endpoints = {
        (endpoint.get("node"), endpoint.get("interface"))
        for endpoint in endpoints if isinstance(endpoint, dict)
    }
    if len(expected_endpoints) != 4 or len(endpoints) != 4 or observed_endpoints != expected_endpoints:
        return "netem metadata does not contain all four path endpoints"
    expected = {
        "rtt_ms": entry["rtt_ms"],
        "d1_pct": entry["d1_pct"],
        "p1_basis_points": entry["p1_basis_points"],
        "p2_basis_points": entry["p2_basis_points"],
        "duration_s": DURATION_S,
    }
    if topology.get("workload") != "gaming" or topology.get("mode") != mode:
        return "topology metadata does not match the gaming mode"
    if not isinstance(topology.get("sweep"), dict) or any(
        topology["sweep"].get(key) != value for key, value in expected.items()
    ):
        return "topology sweep metadata does not match the scheduled case"
    measurements = [event for event in events if event.get("event") == "measurement"]
    if len(measurements) != 1:
        return "player protocol must contain one measurement event"
    measurement = measurements[0]
    if (
        measurement.get("profile") != "live"
        or measurement.get("target_us") != 0
        or measurement.get("duration_us") != DURATION_S * 1_000_000
        or type(measurement.get("start_us")) is not int
        or type(measurement.get("end_us")) is not int
        or measurement["end_us"] - measurement["start_us"] != DURATION_S * 1_000_000
    ):
        return "player measurement is not a 20-second live run"
    if (
        summary.get("profile") != "live"
        or summary.get("horizon_source") != "measurement"
        or not isinstance(summary.get("gaming"), dict)
    ):
        return "summary does not contain the gaming live measurement"
    return None


def run_mode(sweep_dir, entry, mode, build_id, build, jobs, lock_fd, active,
             active_lock, stop_event):
    if completed_trial(sweep_dir, entry, mode):
        return True
    attempt = next_attempt(sweep_dir, entry, mode)
    attempt_dir = trial_path(sweep_dir, entry, mode, attempt)
    attempt_dir.mkdir(parents=True, exist_ok=False)
    trial = {
        "schema_version": 1,
        "cell_id": entry["cell_id"],
        "rtt_ms": entry["rtt_ms"],
        "d1_pct": entry["d1_pct"],
        "p1_basis_points": entry["p1_basis_points"],
        "p2_basis_points": entry["p2_basis_points"],
        "repetition": entry["repetition"],
        "mode": mode,
        "attempt": attempt,
        "build_id": build_id,
        "status": "running",
        "jobs": jobs,
        **delay_metadata(entry),
        "started_at": timestamp(),
    }
    trial_path_json = attempt_dir / "trial.json"
    atomic_json(trial_path_json, trial)
    executable = build["launchers"][f"sweep-{entry['cell_id']}-{mode}"]["path"]
    returncode = None
    error = None
    interrupted = False
    try:
        with (attempt_dir / "launch.log").open("wb") as log:
            with active_lock:
                if stop_event.is_set():
                    raise InterruptedError("controller interrupted before launch")
                process = subprocess.Popen(
                    [executable], cwd=attempt_dir, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True, pass_fds=(lock_fd,),
                )
                active[process.pid] = process
            while True:
                try:
                    returncode = process.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    if stop_event.is_set():
                        interrupted = True
                        try:
                            returncode = process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            try:
                                os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            returncode = process.wait()
                        break
        if stop_event.is_set():
            interrupted = True
        if interrupted:
            error = "launcher interrupted by controller signal"
        elif returncode:
            error = f"launcher exited with status {returncode}"
        else:
            error = artifact_error(attempt_dir, entry, mode)
    except InterruptedError as exc:
        interrupted = True
        error = str(exc)
    except (OSError, subprocess.SubprocessError) as exc:
        error = str(exc)
    finally:
        if "process" in locals():
            with active_lock:
                active.pop(process.pid, None)
    trial.update(
        status="interrupted" if interrupted else "complete" if error is None else "failed",
        finished_at=timestamp(),
        exit_code=returncode,
    )
    if error is not None:
        trial["error"] = error
    atomic_json(trial_path_json, trial)
    if error is not None and not interrupted:
        print(f"{attempt_dir}: {error} (see launch.log)", file=sys.stderr)
    return error is None


def run_pair(sweep_dir, entry, build_id, build, jobs, lock_fd, active,
             active_lock, stop_event, progress):
    successful = True
    for mode in entry["modes"]:
        if stop_event.is_set():
            break
        if not run_mode(sweep_dir, entry, mode, build_id, build, jobs, lock_fd,
                        active, active_lock, stop_event):
            successful = False
        if not stop_event.is_set():
            with progress.get_lock():
                progress.update()
                progress.set_postfix_str(f"{progress.total - progress.n} remaining")
    return successful


def run_schedule(sweep_dir, schedule, build_id, build, jobs, lock_fd):
    stop_event = threading.Event()
    received_signal = [None]
    active = {}
    active_lock = threading.Lock()
    old_handlers = {}

    def on_signal(signum, _frame):
        received_signal[0] = signum
        stop_event.set()
        with active_lock:
            for process in active.values():
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass

    for signum in (signal.SIGINT, signal.SIGTERM):
        old_handlers[signum] = signal.signal(signum, on_signal)
    failed = False
    try:
        total = sum(len(entry["modes"]) for entry in schedule)
        with tqdm(total=total, desc="Tests", unit="test",
                  postfix=f"{total} remaining") as progress, \
                concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = [
                pool.submit(run_pair, sweep_dir, entry, build_id, build, jobs, lock_fd,
                            active, active_lock, stop_event, progress)
                for entry in schedule
            ]
            for future in concurrent.futures.as_completed(futures):
                try:
                    failed |= not future.result()
                except Exception as error:
                    print(f"sweep worker failed: {error}", file=sys.stderr)
                    failed = True
    finally:
        for signum, handler in old_handlers.items():
            signal.signal(signum, handler)
    return failed, received_signal[0]


def acquire_lock(sweep_dir):
    lock = (Path(sweep_dir) / ".lock").open("a")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise ValueError("another sweep controller or launcher is still running")
    return lock


def append_schedule(sweep, repeats):
    if repeats < sweep["repeats"]:
        raise ValueError(f"--repeats cannot be less than the recorded {sweep['repeats']}")
    existing = {entry["cell_id"]: {key: entry[key] for key in (
        "cell_id", "rtt_ms", "d1_pct", "p1_basis_points", "p2_basis_points",
    )} for entry in sweep["schedule"]}
    grid = sweep["grid"]
    indexes = {
        key: {value: index for index, value in enumerate(grid[key])}
        for key in ("rtt_ms", "d1_pct", "p1_basis_points")
    }
    cells = sorted(existing.values(), key=lambda cell: tuple(
        indexes[key][cell[key]] for key in ("rtt_ms", "d1_pct", "p1_basis_points")
    ))
    for repetition in range(sweep["repeats"] + 1, repeats + 1):
        sweep["schedule"].extend(round_schedule(cells, repetition, sweep["seed"]))
    sweep["repeats"] = repeats


def begin_invocation(sweep, action, jobs, build_id):
    invocation = {
        "action": action,
        "jobs": jobs,
        "build_id": build_id,
        "repeats": sweep["repeats"],
        "started_at": timestamp(),
        "status": "running",
    }
    sweep["invocations"].append(invocation)
    return invocation


def finish_invocation(sweep_dir, sweep, invocation, failed, interrupted):
    invocation["finished_at"] = timestamp()
    invocation["status"] = "interrupted" if interrupted else "failed" if failed else "complete"
    atomic_json(Path(sweep_dir) / "sweep.json", sweep)


def run_invocation(sweep_dir, sweep, action, jobs, build_id, lock_fd):
    build = sweep["builds"][build_id]
    pending = []
    for entry in sweep["schedule"]:
        modes = [mode for mode in entry["modes"] if not completed_trial(sweep_dir, entry, mode)]
        if modes:
            pending.append({**entry, "modes": modes})

    invocation = begin_invocation(sweep, action, jobs, build_id)
    manifest_path = sweep_dir / "sweep.json"
    atomic_json(manifest_path, sweep)
    needed = [name for name in launcher_names(pending) if name not in build["launchers"]]
    try:
        if needed:
            build_launchers(sweep_dir / "builds" / build_id, build, needed)
            atomic_json(manifest_path, sweep)
        failed, received_signal = run_schedule(sweep_dir, pending, build_id, build, jobs, lock_fd)
    except KeyboardInterrupt:
        failed, received_signal = False, signal.SIGINT
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        invocation["error"] = str(error)
        finish_invocation(sweep_dir, sweep, invocation, failed=True, interrupted=False)
        raise
    finish_invocation(sweep_dir, sweep, invocation, failed, received_signal is not None)
    return 128 + received_signal if received_signal is not None else int(failed)


def run_new(args):
    grid = read_grid()
    repeats = grid["repeats"] if args.repeats is None else args.repeats
    if repeats < 1:
        raise ValueError("--repeats must be positive")
    cells = selected_cells(grid, args)
    if not cells:
        raise ValueError("selection contains no sweep cases")
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(2**63)
    schedule = [
        item
        for repetition in range(1, repeats + 1)
        for item in round_schedule(cells, repetition, seed)
    ]
    build_id, build = pin_flake(args.flake)
    results_dir = Path(args.results_dir or DEFAULT_RESULTS)
    results_dir.mkdir(parents=True, exist_ok=True)
    results_dir = results_dir.resolve()
    sweep_dir = timestamped_name(results_dir)
    print(f"Sweep directory: {sweep_dir}", flush=True)
    lock = acquire_lock(sweep_dir)
    try:
        axes = ("rtt_ms", "d1_pct", "p1_basis_points")
        sweep = {
            "schema_version": 1,
            "grid": {**{axis: list(dict.fromkeys(cell[axis] for cell in cells)) for axis in axes},
                     "p2_basis_points": grid["p2_basis_points"]},
            "workload": "gaming",
            "backend": "quiche",
            "profile": "live",
            "duration_s": grid["duration_s"],
            "repeats": repeats,
            "seed": seed,
            "schedule": schedule,
            "builds": {build_id: build},
            "default_build_id": build_id,
            "invocations": [],
        }
        return run_invocation(sweep_dir, sweep, "run", args.jobs, build_id, lock.fileno())
    finally:
        lock.close()


def resume(args):
    sweep_dir = args.sweep_dir.resolve()
    if not (sweep_dir / "sweep.json").is_file():
        raise ValueError(f"not a sweep directory: {sweep_dir}")
    lock = acquire_lock(sweep_dir)
    try:
        sweep = json.loads((sweep_dir / "sweep.json").read_text())
        if sweep.get("schema_version") != 1:
            raise ValueError("unsupported sweep schema")
        if args.repeats is not None:
            if args.repeats < 1:
                raise ValueError("--repeats must be positive")
            append_schedule(sweep, args.repeats)
        build_id = sweep["default_build_id"]
        if args.flake is not None:
            requested_id, requested_build = pin_flake(args.flake)
            if requested_id != build_id:
                if not args.allow_version_mismatch:
                    raise ValueError(
                        "--flake resolves to a different pinned source; pass "
                        "--allow-version-mismatch to use it for pending attempts"
                    )
                build_id = requested_id
                sweep["builds"].setdefault(build_id, requested_build)
        recover_running(sweep_dir, sweep)
        return run_invocation(sweep_dir, sweep, "resume", args.jobs, build_id, lock.fileno())
    finally:
        lock.close()


def positive_int(value):
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="action", required=True)
    run = commands.add_parser("run", help="create and run a paired local path sweep")
    run.add_argument("--repeats", type=positive_int)
    run.add_argument("--jobs", type=positive_int, default=1)
    run.add_argument("--seed", type=int)
    run.add_argument("--results-dir", type=Path)
    run.add_argument("--flake")
    run.add_argument("--rtt-ms", type=int, action="append")
    run.add_argument("--d1-pct", type=int, action="append")
    run.add_argument("--p1-bps", type=int, action="append")
    resume_parser = commands.add_parser("resume", help="resume a retained sweep")
    resume_parser.add_argument("sweep_dir", type=Path)
    resume_parser.add_argument("--repeats", type=positive_int)
    resume_parser.add_argument("--jobs", type=positive_int, default=1)
    resume_parser.add_argument("--flake")
    resume_parser.add_argument("--allow-version-mismatch", action="store_true")
    return result


def main():
    args = parser().parse_args()
    try:
        status = run_new(args) if args.action == "run" else resume(args)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
