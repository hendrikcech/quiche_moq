"""Pair raw qlogs and summarize each direction of a measurement connection."""
import datetime
import json
import math
import re
import subprocess
from bisect import bisect_left
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal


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


def qlog_anchor(record):
    reference = record.get("trace", {}).get("common_fields", {}).get("reference_time", {})
    wall = reference.get("wall_clock_time") if isinstance(reference, dict) else None
    if not wall:
        return None
    match = re.fullmatch(r"(.+?)(?:\.(\d+))?(?:Z|\+00:00)", wall)
    if not match:
        raise ValueError(f"invalid UTC qlog reference time: {wall}")
    date, fraction = match.groups()
    base = datetime.datetime.fromisoformat(date)
    delta = base - datetime.datetime(1970, 1, 1)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + Decimal("0." + (fraction or "0")) * 1_000_000


@dataclass
class Trace:
    node: str
    file: str
    cid: str | None
    peer_cid: str | None
    anchor: Decimal | None
    last_ms: Decimal | int | None
    events: dict

    def unix_us(self, time_ms):
        return int(self.anchor + time_ms * 1000) if self.anchor is not None and time_ms is not None else None

    def endpoint(self):
        return dict(node=self.node, cid=self.cid, peer_cid=self.peer_cid, qlog=self.file,
                    reference_unix_us=self.unix_us(0), last_event_unix_us=self.unix_us(self.last_ms))


def read_traces(root, *, quic=True):
    def trace(path, source):
        events = defaultdict(list)
        anchor = last_ms = None
        for line in source:
            if not (line := line.lstrip("\x1e").strip()):
                continue
            record = json.loads(line, parse_float=Decimal)
            name, time = record.get("name", ""), record.get("time")
            if "trace" in record:
                anchor = qlog_anchor(record)
            if time is not None:
                last_ms = time if last_ms is None else max(last_ms, time)
            if name.startswith("moqt:") or name == "moq_cli:connection_ids" or (
                    quic and name in ("quic:packet_sent", "quic:packet_received", "quic:recovery_metrics_updated")):
                events[name].append((time, record["data"]))
        ids = events["moq_cli:connection_ids"]
        ids = ids[0][1] if len(ids) == 1 else {}
        return Trace(path.parent.parent.name, str(path.relative_to(root)), ids.get("scid"),
                     ids.get("peer_scid"), anchor, last_ms, events)

    for path in sorted(root.glob("*/qlog/*")):
        if path.name.endswith((".qlog.zst", ".sqlog.zst")):
            command = ["zstd", "-dc", "--", str(path)]
            with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
                result = trace(path, process.stdout)
                if process.wait() != 0:
                    raise subprocess.CalledProcessError(process.returncode, command)
            yield result
        elif path.suffix in (".qlog", ".sqlog"):
            with path.open() as source:
                yield trace(path, source)


def pair_traces(traces):
    def reciprocal(trace):
        return [other for other in traces if trace.cid and trace.peer_cid and other.node != trace.node
                and trace.cid == other.peer_cid and trace.peer_cid == other.cid]

    pairs, unpaired = [], []
    for trace in traces:
        peers = reciprocal(trace)
        if len(peers) == 1 and len(reciprocal(peers[0])) == 1:
            if trace.file < peers[0].file:
                pairs.append((trace, peers[0]))
        else:
            unpaired.append(trace)
    return pairs, unpaired


def subgroups(trace, side):
    verb = "created" if side == "tx" else "parsed"
    streams = {d["stream_id"]: dict(d, headers={}, completed={})
               for _, d in trace.events[f"moqt:subgroup_header_{verb}"]}
    for time, d in trace.events[f"moqt:subgroup_object_{verb}"]:
        if (stream := streams.get(d["stream_id"])) is not None:
            if stream.get("subgroup_id") is None:
                stream["subgroup_id"] = d.get("subgroup_id")
                if stream["subgroup_id"] is None:
                    stream["subgroup_id"] = d["object_id"]
            stream["headers"].setdefault(d["object_id"], (time, d.get("object_payload_length")))
    if side == "rx":
        for time, d in trace.events["moqt:subgroup_object_received"]:
            if (stream := streams.get(d["stream_id"])) is not None:
                stream["completed"].setdefault(d["object_id"], time)
    return streams


def subgroup_location(stream):
    return tuple(stream.get(key) for key in ("track_alias", "group_id", "subgroup_id"))


def validate_qlogs(root, nodes):
    traces = list(read_traces(root, quic=False))
    if not traces:
        raise ValueError("no qlogs")
    if set(nodes) - {trace.node for trace in traces}:
        raise ValueError("missing node qlog")
    if not any(name.startswith("moqt:subgroup_") for trace in traces for name in trace.events):
        raise ValueError("no MoQT subgroup events in qlogs")
    pairs, _ = pair_traces(traces)
    for pair in pairs:
        for sender, receiver in (pair, pair[::-1]):
            rx = subgroups(receiver, "rx")
            for sid, tx in subgroups(sender, "tx").items():
                other = rx.get(sid)
                if (other is not None and None not in subgroup_location(tx)
                        and subgroup_location(tx) == subgroup_location(other)
                        and tx["headers"].keys() & other["headers"].keys()):
                    return
    raise ValueError("incomplete measurement: no reciprocal MoQT object events paired; check raw qlogs")


def packet_key(packet):
    header = packet.get("header", {})
    kind = header.get("packet_type", "").lower()
    number = header.get("packet_number")
    if number is not None and kind in ("initial", "handshake", "0rtt", "1rtt"):
        return ("application" if kind.endswith("rtt") else kind, number)
    return None


def repeat_bytes(ranges, start, end):
    """Count overlap against the union of offsets already sent, then add this range."""
    i = bisect_left(ranges, (start,))
    if i and ranges[i - 1][1] >= start:
        i -= 1
    j, left, right, overlap = i, start, end, 0
    while j < len(ranges) and ranges[j][0] <= right:
        a, b = ranges[j]
        overlap += max(0, min(end, b) - max(start, a))
        left, right = min(left, a), max(right, b)
        j += 1
    ranges[i:j] = [(left, right)]
    return overlap


def stream_frames(packets):
    """Return observed stream frames, or None when packet frame logging is absent."""
    packets = [(time, packet) for time, packet in packets if packet_key(packet)]
    if not packets or any(not isinstance(packet.get("frames"), list) for _, packet in packets):
        return None
    return [(time, frame) for time, packet in packets for frame in packet["frames"]
            if "stream_id" in frame]


def quic_direction(sender, receiver, sent_frames):
    sent = {key for _, packet in sender.events["quic:packet_sent"] if (key := packet_key(packet))}
    received, highest, reordered = set(), {}, 0
    peer_packets = receiver.events["quic:packet_received"]
    for _, packet in peer_packets:
        key = packet_key(packet)
        if key not in sent or key in received:
            continue
        received.add(key)
        space, number = key
        previous = highest.get(space, -1)
        reordered += number < previous
        highest[space] = max(number, previous)
    recovery = [data for _, data in sender.events["quic:recovery_metrics_updated"]]
    loss = [data["cf_lost_packets"]["total"] for data in recovery
            if data.get("cf_lost_packets", {}).get("total") is not None]
    ranges, repeated = defaultdict(list), Counter()
    repeat_known = sent_frames is not None
    for _, frame in sent_frames or []:
        if frame["frame_type"] != "stream":
            continue
        start, length = frame.get("offset"), frame.get("raw", {}).get("payload_length")
        if start is None or length is None:
            repeat_known = False
        elif length > 0:
            sid = frame["stream_id"]
            repeated[sid] += repeat_bytes(ranges[sid], start, start + length)
    comparable = bool(sent and any(packet_key(p) for _, p in peer_packets))

    def samples(key, scale=1):
        values = [round(float(data[key]) * scale) for data in recovery if data.get(key) is not None]
        return distribution(values) if values else None

    return (dict(packets_sent=len(sent) if sent else None,
                 packets_not_observed_at_peer=len(sent - received) if comparable else None,
                 packets_reordered_at_peer=reordered if comparable else None,
                 packets_declared_lost=loss[-1] if loss else None,
                 smoothed_rtt_us=samples("smoothed_rtt", 1000),
                 congestion_window_bytes=samples("congestion_window"),
                 repeated_stream_bytes=sum(repeated.values()) if repeat_known else None),
            repeated if repeat_known else None)


def stream_signals(frames, kind):
    signals = {}
    for time, frame in frames or []:
        if frame["frame_type"] == kind:
            signals.setdefault(frame["stream_id"], (time, frame.get("error_code")))
    return signals


def termination(sid, stream, initiator, sent, received, peer_has_frames):
    _, peer_code = received.get(sid, (None, None))
    time, wire_code = sent.get(sid, (None, peer_code))
    code = None
    # WebTransport HTTP/3 stream error mapping (quiche_webtransport/src/error_code.rs).
    if wire_code is not None and 0x52e4a40fa8db <= wire_code <= 0x52e5ac983162 and (wire_code - 0x21) % 31:
        shifted = wire_code - 0x52e4a40fa8db
        code = shifted - shifted // 31
    names = {0: "InternalError", 1: "Canceled", 2: "DeliveryTimeout", 3: "SessionClosed"}
    return dict(stream_id=sid, group_id=stream.get("group_id"), subgroup_id=stream.get("subgroup_id"),
                initiator=initiator.node, first_sent_qlog_ms=float(time) if time is not None else None,
                first_sent_unix_us=initiator.unix_us(time),
                observed_at_peer=sid in received if peer_has_frames else None,
                wire_error_code=wire_code, moq_code=code, moq_code_name=names.get(code), local_cause=None)


def track_streams(sender, receiver, apps):
    tx, rx = subgroups(sender, "tx"), subgroups(receiver, "rx")
    aliases = defaultdict(set)
    for trace, side in ((sender, "tx"), (receiver, "rx")):
        for event in apps.get(trace.node, ()):
            if (event.get("event") == "track_alias" and trace.cid == event.get("local_cid")
                    and side == event.get("direction") and event.get("track")):
                aliases[(side, event.get("track_alias"))].add(event["track"])
    streams = defaultdict(list)
    for sid in sorted(tx.keys() | rx.keys()):
        lhs, rhs = tx.get(sid), rx.get(sid)
        names = aliases["tx", lhs.get("track_alias")] if lhs else set()
        names = names | (aliases["rx", rhs.get("track_alias")] if rhs else set())
        streams[next(iter(names)) if len(names) == 1 else None].append(sid)
    return tx, rx, streams


def subgroup_direction(sender, receiver, apps, sent, received, reverse_sent, reverse_received,
                       repeated):
    tx, rx, streams = track_streams(sender, receiver, apps)
    reset_sent = stream_signals(sent, "reset_stream")
    reset_received = stream_signals(received, "reset_stream")
    stop_sent = stream_signals(reverse_sent, "stop_sending")
    stop_received = stream_signals(reverse_received, "stop_sending")
    fins = {frame["stream_id"] for _, frame in sent or [] if frame["frame_type"] == "stream" and frame.get("fin")}
    # A header on one side with no peer event is only a zero if that peer recorded MoQT traffic.
    has_tx = any(name.startswith("moqt:") and events for name, events in sender.events.items())
    has_rx = any(name.startswith("moqt:") and events for name, events in receiver.events.items())
    tracks = {}
    for track, ids in streams.items():
        if track is None:
            continue
        txs, rxs = [tx[i] for i in ids if i in tx], [rx[i] for i in ids if i in rx]
        latencies, resets, stops, repeated_streams = [], [], [], []
        can_time = sender.anchor is not None and receiver.anchor is not None and has_tx and has_rx
        for sid in ids:
            lhs, rhs = tx.get(sid), rx.get(sid)
            stream = lhs or rhs
            if repeated is not None and repeated[sid]:
                repeated_streams.append(dict(stream_id=sid, group_id=stream["group_id"],
                                             subgroup_id=stream.get("subgroup_id"), bytes=repeated[sid]))
            queued, parsed = (lhs or {}).get("headers", {}), (rhs or {}).get("headers", {})
            completed = (rhs or {}).get("completed", {})
            if can_time and lhs and rhs and subgroup_location(lhs) == subgroup_location(rhs):
                for obj in queued.keys() & completed.keys():
                    start, end = sender.unix_us(queued[obj][0]), receiver.unix_us(completed[obj])
                    if start is not None and end is not None and end >= start:
                        latencies.append(end - start)
            if sid in reset_sent or sid in reset_received:
                record = termination(sid, lhs or rhs, sender, reset_sent, reset_received, received is not None)
                not_parsed = sorted(queued.keys() - parsed.keys()) if has_tx and has_rx else None
                not_completed = sorted(obj for obj in parsed.keys() - completed.keys() if parsed[obj][1] != 0)
                record.update(queued_objects_without_parsed_header=not_parsed,
                              parsed_objects_without_completion=not_completed if has_rx else None)
                resets.append(record)
            if sid in stop_sent or sid in stop_received:
                stops.append(termination(sid, rhs or lhs, receiver, stop_sent, stop_received, reverse_received is not None))
        tracks[track] = dict(
            delivery="subgroup_stream",
            logical_subgroups_sent=len({subgroup_location(s)[1:] for s in txs if None not in subgroup_location(s)[1:]})
            if has_tx else None,
            streams_opened=len(txs) if has_tx else None,
            streams_with_fin_sent=len(fins.intersection(ids)) if sent is not None else None,
            streams_with_reset_sent=len(reset_sent.keys() & set(ids)) if sent is not None else None,
            streams_with_stop_sending_received=len(stop_received.keys() & set(ids)) if reverse_received is not None else None,
            object_headers_queued=sum(len(s["headers"]) for s in txs) if has_tx else None,
            object_headers_parsed=sum(len(s["headers"]) for s in rxs) if has_rx else None,
            object_payloads_completed=sum(len(s["completed"]) for s in rxs) if has_rx else None,
            header_to_payload_complete_us=distribution(latencies) if can_time else None,
            repeated_stream_bytes=sum(repeated[sid] for sid in ids) if repeated is not None else None,
            streams_with_repeated_bytes=repeated_streams if repeated is not None else None,
            resets=resets if sent is not None or received is not None else None,
            stop_sending=stops if reverse_sent is not None or reverse_received is not None else None)
    return tracks, len(streams[None])


def datagram_side(trace, apps, side, event_name, track):
    if trace.node not in apps:
        return None
    app = apps[trace.node]
    cids = {e.get("local_cid") for e in app if e.get("event") == "track_alias"
            and e.get("direction") == side and e.get("track") == track}
    events = [e for e in app if e.get("event") == event_name and e.get("track") == track]
    if any(e.get("local_cid") is None for e in events) and cids != {trace.cid}:
        return None
    if trace.cid not in cids and not any(e.get("local_cid") == trace.cid for e in events):
        return None
    return [e for e in events if e.get("local_cid") in (None, trace.cid)]


def datagram_track(sender, receiver, apps, track, time_key):
    sent = datagram_side(sender, apps, "tx", "datagram_send", track)
    received = datagram_side(receiver, apps, "rx", "datagram_received", track)
    if sent is received is None:
        return None

    def first_times(events):
        found = {}
        for event in events:
            key = (event.get("group_id"), event.get("object_id"))
            time = event.get("monotonic_us")
            previous = found.get(key, {})
            previous_time = previous.get("monotonic_us")
            if None not in key and (key not in found or (time is not None and
                                                        (previous_time is None or time < previous_time))):
                found[key] = event
        return {key: event.get(time_key) for key, event in found.items()}

    submitted = [e for e in sent or [] if e.get("outcome") == "submitted"]
    tx, rx = first_times(submitted), first_times(received or [])
    have_both = sent is not None and received is not None
    latencies = ([rx[k] - tx[k] for k in tx.keys() & rx.keys()
                  if tx[k] is not None and rx[k] is not None and rx[k] >= tx[k]])
    return dict(delivery="datagram", submitted=len(submitted) if sent is not None else None,
                local_send_drops=sum(e.get("outcome") == "dropped" for e in sent) if sent is not None else None,
                received=len(received) if received is not None else None,
                submitted_not_observed_at_peer=len(tx.keys() - rx.keys()) if have_both else None,
                submission_to_receive_us=distribution(latencies) if have_both else None)


def report(root, horizon):
    traces = list(read_traces(root))
    pairs, unpaired = pair_traces(traces)
    manifest = root / "topology.json"
    topology = json.loads(manifest.read_text()) if manifest.exists() else {}
    shared_clock = topology.get("shared_clock") is True
    links = {frozenset(c["nodes"]): c["physical_links"] for c in topology.get("connections", [])}
    apps = {}
    for path in root.glob("*/app.jsonl"):
        with path.open() as source:
            apps[path.parent.name] = [json.loads(line) for line in source if line.strip()]
    datagram_tracks = {e["track"] for events in apps.values() for e in events
                       if e.get("event") in ("datagram_send", "datagram_received") and e.get("track")}
    # The producer-to-subscriber chain is recoverable from paired qlogs even without a manifest.
    graph = defaultdict(set)
    for a, b in pairs:
        graph[a.node].add(b.node)
        graph[b.node].add(a.node)
    distance, queue = {"server": 0}, deque(["server"])
    while queue:
        node = queue.popleft()
        for other in graph[node] - distance.keys():
            distance[other] = distance[node] + 1
            queue.append(other)

    def rank(trace):
        return distance.get(trace.node, float("inf")), trace.node, trace.file

    pairs = sorted((sorted(pair, key=rank) for pair in pairs), key=lambda pair: tuple(map(rank, pair)))
    connections = []
    seen = Counter()
    for a, b in pairs:
        key = frozenset((a.node, b.node))
        role = "producer_local" if key == {"server", "origin"} else "measured_path"
        seen[key] += 1
        name = f"{a.node}--{b.node}"
        if seen[key] > 1:
            name += f"#{seen[key]}"
        directions = []
        sent = [stream_frames(t.events["quic:packet_sent"]) for t in (a, b)]
        received = [stream_frames(t.events["quic:packet_received"]) for t in (a, b)]
        for i, (sender, receiver) in enumerate(((a, b), (b, a))):
            quic, repeated = quic_direction(sender, receiver, sent[i])
            tracks, unknown = subgroup_direction(sender, receiver, apps, sent[i], received[1 - i], sent[1 - i],
                                                 received[i], repeated)
            for track in sorted(datagram_tracks):
                datagrams = datagram_track(sender, receiver, apps, track,
                                           "monotonic_us" if shared_clock else "observed_us")
                if datagrams is not None and track not in tracks:
                    tracks[track] = datagrams
            directions.append({"from": sender.node, "to": receiver.node, "quic": quic, "tracks": tracks,
                               "unattributed_subgroup_streams": unknown})
        connections.append(dict(id=name, role=role, physical_links=links.get(key),
                                endpoints=[a.endpoint(), b.endpoint()], trace_pairing="reciprocal_cids",
                                directions=directions))
    return dict(scope="full_trace", player_window=dict(start_unix_us=horizon[0], end_unix_us=horizon[1]),
                connections=connections, unpaired_traces=[t.endpoint() for t in unpaired],
                missing_connections=[c["nodes"] for c in topology.get("connections", [])
                                     if frozenset(c["nodes"]) not in seen])
