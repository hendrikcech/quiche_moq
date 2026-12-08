#!/usr/bin/env python3
"""Build per-sweep p99 latency heatmaps and CSV provenance."""

import argparse
import csv
import json
import math
import os
from pathlib import Path
import statistics

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.colors import Normalize
from matplotlib.cm import ScalarMappable
from matplotlib.patches import Rectangle


TRACK = "tos--video"
P1_PANELS = (0, 10, 100)
MODES = ("direct", "split")
STATUSES = ("running", "complete", "failed", "interrupted")
VIEWS = (
    ("split_median_ms", "Split p99 encoder-to-playout latency", "Latency (ms)", False,
     "split_n", "split_expected", "viridis"),
    ("relative_median_pct", "Relative paired p99 improvement", "Improvement (%, positive favors split)", True,
     "relative_n", "paired_expected", "coolwarm"),
    ("paired_median_ms", "Paired absolute p99 improvement", "Improvement (ms, positive favors split)", True,
     "pair_n", "paired_expected", "coolwarm"),
    ("paired_sd_ms", "Paired improvement sample standard deviation", "Standard deviation (ms)", False,
     "pair_n", "paired_expected", "viridis"),
)


def _read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{path}: cannot read JSON: {error}") from error


def _number(value, label, nullable=False):
    if value is None and nullable:
        return None
    try:
        finite = math.isfinite(value)
    except (OverflowError, TypeError):
        finite = False
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not finite:
        raise ValueError(f"{label}: expected a finite number")
    return value


def _integer(value, label, minimum=None):
    if type(value) is not int or (minimum is not None and value < minimum):
        raise ValueError(f"{label}: expected an integer" +
                         (f" >= {minimum}" if minimum is not None else ""))
    return value


def _object(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label}: expected an object")
    return value


def load_plan(root):
    """Validate sweep.json and return its grid, ordered plans, and build metadata."""
    sweep = _object(_read_json(root / "sweep.json"), "sweep.json")
    if _integer(sweep.get("schema_version"), "sweep.json schema_version") != 1:
        raise ValueError("sweep.json: unsupported schema_version")
    grid = _object(sweep.get("grid"), "sweep.json grid")
    axes = {}
    for key in ("rtt_ms", "d1_pct", "p1_basis_points"):
        raw = grid.get(key)
        if not isinstance(raw, list) or not raw:
            raise ValueError(f"sweep.json grid.{key}: expected a nonempty array")
        values = [_number(value, f"sweep.json grid.{key}") for value in raw]
        if len(set(values)) != len(values):
            raise ValueError(f"sweep.json grid.{key}: duplicate values")
        axes[key] = values
    if any(value < 0 for value in axes["rtt_ms"]):
        raise ValueError("sweep.json grid.rtt_ms: values must be nonnegative")
    if any(value < 0 or value > 100 for value in axes["d1_pct"]):
        raise ValueError("sweep.json grid.d1_pct: values must be between 0 and 100")
    if any(value < 0 for value in axes["p1_basis_points"]):
        raise ValueError("sweep.json grid.p1_basis_points: values must be nonnegative")
    p2 = _integer(grid.get("p2_basis_points"), "sweep.json grid.p2_basis_points")
    if p2 != 0:
        raise ValueError("sweep.json grid.p2_basis_points: expected 0")

    builds = _object(sweep.get("builds"), "sweep.json builds")
    if not builds or any(not isinstance(key, str) or not key for key in builds):
        raise ValueError("sweep.json builds: expected nonempty build IDs")
    for build_id, metadata in builds.items():
        _object(metadata, f"sweep.json builds[{build_id!r}]")
    default_build_id = sweep.get("default_build_id")
    if not isinstance(default_build_id, str) or default_build_id not in builds:
        raise ValueError("sweep.json default_build_id: unknown build ID")

    schedule = sweep.get("schedule")
    if not isinstance(schedule, list) or not schedule:
        raise ValueError("sweep.json schedule: expected a nonempty array")
    plans, cell_ids, coordinates = [], {}, {}
    by_key = {}
    valid_axes = {
        "rtt_ms": set(axes["rtt_ms"]),
        "d1_pct": set(axes["d1_pct"]),
        "p1_basis_points": set(axes["p1_basis_points"]),
    }
    for index, raw in enumerate(schedule):
        entry = _object(raw, f"sweep.json schedule[{index}]")
        cell_id = entry.get("cell_id")
        if not isinstance(cell_id, str) or not cell_id:
            raise ValueError(f"sweep.json schedule[{index}].cell_id: expected a nonempty string")
        rtt = _number(entry.get("rtt_ms"), f"schedule[{index}].rtt_ms")
        d1 = _number(entry.get("d1_pct"), f"schedule[{index}].d1_pct")
        p1 = _integer(entry.get("p1_basis_points"), f"schedule[{index}].p1_basis_points")
        entry_p2 = _integer(entry.get("p2_basis_points"), f"schedule[{index}].p2_basis_points")
        repetition = _integer(entry.get("repetition"), f"schedule[{index}].repetition", 0)
        if entry_p2 != 0:
            raise ValueError(f"schedule[{index}].p2_basis_points: expected 0")
        if rtt not in valid_axes["rtt_ms"] or d1 not in valid_axes["d1_pct"] or p1 not in valid_axes["p1_basis_points"]:
            raise ValueError(f"sweep.json schedule[{index}]: coordinates are outside the grid")
        coord = (rtt, d1, p1, entry_p2)
        if cell_id in cell_ids and cell_ids[cell_id] != coord:
            raise ValueError(f"sweep.json: cell_id {cell_id!r} has conflicting coordinates")
        if coord in coordinates and coordinates[coord] != cell_id:
            raise ValueError(f"sweep.json: coordinates {coord!r} have multiple cell IDs")
        cell_ids[cell_id], coordinates[coord] = coord, cell_id
        modes = entry.get("modes")
        if (not isinstance(modes, list) or not modes or
                any(not isinstance(mode, str) or mode not in MODES for mode in modes) or
                len(set(modes)) != len(modes)):
            raise ValueError(f"sweep.json schedule[{index}].modes: expected unique direct/split modes")
        for mode in modes:
            key = (cell_id, repetition, mode)
            if key in by_key:
                raise ValueError(f"sweep.json: duplicate planned run {key!r}")
            plan = dict(cell_id=cell_id, rtt_ms=rtt, d1_pct=d1, p1_basis_points=p1,
                        p2_basis_points=entry_p2, repetition=repetition, mode=mode)
            by_key[key] = plan
            plans.append(plan)
    return sweep, axes, plans, by_key, coordinates, builds


def _trial_files(root):
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = [name for name in subdirs if name != "artifacts"]
        if "trial.json" in files:
            yield Path(directory) / "trial.json"


def _load_summary(path):
    summary = _object(_read_json(path), str(path))
    tracks = _object(summary.get("tracks"), f"{path} tracks")
    track = tracks.get(TRACK, {})
    _object(track, f"{path} tracks.{TRACK}")
    distribution = track.get("encoder_to_play_us", {})
    _object(distribution, f"{path} encoder_to_play_us")
    count = distribution.get("count")
    if count is not None:
        count = _integer(count, f"{path} encoder_to_play_us.count", 0)
    p99 = _number(distribution.get("p99"), f"{path} encoder_to_play_us.p99", nullable=True)
    if p99 is not None and p99 < 0:
        raise ValueError(f"{path} encoder_to_play_us.p99: must be nonnegative")
    coverage = track.get("join_coverage", {})
    _object(coverage, f"{path} join_coverage")
    return dict(p99_us=p99, count=count, coverage=coverage)


def load_trials(root, by_key, builds):
    attempts = {key: [] for key in by_key}
    seen = set()
    required = ("cell_id", "rtt_ms", "d1_pct", "p1_basis_points",
                "p2_basis_points", "repetition", "mode", "attempt", "build_id", "status")
    for path in sorted(_trial_files(root)):
        trial = _object(_read_json(path), str(path))
        if _integer(trial.get("schema_version"), f"{path} schema_version") != 1:
            raise ValueError(f"{path}: unsupported schema_version")
        missing = [key for key in required if key not in trial]
        if missing:
            raise ValueError(f"{path}: missing metadata fields {', '.join(missing)}")
        cell_id = trial["cell_id"]
        if not isinstance(cell_id, str) or not cell_id:
            raise ValueError(f"{path} cell_id: expected a nonempty string")
        repetition = _integer(trial["repetition"], f"{path} repetition", 0)
        mode = trial["mode"]
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError(f"{path} mode: unsupported value {mode!r}")
        key = (cell_id, repetition, mode)
        if key not in by_key:
            raise ValueError(f"{path}: trial does not match a planned logical run: {key!r}")
        planned = by_key[key]
        metadata = {
            "cell_id": cell_id,
            "rtt_ms": _number(trial["rtt_ms"], f"{path} rtt_ms"),
            "d1_pct": _number(trial["d1_pct"], f"{path} d1_pct"),
            "p1_basis_points": _integer(trial["p1_basis_points"], f"{path} p1_basis_points"),
            "p2_basis_points": _integer(trial["p2_basis_points"], f"{path} p2_basis_points"),
            "repetition": repetition,
            "mode": mode,
        }
        if any(metadata[name] != planned[name] for name in metadata):
            raise ValueError(f"{path}: trial metadata disagrees with its scheduled run")
        attempt = trial["attempt"]
        if isinstance(attempt, bool) or not isinstance(attempt, (int, str)) or str(attempt) == "":
            raise ValueError(f"{path} attempt: expected a nonempty string or integer")
        build_id = trial["build_id"]
        if not isinstance(build_id, str) or build_id not in builds:
            raise ValueError(f"{path} build_id: unknown build ID {build_id!r}")
        status = trial["status"]
        if status not in STATUSES:
            raise ValueError(f"{path} status: unsupported value {status!r}")
        unique_key = (*key, str(attempt))
        if unique_key in seen:
            raise ValueError(f"{path}: duplicate attempt metadata {unique_key!r}")
        seen.add(unique_key)
        record = dict(path=path, metadata=metadata, attempt=str(attempt),
                      build_id=build_id, status=status, summary=None, summary_path=None,
                      jobs=trial.get("jobs"), started_at=trial.get("started_at"),
                      finished_at=trial.get("finished_at"))
        if status == "complete":
            summary_path = path.parent / "artifacts" / "summary.json"
            record["summary_path"] = summary_path
            if summary_path.exists():
                record["summary"] = _load_summary(summary_path)
        attempts[key].append(record)

    for key, records in attempts.items():
        complete = [record for record in records if record["status"] == "complete"]
        if len(complete) > 1:
            paths = ", ".join(str(record["path"]) for record in complete)
            raise ValueError(f"multiple complete attempts for {key!r}: {paths}")
    return attempts


def _median(values):
    return statistics.median(values) if values else None


def aggregate(axes, plans, attempts, coordinates):
    expected = {}
    values = {}
    for plan in plans:
        coord = (plan["rtt_ms"], plan["d1_pct"], plan["p1_basis_points"], plan["p2_basis_points"])
        expected.setdefault(coord, {mode: set() for mode in MODES})[plan["mode"]].add(plan["repetition"])
        key = (plan["cell_id"], plan["repetition"], plan["mode"])
        records = attempts[key]
        complete = next((record for record in records if record["status"] == "complete"), None)
        if complete and complete["summary"] and complete["summary"]["p99_us"] is not None:
            values.setdefault(coord, {mode: {} for mode in MODES})[plan["mode"]][plan["repetition"]] = (
                complete["summary"]["p99_us"] / 1000)

    cells = {}
    panel_p1s = sorted(set(axes["p1_basis_points"]) | set(P1_PANELS))
    for rtt in axes["rtt_ms"]:
        for d1 in axes["d1_pct"]:
            for p1 in panel_p1s:
                coord = (rtt, d1, p1, 0)
                by_mode = values.get(coord, {mode: {} for mode in MODES})
                direct, split = by_mode["direct"], by_mode["split"]
                paired_reps = direct.keys() & split.keys()
                improvements = [direct[rep] - split[rep] for rep in paired_reps]
                relative = [100 * (direct[rep] - split[rep]) / direct[rep]
                            for rep in paired_reps if direct[rep] != 0]
                expected_modes = expected.get(coord, {mode: set() for mode in MODES})
                pair_expected = len(expected_modes["direct"] & expected_modes["split"])
                cells[coord] = dict(
                    direct_n=len(direct), split_n=len(split), pair_n=len(improvements),
                    relative_n=len(relative),
                    direct_expected=len(expected_modes["direct"]),
                    split_expected=len(expected_modes["split"]),
                    paired_expected=pair_expected,
                    direct_median_ms=_median(direct.values()),
                    split_median_ms=_median(split.values()),
                    direct_sd_ms=statistics.stdev(direct.values()) if len(direct) >= 2 else None,
                    split_sd_ms=statistics.stdev(split.values()) if len(split) >= 2 else None,
                    relative_median_pct=_median(relative),
                    paired_median_ms=_median(improvements),
                    paired_sd_ms=statistics.stdev(improvements) if len(improvements) >= 2 else None,
                    cell_id=coordinates.get(coord, ""),
                )
    return cells


def _run_rows(root, plans, attempts, completed_build_ids, mixed):
    rows = []
    for plan in plans:
        key = (plan["cell_id"], plan["repetition"], plan["mode"])
        records = sorted(attempts[key], key=lambda row: row["attempt"])
        complete = next((record for record in records if record["status"] == "complete"), None)
        statuses = [record["status"] for record in records]
        if complete:
            status = "complete"
        elif not statuses:
            status = "missing"
        else:
            status = statuses[0] if len(set(statuses)) == 1 else "incomplete"
        summary = complete["summary"] if complete else None
        coverage = summary["coverage"] if summary else {}
        build_id = complete["build_id"] if complete else ""
        rows.append(dict(
            **plan,
            status=status,
            attempt_count=len(records),
            attempt_statuses_json=json.dumps(statuses),
            attempt_ids_json=json.dumps([record["attempt"] for record in records]),
            failed_attempts=sum(value == "failed" for value in statuses),
            interrupted_attempts=sum(value == "interrupted" for value in statuses),
            running_attempts=sum(value == "running" for value in statuses),
            build_id=build_id,
            attempt_build_ids_json=json.dumps([record["build_id"] for record in records]),
            completed_build_ids_json=json.dumps(completed_build_ids),
            build_mismatch=mixed,
            comparison_label=(
                "mixed builds; cross-build comparisons" if mixed else
                "single build" if completed_build_ids else "no completed build"),
            metric_available=bool(summary and summary["p99_us"] is not None),
            latency_p99_us=summary["p99_us"] if summary else None,
            latency_p99_ms=summary["p99_us"] / 1000 if summary and summary["p99_us"] is not None else None,
            summary_count=summary["count"] if summary else None,
            join_coverage_json=json.dumps(coverage, sort_keys=True) if summary else "",
            joined_playout=coverage.get("joined_playout", ""),
            player_playout=coverage.get("player_playout", ""),
            source_fraction=coverage.get("source_fraction", ""),
            player_fraction=coverage.get("player_fraction", ""),
            jobs=complete["jobs"] if complete else "",
            started_at=complete["started_at"] if complete else "",
            finished_at=complete["finished_at"] if complete else "",
            trial_paths_json=json.dumps([str(record["path"].relative_to(root)) for record in records]),
            selected_attempt=complete["attempt"] if complete else "",
            summary_path=(str(complete["summary_path"].relative_to(root))
                          if complete and complete["summary"] else ""),
        ))
    return rows


RUN_COLUMNS = (
    "cell_id", "rtt_ms", "d1_pct", "p1_basis_points", "p2_basis_points",
    "repetition", "mode", "status", "attempt_count", "attempt_statuses_json",
    "attempt_ids_json", "failed_attempts", "interrupted_attempts", "running_attempts",
    "selected_attempt", "trial_paths_json", "summary_path", "metric_available",
    "latency_p99_us", "latency_p99_ms", "summary_count", "join_coverage_json",
    "joined_playout", "player_playout", "source_fraction", "player_fraction",
    "jobs", "started_at", "finished_at", "build_id", "attempt_build_ids_json",
    "completed_build_ids_json", "build_mismatch",
    "comparison_label",
)

CELL_COLUMNS = (
    "cell_id", "rtt_ms", "d1_pct", "p1_basis_points", "p2_basis_points",
    "direct_expected", "split_expected", "paired_expected", "direct_n", "split_n",
    "pair_n", "relative_n", "direct_median_ms", "split_median_ms", "direct_sd_ms",
    "split_sd_ms", "relative_median_pct", "paired_median_ms", "paired_sd_ms", "build_mismatch",
)


def _write_csv(path, columns, rows):
    with path.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def _color_scale(values, improvement):
    if not values:
        return Normalize(0, 1)
    if improvement:
        limit = max(abs(value) for value in values) or 1
        return Normalize(-limit, limit)
    low, high = min(values), max(values)
    if low == high:
        padding = max(abs(low) * 0.05, 0.5)
        low, high = low - padding, high + padding
    return Normalize(low, high)


def _format(value):
    return f"{value:.3g}" if value is not None else "—"


def make_page(pdf, sweep, axes, cells, view, completed_build_ids):
    field, title, unit, improvement, count_field, expected_field, cmap = view
    grid_x, grid_y = axes["d1_pct"], axes["rtt_ms"]
    visible = [cells[(rtt, d1, p1, 0)][field]
               for p1 in P1_PANELS for rtt in grid_y for d1 in grid_x
               if cells[(rtt, d1, p1, 0)][field] is not None]
    norm = _color_scale(visible, improvement)
    fig, panels = plt.subplots(1, 3, figsize=(18, 7), sharex=True, sharey=True,
                               layout="constrained")
    label = (
        "mixed builds — cross-build comparisons" if len(completed_build_ids) > 1 else
        "single build" if completed_build_ids else "no completed build")
    fig.suptitle(
        f"{sweep.get('workload', 'workload')} · {sweep.get('backend', 'backend')} · "
        f"{sweep.get('profile', 'profile')} — {title} ({label})",
        fontsize=15)
    for ax, p1 in zip(panels, P1_PANELS):
        for rtt in grid_y:
            for d1 in grid_x:
                coord = (rtt, d1, p1, 0)
                cell = cells[coord]
                value = cell[field]
                color = matplotlib.colormaps[cmap](norm(value)) if value is not None else (0.85,) * 3
                ax.add_patch(Rectangle((d1 - 5, rtt - 12.5), 10, 25,
                                        facecolor=color, edgecolor="white", linewidth=1.5))
                n, expected = cell[count_field], cell[expected_field]
                text = f"n={n}/{expected}\n{_format(value)}" if expected else "—"
                red, green, blue = color[:3]
                brightness = 0.21 * red + 0.72 * green + 0.07 * blue
                ax.text(d1, rtt, text, ha="center", va="center",
                        fontsize=9, color="white" if brightness < 0.55 else "black")
        ax.set_title(f"p1 = {p1 / 100:g}%")
        ax.set_xticks(sorted(grid_x))
        ax.set_yticks(sorted(grid_y))
        ax.set_xlim(min(grid_x) - 5, max(grid_x) + 5)
        ax.set_ylim(min(grid_y) - 12.5, max(grid_y) + 12.5)
        ax.set_xlabel("Segment 1 RTT share (%)")
        ax.grid(False)
    panels[0].set_ylabel("Total RTT (ms)")
    scalar = ScalarMappable(norm=norm, cmap=cmap)
    fig.colorbar(scalar, ax=list(panels), label=unit, shrink=0.82)
    pdf.savefig(fig)
    plt.close(fig)


def generate(root, allow_version_mismatch=False):
    root = Path(root)
    sweep, axes, plans, by_key, coordinates, builds = load_plan(root)
    attempts = load_trials(root, by_key, builds)
    completed_build_ids = sorted({
        record["build_id"]
        for records in attempts.values()
        for record in records if record["status"] == "complete"
    })
    mixed = len(completed_build_ids) > 1
    if mixed and not allow_version_mismatch:
        raise ValueError(
            "completed trials use multiple build IDs: " + ", ".join(completed_build_ids) +
            "; pass --allow-version-mismatch to permit cross-build comparisons")
    cells = aggregate(axes, plans, attempts, coordinates)
    run_rows = _run_rows(root, plans, attempts, completed_build_ids, mixed)
    cell_rows = []
    for rtt in axes["rtt_ms"]:
        for d1 in axes["d1_pct"]:
            for p1 in axes["p1_basis_points"]:
                coord = (rtt, d1, p1, 0)
                cell_rows.append(dict(rtt_ms=rtt, d1_pct=d1, p1_basis_points=p1,
                                      p2_basis_points=0, build_mismatch=mixed, **cells[coord]))
    with PdfPages(root / "heatmaps.pdf") as pdf:
        for view in VIEWS:
            make_page(pdf, sweep, axes, cells, view, completed_build_ids)
    _write_csv(root / "runs.csv", RUN_COLUMNS, run_rows)
    _write_csv(root / "cells.csv", CELL_COLUMNS, cell_rows)
    return len(run_rows), len(cell_rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-version-mismatch", action="store_true")
    parser.add_argument("sweep_dir", type=Path)
    args = parser.parse_args(argv)
    try:
        runs, cells = generate(args.sweep_dir, args.allow_version_mismatch)
    except (OSError, ValueError) as error:
        parser.exit(1, f"error: {error}\n")
    print(f"Wrote {args.sweep_dir / 'heatmaps.pdf'}, runs.csv ({runs} runs), cells.csv ({cells} cells)")


if __name__ == "__main__":
    main()
