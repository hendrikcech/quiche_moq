#!/usr/bin/env python3
"""Export the raw measurement evidence; absent or ambiguous joins stay blank."""
import csv
import datetime
import json
import re
import subprocess
import sys
from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal
from fractions import Fraction
from pathlib import Path


def jsonl(path):
    with path.open() as source:
        for line in source:
            if line.strip():
                yield json.loads(line)


def write(path, fields, rows):
    with path.open("w", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def unique(items):
    return items[0] if len(items) == 1 else None


def observed_time(row):
    timestamp = row.get("observed_us")
    return float("inf") if timestamp in (None, "") else timestamp


def read_qlog(path):
    def parse(lines):
        return [json.loads(line, parse_float=Decimal)
                for record in lines if (line := record.lstrip("\x1e").strip())]

    if path.suffix == ".zst":
        command = ["zstd", "-dc", "--", str(path)]
        with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
            records = parse(process.stdout)
            if process.wait() != 0:
                raise subprocess.CalledProcessError(process.returncode, command)
            return records
    with path.open() as source:
        return parse(source)


def qlog_reference(records):
    for record in records:
        reference = record.get("trace", {}).get("common_fields", {}).get("reference_time", {})
        wall = reference.get("wall_clock_time") if isinstance(reference, dict) else None
        if wall:
            match = re.fullmatch(r"(.+?)(?:\.(\d+))?(?:Z|\+00:00)", wall)
            if not match:
                raise ValueError(f"invalid UTC qlog reference time: {wall}")
            date, fraction = match.groups()
            base = datetime.datetime.fromisoformat(date).replace(tzinfo=datetime.timezone.utc)
            delta = base - datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
            return Decimal(delta.days * 86400 + delta.seconds) * 1_000_000 + Decimal("0." + (fraction or "0")) * 1_000_000
    return None


def export(root):
    source = list(jsonl(root / "server/source.jsonl"))
    player = list(jsonl(root / "client/player.jsonl"))
    nodes = sorted(p.parent for p in root.glob("*/app.jsonl"))
    if not source or not player or not nodes:
        raise ValueError("missing source, player, or application records")
    if not {"enc_post", "mux_pre"} <= {
        e.get("stage") for e in source if e.get("track") == "tos--video"
    }:
        raise ValueError("missing video encoder or mux packet statistics")
    if not any(e.get("event") == "playout" and e.get("track") == "tos--video"
               and e.get("played_us") is not None for e in player):
        raise ValueError("player did not play video")
    apps = {node.name: list(jsonl(node / "app.jsonl")) for node in nodes}
    if not {"server", "client"} <= apps.keys() or not all(apps.values()):
        raise ValueError("missing or empty application trace")

    staged = defaultdict(list)
    cache = defaultdict(list)
    subscriptions = defaultdict(list)
    for event in apps.get("client", []):
        if event.get("event") in ("output_staged", "fifo_written"):
            staged[(event.get("track"), event.get("group_id"), event.get("object_id"))].append(event)
        elif event.get("event") == "cache_ready":
            cache[(event.get("track"), event.get("group_id"), event.get("object_id"))].append(event)
        elif (event.get("event") == "subscription" and event.get("state") == "accepted"
              and event.get("start_group_id") is not None and event.get("start_object_id") is not None):
            subscriptions[event.get("track")].append((event["start_group_id"], event["start_object_id"]))
    played = defaultdict(list)
    for event in player:
        if event.get("event") == "playout":
            played[(event.get("track"), event.get("payload_byte_offset"))].append(event)
    ingest = defaultdict(list)
    for event in apps.get("server", []):
        if event.get("event") == "ingest" and event.get("source_timescale"):
            key = (event.get("track"), Fraction(event["source_dts_ticks"], event["source_timescale"]),
                   event.get("payload_bytes"))
            ingest[key].append(event)
    mux = defaultdict(list)
    for event in source:
        if event["stage"] == "mux_pre":
            mux[(event["track"], event["seq"])].append(event)
    # MP4 can shift the DTS origin. Accept a shift only when a unique
    # majority of size-matched packets supports it; individual joins stay unique.
    shifts = {}
    for track in {e["track"] for e in source}:
        counts = defaultdict(set)
        for packet in (e for e in source if e["stage"] == "mux_pre" and e["track"] == track):
            timestamp = Fraction(packet["dts"] * packet["timebase_num"], packet["timebase_den"])
            for (t, dts, size), objects in ingest.items():
                if t == track and size == packet["payload_bytes"] and len(objects) == 1:
                    counts[dts - timestamp].add(packet["seq"])
        ranked = sorted(((len(seqs), shift) for shift, seqs in counts.items()), reverse=True)
        if ranked and ranked[0][0] >= 2 and (len(ranked) == 1 or ranked[0][0] > ranked[1][0]):
            shifts[track] = ranked[0][1]
    frames = []
    for event in source:
        if event["stage"] != "enc_post":
            continue
        row = {**event, "source_seq": event["seq"], "encoded_us": event["observed_us"],
               "source_keyframe": event.get("keyframe"), "status": "mux_missing"}
        packets = mux[(event["track"], event["seq"])]
        packet = unique(packets)
        if len(packets) > 1:
            row["status"] = "mux_ambiguous"
        elif packet:
            row["status"] = "mux_payload_mismatch"
        if packet and packet["payload_bytes"] == event["payload_bytes"]:
            row["mux_us"] = packet["observed_us"]
            timestamp = Fraction(packet["dts"] * packet["timebase_num"], packet["timebase_den"])
            shift = shifts.get(event["track"])
            objects = ingest[(event["track"], timestamp + shift, packet["payload_bytes"])] if shift is not None else []
            row["status"] = "shift_unresolved" if shift is None else "ingest_ambiguous" if len(objects) > 1 else "ingest_missing"
            obj = unique(objects)
            if obj:
                row.update(group_id=obj.get("group_id"), object_id=obj.get("object_id"),
                           ingest_us=obj.get("observed_us"), keyframe=obj.get("keyframe"),
                           status="ingest_rejected" if obj.get("accepted") is False else "output_missing",
                           source_dts_ticks=obj.get("source_dts_ticks"),
                           source_duration_ticks=obj.get("source_duration_ticks"),
                           source_timescale=obj.get("source_timescale"), accepted=obj.get("accepted"),
                           dts_shift_num=shift.numerator, dts_shift_den=shift.denominator)
                if obj.get("accepted") is False:
                    frames.append(row)
                    continue
                outputs = staged[(event["track"], obj.get("group_id"), obj.get("object_id"))]
                ready = cache[(event["track"], obj.get("group_id"), obj.get("object_id"))]
                row["cache_status"] = "ready" if len(ready) == 1 else "missing" if not ready else "ambiguous"
                if len(ready) == 1:
                    row["cache_ready_us"] = ready[0].get("observed_us")
                boundary = unique(subscriptions[event["track"]])
                if not ready and not outputs and boundary is not None and (obj["group_id"], obj["object_id"]) < boundary:
                    row["status"] = "before_subscription"
                for kind in ("output_staged", "fifo_written"):
                    output = unique([e for e in outputs if e["event"] == kind])
                    if output:
                        row[kind + "_us"] = output.get("observed_us")
                        if kind == "output_staged":
                            row.update({k: output.get(k) for k in ("fragment_seq", "output_dts",
                                       "output_timescale", "declared_duration_ticks")})
                offsets = {x.get("payload_byte_offset") for x in outputs if x.get("payload_byte_offset") is not None}
                if len(offsets) > 1 or any(sum(e["event"] == kind for e in outputs) > 1 for kind in ("output_staged", "fifo_written")):
                    row["status"] = "output_ambiguous"
                    offsets = set()
                if len(offsets) == 1:
                    offset = next(iter(offsets))
                    results = played[(event["track"], offset)]
                    result = unique(results)
                    row["payload_byte_offset"] = offset
                    row["status"] = "playout_ambiguous" if len(results) > 1 else "playout_missing"
                    if result:
                        row.update({k: result.get(k) for k in ("decoded_ready_us", "playout_due_us", "played_us",
                                                              "media_pts_us", "duration_us")})
                        row["status"] = result.get("outcome", "playout_unknown")
                        if result.get("played_us") is not None and result.get("playout_due_us") is not None:
                            row["latency_us"] = result["played_us"] - event["observed_us"]
                            row["playout_lateness_us"] = result["played_us"] - result["playout_due_us"]
        frames.append(row)
    if not frames:
        raise ValueError("no encoder packet stats")
    underruns = defaultdict(list)
    for event in player:
        if event.get("event") == "buffer" and event.get("underrun") and event.get("observed_us") is not None:
            underruns[event.get("track")].append(event["observed_us"])
    for times in underruns.values():
        times.sort()
    previous = {}
    for row in frames:
        track = row["track"]
        prior = previous.get(track)
        if (prior and row["source_seq"] == prior["source_seq"] + 1
                and row["status"] == prior["status"] == "played"
                and all(x.get(k) is not None for x in (row, prior) for k in ("played_us", "playout_due_us", "media_pts_us"))
                and row["media_pts_us"] > prior["media_pts_us"]
                and bisect_right(underruns[track], prior["played_us"]) == bisect_right(underruns[track], row["played_us"])
                and row["playout_due_us"] > prior["playout_due_us"]):
            row["played_interval_us"] = row["played_us"] - prior["played_us"]
            row["jitter_us"] = row["played_interval_us"] - (row["playout_due_us"] - prior["playout_due_us"])
        previous[track] = row

    transport = []
    buffers = []
    for node, events in apps.items():
        for event in events:
            if event.get("event") == "buffer":
                buffers.append(dict(event, node=node, source="app"))
            elif event.get("event") in ("cache_ready", "cache_rejected", "subscription",
                                        "line_ingested", "datagram_send", "datagram_received"):
                transport.append(dict(event, node=node, source="app"))
    for event in player:
        if event.get("event") == "buffer":
            buffers.append(dict(event, node="client", source="player"))

    logs = []
    for node in nodes:
        for path in sorted((node / "qlog").glob("*")):
            records = read_qlog(path)
            ids = [r["data"] for r in records if r.get("name") == "moq_cli:connection_ids"]
            logs.append((node.name, path.name, records, unique(ids)))
    if not logs:
        raise ValueError("no qlogs")
    if {node.name for node in nodes} - {node for node, _, _, _ in logs}:
        raise ValueError("missing node qlog")
    if not any(r.get("name", "").startswith("moqt:subgroup_")
               for _, _, records, _ in logs for r in records):
        raise ValueError("no MoQT subgroup events in qlogs")
    paired = {"tx": set(), "rx": set()}
    for node, filename, records, ids in logs:
        peers = [(n, ident) for n, _, _, ident in logs if ids and ident
                 and ids.get("scid") == ident.get("peer_scid")
                 and ids.get("peer_scid") == ident.get("scid") and n != node]
        peer = unique(peers)
        headers = {}
        header_rows = {}
        anchor = qlog_reference(records)
        aliases = defaultdict(set)
        for event in apps[node]:
            if event.get("event") == "track_alias" and ids and event.get("local_cid") == ids.get("scid"):
                aliases[(event.get("direction"), event.get("track_alias"))].add(event.get("track"))
        for record in records:
            name, data = record.get("name", ""), record.get("data", {})
            if name in ("moqt:subgroup_header_created", "moqt:subgroup_header_parsed"):
                headers[data.get("stream_id")] = dict(data)
            if name in ("moqt:subgroup_header_created", "moqt:subgroup_header_parsed",
                        "moqt:subgroup_object_created", "moqt:subgroup_object_parsed",
                        "moqt:subgroup_object_received"):
                stream_id = data.get("stream_id")
                header = headers.get(stream_id, {})
                if (header and header.get("subgroup_id") is None
                        and name in ("moqt:subgroup_object_created", "moqt:subgroup_object_parsed")
                        and data.get("object_id") is not None):
                    header["subgroup_id"] = data["object_id"]
                    if stream_id in header_rows:
                        header_rows[stream_id]["subgroup_id"] = data["object_id"]
                row = dict(header)
                row.update({k: v for k, v in data.items() if k != "subgroup_id" or v is not None})
                direction = "tx" if name.endswith("created") else "rx"
                tracks = aliases[(direction, row.get("track_alias"))]
                observed_us = int(anchor + Decimal(str(record["time"])) * 1000) if anchor is not None and record.get("time") is not None else ""
                row.update(node=node, peer=peer[0] if peer else "", source="qlog",
                           event=name, qlog_file=filename, qlog_time=record.get("time"),
                           observed_us=observed_us,
                           direction=direction, track=next(iter(tracks)) if len(tracks) == 1 else "",
                           hop_id="|".join(sorted((ids["scid"], ids["peer_scid"]))) if ids and peer else "",
                           local_cid=ids.get("scid") if ids else "",
                           peer_cid=ids.get("peer_scid") if ids else "")
                transport.append(row)
                if name in ("moqt:subgroup_header_created", "moqt:subgroup_header_parsed"):
                    header_rows[stream_id] = row
                if (peer and name in ("moqt:subgroup_object_created", "moqt:subgroup_object_parsed")
                        and all(row.get(k) is not None for k in ("track_alias", "stream_id", "group_id", "object_id"))):
                    paired[direction].add(tuple(row[k] for k in ("hop_id", "track_alias", "stream_id", "group_id", "object_id")))
    write(root / "frames.csv", ["track", "source_seq", "timebase_num", "timebase_den", "pts", "dts",
          "payload_bytes", "source_keyframe", "keyframe", "encoded_us", "mux_us", "group_id", "object_id", "ingest_us",
          "source_dts_ticks", "source_duration_ticks", "source_timescale", "accepted", "dts_shift_num",
          "dts_shift_den", "cache_ready_us", "cache_status", "output_staged_us", "fifo_written_us",
          "fragment_seq", "output_dts", "output_timescale", "declared_duration_ticks", "payload_byte_offset",
          "decoded_ready_us", "playout_due_us", "played_us", "media_pts_us", "duration_us",
          "latency_us", "playout_lateness_us", "played_interval_us", "jitter_us", "status"], frames)
    transport.sort(key=observed_time)
    buffers.sort(key=observed_time)
    write(root / "transport.csv", ["source", "node", "peer", "event", "observed_us", "monotonic_us", "qlog_time", "qlog_file",
          "local_cid", "peer_cid", "hop_id", "direction", "track", "track_alias", "stream_id", "group_id", "subgroup_id",
           "object_id", "object_payload_length", "object_status", "outcome", "accepted", "reason", "state",
          "request_id", "start_group_id", "start_object_id"], transport)
    write(root / "buffers.csv", ["source", "node", "event", "track", "observed_us", "stage", "reason",
          "ready_count", "pacing_backlog_objects", "pacing_factor", "playhead_us", "contiguous_ready_us",
          "startup_target_us", "playback_rate_pct", "estimated_live_lag_us", "underrun"], buffers)
    if not any(row["status"] == "played" and row.get("played_us") is not None for row in frames):
        raise ValueError("incomplete measurement: no source packet joined to a played unit; see frames.csv")
    if not paired["tx"] & paired["rx"]:
        raise ValueError("incomplete measurement: no reciprocal MoQT object events paired; see transport.csv")


if __name__ == "__main__":
    export(Path(sys.argv[1]))
