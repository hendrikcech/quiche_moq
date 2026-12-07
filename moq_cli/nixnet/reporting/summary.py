#!/usr/bin/env python3
"""Summarize playback, duplex probes and the raw per-connection logs.

Times are microseconds unless named otherwise. Percentiles use linear
interpolation at (n - 1) * p.
Playback counts come from player events, never from absent source/export joins.
Readiness includes uniquely joined played and dropped events; play latency and
exported jitter include only played events. Jitter is signed interval error
relative to deadlines; absolute jitter percentiles describe its magnitude.
Outliers strictly exceed the track's own play-latency median plus the median
positive duration_us of joined rows. Missing joins are not network losses.
Encoder bitrate uses source DTS, not joined player timings. Duplex probes are
on time if first received within 50 ms of successful submission on the shared
monotonic clock. Reactions use only played markers that match a render record.
"""
import argparse
import csv
import json
import math
from collections import Counter
from fractions import Fraction
from pathlib import Path
from statistics import median

from connections import distribution, percentile, report
from export import video_paths


PROBE_DEADLINE_US = 50_000


def number(row, key):
    value = row.get(key)
    return int(value) if value is not None and value != "" else None


def source_stats(frames):
    sizes, keyframes, samples = [], [], []
    for row in frames:
        size = number(row, "payload_bytes")
        if size is None or size < 0:
            continue
        sizes.append(size)
        if str(row.get("source_keyframe")).lower() in ("true", "1"):
            keyframes.append(size)
        dts, num, den = (number(row, key) for key in ("dts", "timebase_num", "timebase_den"))
        if dts is not None and (num or 0) > 0 and (den or 0) > 0:
            samples.append((Fraction(dts * num, den), size * 8))
    if not sizes:
        return {}
    timestamps = sorted({t for t, _ in samples})
    duration = mean = None
    buckets = []
    if len(samples) == len(frames) and len(timestamps) > 1:
        start = timestamps[0]
        # shortcut: estimate the last frame duration from DTS spacing until encoder durations are available.
        duration = timestamps[-1] - start + median(b - a for a, b in zip(timestamps, timestamps[1:]))
        mean = float(sum(bits for _, bits in samples) / duration)
        buckets = [0] * math.floor(duration)
        for timestamp, bits in samples:
            index = math.floor(timestamp - start)
            if index < len(buckets):
                buckets[index] += bits
    return dict(source_frame_size_bytes=distribution(sizes),
                source_keyframe_size_bytes=distribution(keyframes),
                source_bitrate=dict(media_duration_seconds=float(duration) if duration else None,
                                    mean_bits_per_second=mean,
                                    full_second_buckets_bits_per_second=buckets))


def jsonl(path):
    with path.open() as source:
        return [json.loads(line) for line in source if line.strip()]


def first_events(events, id_key, time_key):
    first = {}
    for event in events:
        identifier, timestamp = event.get(id_key), event.get(time_key)
        previous = first.get(identifier, {}).get(time_key)
        if identifier is not None and (identifier not in first or (
                timestamp is not None and (previous is None or timestamp < previous))):
            first[identifier] = event
    return first


def summarize_probes(root, player, topology=None):
    topology = topology or {}
    cloud_clock = topology.get("shared_clock") is False
    receive_time_key = "observed_us" if cloud_clock else "monotonic_us"

    def app(node):
        return [event for event in jsonl(root / node / "app.jsonl")
                if event.get("track") == "game--input" and event.get("object_id") == 0]

    def first_app(events, kind, outcome=None):
        return first_events(
            (e for e in events if e.get("event") == kind
             and (outcome is None or e.get("outcome") == outcome)),
            "group_id", "monotonic_us")

    def elapsed(timestamp, start):
        return timestamp - start if timestamp is not None and start is not None and timestamp >= start else None

    client = app("client")
    ingested = first_app(client, "line_ingested")
    submitted = first_app(client, "datagram_send", "submitted")
    dropped = first_app(client, "datagram_send", "dropped")
    received = first_app(app("server"), "datagram_received")
    renders = jsonl(root / "server/render.jsonl")
    rendered = first_events(renders, "probe_id", "rendered_mono_us")
    render_pairs = {(r["frame_id"], r["probe_id"]) for r in renders}
    markers = dict(matched=0, invalid=0, unmatched=0)
    matched = []
    for event in player:
        if event.get("event") != "playout" or event.get("outcome") != "played":
            continue
        pair = (event.get("frame_id"), event.get("probe_id"))
        if not all(type(value) is int for value in pair):
            markers["invalid"] += 1
        elif pair not in render_pairs:
            markers["unmatched"] += 1
        else:
            markers["matched"] += 1
            matched.append(event)
    played = first_events(matched, "probe_id", "played_mono_us")
    rows = []
    for probe in jsonl(root / "client/probes.jsonl"):
        probe_id, group = probe["probe_id"], probe["group_id"]
        start = probe["generated_mono_us"]
        ingest = ingested.get(group, {})
        submission = submitted.get(group, {})
        send = submission or dropped.get(group, {})
        received_event = received.get(group, {})
        arrival = received_event.get(receive_time_key)
        render = rendered.get(probe_id, {})
        play = played.get(probe_id, {})
        send_time = submission.get("observed_us" if cloud_clock else "monotonic_us")
        submit_latency = elapsed(arrival, send_time)
        generation_latency = None if cloud_clock else elapsed(arrival, start)
        row = dict(probe_id=probe_id, group_id=group, object_id=0, generated_mono_us=start,
                   ingested_mono_us=ingest.get("monotonic_us"), admitted=ingest.get("accepted"),
                   send_outcome=send.get("outcome"), send_mono_us=send.get("monotonic_us"),
                   received=group in received,
                   first_received_mono_us=received_event.get("monotonic_us"),
                   generation_to_first_receive_us=generation_latency,
                   submission_to_first_receive_us=submit_latency,
                   received_on_time=submit_latency <= PROBE_DEADLINE_US if submit_latency is not None else None,
                   first_rendered_frame_id=render.get("frame_id"),
                   first_rendered_mono_us=render.get("rendered_mono_us"),
                   first_played_frame_id=play.get("frame_id"), first_played_mono_us=play.get("played_mono_us"),
                   play_latency_us=elapsed(play.get("played_mono_us"), start))
        if cloud_clock:
            row.update(send_observed_us=send.get("observed_us"),
                       first_received_observed_us=received_event.get("observed_us"))
        rows.append(row)
    with (root / "probes.csv").open("w", newline="") as output:
        fields = [
            "probe_id", "group_id", "object_id", "generated_mono_us", "ingested_mono_us",
            "admitted", "send_outcome", "send_mono_us", "received", "first_received_mono_us",
            "generation_to_first_receive_us", "submission_to_first_receive_us", "received_on_time",
            "first_rendered_frame_id", "first_rendered_mono_us",
            "first_played_frame_id", "first_played_mono_us", "play_latency_us"]
        if cloud_clock:
            fields.extend(("send_observed_us", "first_received_observed_us"))
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    counts = dict.fromkeys(("admitted", "submitted", "received", "received_on_time", "received_late",
                            "received_timing_unknown", "local_unsent", "submitted_not_received_by_run_end",
                            "rendered", "received_not_rendered", "played", "rendered_not_played"), 0)
    for row in rows:
        sent = row["send_outcome"] == "submitted"
        arrived = row["received"]
        was_rendered = row["first_rendered_mono_us"] is not None
        was_played = row["first_played_frame_id"] is not None
        on_time = row["received_on_time"]
        counts["admitted"] += row["admitted"] is True
        counts["submitted"] += sent
        counts["received"] += arrived
        counts["received_on_time"] += on_time is True
        counts["received_late"] += on_time is False
        counts["received_timing_unknown"] += arrived and on_time is None
        counts["local_unsent"] += not sent and not arrived
        counts["submitted_not_received_by_run_end"] += sent and not arrived
        counts["rendered"] += was_rendered
        counts["received_not_rendered"] += arrived and not was_rendered
        counts["played"] += was_played
        counts["rendered_not_played"] += was_rendered and not was_played

    def latencies(key):
        return distribution([row[key] for row in rows if row[key] is not None])

    result = dict(generated=len(rows), on_time_deadline_us=PROBE_DEADLINE_US, **counts,
                  submitted_on_time_fraction=counts["received_on_time"] / counts["submitted"]
                  if counts["submitted"] else None,
                  renderer_missed_ticks=sum(r.get("missed_ticks") or 0 for r in renders),
                  played_markers=markers,
                  submission_to_first_receive_us=latencies("submission_to_first_receive_us"),
                  generation_to_first_play_us=latencies("play_latency_us"))
    if not cloud_clock:
        result["generation_to_first_receive_us"] = latencies("generation_to_first_receive_us")
    return result


def underruns(buffers, horizon):
    buffers = sorted(buffers, key=lambda event: event["observed_us"])
    start, end = horizon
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


def player_window(events):
    measurements = [event for event in events if event.get("event") == "measurement"]
    if len(measurements) != 1:
        raise ValueError("expected one player measurement event")
    horizon = (number(measurements[0], "start_us"), number(measurements[0], "end_us"))
    if None in horizon or horizon[1] <= horizon[0]:
        raise ValueError("invalid player measurement horizon")
    return measurements[0], horizon


def summarize(root):
    manifest = root / "topology.json"
    topology = json.loads(manifest.read_text()) if manifest.exists() else {}
    with (root / "frames.csv").open(newline="") as source:
        rows = list(csv.DictReader(source))
    call = topology.get("workload") == "call"
    paths = video_paths(topology)
    events = []
    windows = {}
    for _, receiver, track in paths:
        playback = jsonl(root / receiver / "player.jsonl")
        measurement, windows[receiver] = player_window(playback)
        if call and (measurement.get("profile"), measurement.get("target_us")) != ("live", 0):
            raise ValueError(f"{receiver}: expected call playback with the live profile")
        events.extend(event for event in playback if not call or event.get("track") == track)
    horizon = (max(window[0] for window in windows.values()),
               min(window[1] for window in windows.values()))
    if horizon[0] >= horizon[1]:
        raise ValueError("call player measurement windows do not overlap")

    def in_window(timestamp):
        return timestamp is not None and horizon[0] <= timestamp < horizon[1]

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
        measured = [event for event in playout if not call or
                    in_window(event.get("played_us", event.get("observed_us")))]
        played = [event for event in measured
                   if event.get("outcome") == "played" and event.get("played_us") is not None]
        play_latency, ready_latency, jitter, durations = [], [], [], []
        joined = 0
        joined_played = 0
        for row in frames:
            offset = number(row, "payload_byte_offset")
            if (offset is None or raw_offsets[offset] != 1 or frame_offsets[offset] != 1
                    or row["status"] not in ("played", "late_drop", "catchup_drop")):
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
            if (encoded is not None and ready is not None and ready >= encoded
                    and (not call or in_window(ready))):
                ready_latency.append(ready - encoded)
            if event.get("outcome") != "played" or event.get("played_us") is None:
                continue
            if call and not in_window(event["played_us"]):
                continue
            joined_played += 1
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
            late_drop=sum(event.get("outcome") == "late_drop" for event in measured),
            catchup_drop=sum(event.get("outcome") == "catchup_drop" for event in measured),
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
            underrun=underruns(buffers, horizon),
            **source_stats(frames))
        if call:
            tracks[track]["matched_played_frames"] = joined_played
    result = dict(run=str(root), percentile_method="linear (n-1)*p",
                  horizon_source="measurement", profile=measurement.get("profile"),
                  target_us=measurement.get("target_us"), tracks=tracks,
                  moq_connections=report(root, horizon))
    if call:
        for _, _, track in paths:
            if not tracks.get(track, {}).get("matched_played_frames"):
                raise ValueError(f"{track}: no matched played frame in the common call window")
        missing = result["moq_connections"]["missing_connections"]
        if missing:
            raise ValueError(f"call qlogs are missing connections: {missing}")
        result.update(workload="call", horizon_source="player_window_overlap",
                      player_windows={node: dict(start_us=start, end_us=end)
                                      for node, (start, end) in windows.items()},
                      common_window=dict(start_us=horizon[0], end_us=horizon[1]),
                      directions=dict(a_to_b=paths[0][2], b_to_a=paths[1][2]))
    if topology.get("shared_clock") is False and "clock_sync" in topology:
        result["clock_sync"] = topology["clock_sync"]
        if call:
            errors = topology["clock_sync"].get("node_error_us", {})
            bounds = [errors.get(node) for node in windows]
            result["endpoint_clock_error_bound_us"] = (
                sum(bounds) if all(type(bound) is int and bound >= 0 for bound in bounds) else None)
    if not call and (root / "client/probes.jsonl").exists():
        result["duplex"] = summarize_probes(root, events, topology)
    return result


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
