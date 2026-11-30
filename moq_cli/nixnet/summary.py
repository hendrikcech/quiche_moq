#!/usr/bin/env python3
"""Summarize export.py's frames.csv and client/player.jsonl, separately by track.

All times are microseconds. Percentiles use linear interpolation at (n - 1) * p.
Playback counts come from player events, never from absent source/export joins.
Readiness includes uniquely joined played/late_drop events; play latency and
exported jitter include only played events. Jitter is signed interval error
relative to deadlines; absolute jitter percentiles describe its magnitude.
Outliers strictly exceed the track's own play-latency median plus the median
positive duration_us of joined rows. Missing joins are not network losses.
"""
import argparse
import csv
import json
import math
from collections import Counter
from pathlib import Path


# Legacy player logs have no measurement event and used a fixed two-second run.
RUN_US = 2_000_000


def percentile(values, fraction):
    values = sorted(values)
    if not values:
        return None
    position = (len(values) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


def distribution(values):
    return dict(count=len(values), median=percentile(values, .5),
                p95=percentile(values, .95), p99=percentile(values, .99))


def number(row, key):
    value = row.get(key)
    return int(value) if value is not None and value != "" else None


def underruns(buffers, horizon=None):
    buffers = sorted(buffers, key=lambda event: event["observed_us"])
    starts = [event["observed_us"] for event in buffers
              if event.get("reason") == "startup"]
    if horizon is None and not starts:
        return dict(count=None, duration_us=None, start_us=None, end_us=None)
    start, end = horizon if horizon is not None else (starts[0], starts[0] + RUN_US)
    since = None
    count = duration = 0
    for event in buffers:
        timestamp = event["observed_us"]
        if timestamp >= end:
            break
        state = event.get("underrun", False)
        if state and since is None:
            since = timestamp
        elif since is not None and not state:
            clipped = timestamp - max(start, since)
            if clipped > 0:
                count += 1
                duration += clipped
            since = None
    if since is not None and end > max(start, since):
        count += 1
        duration += end - max(start, since)
    return dict(count=count, duration_us=duration, start_us=start, end_us=end)


def summarize(root):
    with (root / "frames.csv").open(newline="") as source:
        rows = list(csv.DictReader(source))
    with (root / "client/player.jsonl").open() as source:
        events = [json.loads(line) for line in source if line.strip()]
    measurements = [event for event in events if event.get("event") == "measurement"]
    horizon = None
    if measurements:
        if len(measurements) != 1:
            raise ValueError("expected one player measurement event")
        horizon = (number(measurements[0], "start_us"), number(measurements[0], "end_us"))
        if None in horizon or horizon[1] <= horizon[0]:
            raise ValueError("invalid player measurement horizon")
    tracks = {}
    for track in sorted({row["track"] for row in rows} |
                        {event["track"] for event in events if "track" in event}):
        frames = [row for row in rows if row["track"] == track]
        playout = [event for event in events
                   if event.get("track") == track and event.get("event") == "playout"]
        buffers = [event for event in events
                   if event.get("track") == track and event.get("event") == "buffer"]
        raw_offsets = Counter(event.get("payload_byte_offset") for event in playout)
        frame_offsets = Counter(number(row, "payload_byte_offset") for row in frames)
        by_offset = {event.get("payload_byte_offset"): event for event in playout}
        played = [event for event in playout
                  if event.get("outcome") == "played" and event.get("played_us") is not None]
        play_latency, ready_latency, jitter, durations = [], [], [], []
        joined = 0
        for row in frames:
            offset = number(row, "payload_byte_offset")
            if (offset is None or raw_offsets[offset] != 1 or frame_offsets[offset] != 1
                    or row["status"] not in ("played", "late_drop")):
                continue
            event = by_offset[offset]
            if event.get("outcome") != row["status"]:
                continue
            joined += 1
            duration = number(row, "duration_us")
            if duration is not None and duration > 0:
                durations.append(duration)
            encoded = number(row, "encoded_us")
            ready = number(event, "decoded_ready_us")
            if encoded is not None and ready is not None and ready >= encoded:
                ready_latency.append(ready - encoded)
            if event.get("outcome") != "played" or event.get("played_us") is None:
                continue
            if encoded is not None and event["played_us"] >= encoded:
                play_latency.append(event["played_us"] - encoded)
            value = number(row, "jitter_us")
            if value is not None:
                jitter.append(value)
        nominal = percentile(durations, .5)
        median = percentile(play_latency, .5)
        threshold = median + nominal if median is not None and nominal is not None else None
        outliers = sum(value > threshold for value in play_latency) if threshold is not None else None
        tracks[track] = dict(
            played_frames=len(played),
            late_drop=sum(event.get("outcome") == "late_drop" for event in playout),
            source_rows=len(frames),
            export_status_counts=dict(sorted(Counter(row["status"] for row in frames).items())),
            join_coverage=dict(
                joined_playout=joined, player_playout=len(playout),
                source_fraction=joined / len(frames) if frames else None,
                player_fraction=joined / len(playout) if playout else None),
            encoder_to_play_us=distribution(play_latency),
            encoder_to_decoded_ready_us=distribution(ready_latency),
            nominal_frame_duration_us=nominal,
            latency_outliers=dict(
                threshold_us=threshold,
                count=outliers, sample_count=len(play_latency),
                fraction=outliers / len(play_latency) if outliers is not None and play_latency else None),
            playout_jitter_us=distribution(jitter),
            absolute_playout_jitter_us=distribution([abs(value) for value in jitter]),
            underrun=underruns(buffers, horizon))
    return dict(run=str(root), percentile_method="linear (n-1)*p",
                horizon_source="measurement" if horizon else "legacy_startup_plus_2s",
                tracks=tracks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dirs", nargs="+", type=Path)
    args = parser.parse_args()
    summaries = []
    for root in args.run_dirs:
        result = summarize(root)
        (root / "summary.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
        summaries.append(result)
    print(json.dumps(summaries, separators=(",", ":"), allow_nan=False))


if __name__ == "__main__":
    main()
