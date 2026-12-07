#!/usr/bin/env python3
"""Compare repeated NixNet runs as empirical cumulative distributions."""

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import json
import os
from pathlib import Path
import re
import sys

# Each run is parsed by a separate process; avoid multiplying Polars' thread pool.
os.environ.setdefault("POLARS_MAX_THREADS", "1")
os.environ.setdefault("MPLBACKEND", "Agg")

import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
import polars as pl


TRACK = "tos--video"
PANELS = [
    ("played_frames", "Played frames", "Frames"),
    ("catchup_drop", "Catch-up drops", "Frames"),
    ("late_drop", "Late drops", "Frames"),
    ("latency", "Encoder to play", "Latency (ms)"),
    ("underrun_count", "Underrun count", "Underruns"),
    ("underrun_duration", "Total underrun duration", "Duration (ms)"),
    ("repeated", "Repeated STREAM bytes, producer → subscriber", "Bytes"),
    ("probe", "Generation to first play", "Latency (ms)"),
    ("jitter", "Absolute playout jitter", "Jitter (ms)"),
]


def parse_run(root):
    root = Path(root)
    match = re.fullmatch(r"moq-remote-(.+)-(direct|e2e|split)-[^-]+", root.name)
    if not match:
        raise ValueError(f"{root}: cannot identify topology and mode from directory name")
    topology, mode = match.groups()
    summary = json.loads((root / "summary.json").read_text())
    if summary.get("workload") == "call":
        raise ValueError("use summary.py for the two call directions")
    track = summary["tracks"][TRACK]
    duplex = "duplex" in summary
    frames = pl.read_csv(root / "frames.csv", infer_schema_length=None)
    events = pl.read_ndjson(root / "client" / "player.jsonl", infer_schema_length=None)
    events = events.filter((pl.col("event") == "playout") & (pl.col("track") == TRACK))
    frames = frames.filter(pl.col("track") == TRACK)
    # Match the summary's unique frame/player offset and outcome checks.
    frames = frames.with_columns(pl.len().over("payload_byte_offset").alias("frame_count"))
    events = events.with_columns(pl.len().over("payload_byte_offset").alias("event_count"))
    joined = frames.filter(pl.col("payload_byte_offset").is_not_null() & (pl.col("frame_count") == 1)).join(
        events.filter(pl.col("payload_byte_offset").is_not_null() & (pl.col("event_count") == 1))
        .select("payload_byte_offset", "outcome", pl.col("played_us").alias("event_played_us")),
        on="payload_byte_offset",
    ).filter((pl.col("status") == "played") & (pl.col("outcome") == "played")
             & pl.col("event_played_us").is_not_null())
    latency = joined.select((pl.col("event_played_us") - pl.col("encoded_us")).alias("value"))
    latency = latency.filter(pl.col("value") >= 0)["value"].drop_nulls().to_list()
    jitter = joined["jitter_us"].drop_nulls().abs().to_list()
    values = {
        "played_frames": track["played_frames"],
        "catchup_drop": track["catchup_drop"],
        "late_drop": track["late_drop"],
        "underrun_count": track["underrun"]["count"],
        "underrun_duration": track["underrun"]["duration_us"] / 1000,
        "latency": [v / 1000 for v in latency],
        "jitter": [v / 1000 for v in jitter],
    }
    if duplex:
        probes = pl.read_csv(root / "probes.csv", infer_schema_length=None)
        values["probe"] = [v / 1000 for v in probes["play_latency_us"].drop_nulls().to_list() if v >= 0]
    repeated = {}
    connections = summary.get("moq_connections") or {}
    warnings = []
    for connection in connections.get("connections", []):
        endpoints = connection["endpoints"]
        # Connections are documented in producer-to-subscriber order.
        source, target = endpoints[0]["node"], endpoints[1]["node"]
        direction = next((d for d in connection["directions"]
                          if d["from"] == source and d["to"] == target), None)
        value = direction["quic"]["repeated_stream_bytes"] if direction else None
        if value is None:
            warnings.append(f"{root}: repeated bytes unavailable for {source} → {target}")
        else:
            repeated[f"{connection['id']} ({connection['role']})"] = value
    for nodes in connections.get("missing_connections", []):
        warnings.append(f"{root}: missing connection {' → '.join(nodes)}")
    if not connections.get("connections"):
        warnings.append(f"{root}: no paired connections")
    return topology, "duplex" if duplex else "simplex", mode, values, repeated, warnings


def plot_line(ax, samples, label, runs, color, linestyle="-"):
    series = pl.Series(samples).drop_nulls().sort()
    if series.is_empty():
        return
    quantiles = [series.quantile(p, interpolation="linear") for p in (0.5, 0.95, 0.99)]
    label += (f"  n={len(series)}, runs={runs}\n"
              f"p50={quantiles[0]:.3g}  p95={quantiles[1]:.3g}  p99={quantiles[2]:.3g}")
    points = series.to_list()
    ax.step([points[0], *points], [0, *[(i + 1) / len(series) for i in range(len(series))]],
            where="post", label=label, color=color, linestyle=linestyle)


def make_page(pdf, topology, workload, runs):
    fig, axes = plt.subplots(3, 3, figsize=(24, 19))
    fig.suptitle(f"{topology} — {workload}", fontsize=18)
    colors = {"direct": "tab:blue", "e2e": "tab:orange", "split": "tab:green"}
    for ax, (key, title, xlabel) in zip(axes.flat, PANELS):
        groups = defaultdict(list)
        contributors = defaultdict(int)
        for mode, values, repeated in runs:
            entries = repeated.items() if key == "repeated" else [(None, values.get(key))]
            for connection, value in entries:
                if value is None or value == []:
                    continue
                label = f"{mode}: {connection}" if connection else mode
                groups[label].extend(value if isinstance(value, list) else [value])
                contributors[label] += 1
        styles = defaultdict(int)
        for label, samples in sorted(groups.items()):
            mode = label.split(":")[0]
            style = ("-", "--", ":", "-.")[styles[mode] % 4]
            styles[mode] += 1
            plot_line(ax, samples, label, contributors[label], colors[mode], style)
        ax.set(title=title, xlabel=xlabel, ylabel="ECDF", ylim=(0, 1.02))
        ax.grid(True, alpha=0.3)
        if groups:
            ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.25), fontsize=7, ncol=1)
        else:
            ax.text(0.5, 0.5, "Not applicable" if key == "probe" and workload == "simplex"
                    else "No data", ha="center", va="center", transform=ax.transAxes)
    fig.subplots_adjust(left=0.06, right=0.98, top=0.94, bottom=0.12, hspace=1.15, wspace=0.3)
    pdf.savefig(fig)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-o", "--output", required=True, type=Path)
    parser.add_argument("run_dirs", nargs="+", type=Path)
    args = parser.parse_args()
    groups = defaultdict(list)
    with ProcessPoolExecutor(max_workers=os.cpu_count()) as executor:
        futures = [(root, executor.submit(parse_run, root)) for root in args.run_dirs]
        for root, future in futures:
            try:
                topology, workload, mode, values, repeated, warnings = future.result()
            except (OSError, ValueError, KeyError, pl.exceptions.PolarsError) as error:
                print(f"warning: skipping {root}: {error}", file=sys.stderr)
                continue
            for warning in warnings:
                print(f"warning: {warning}", file=sys.stderr)
            groups[topology, workload].append((mode, values, repeated))
    if not groups:
        parser.exit(1, "No usable runs; no report written.\n")
    with PdfPages(args.output) as pdf:
        for (topology, workload), runs in sorted(groups.items()):
            make_page(pdf, topology, workload, runs)
    print(f"Wrote {args.output} ({len(groups)} pages, {sum(map(len, groups.values()))} runs)")


if __name__ == "__main__":
    main()
