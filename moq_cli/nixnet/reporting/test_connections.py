import json
import tempfile
import unittest
from pathlib import Path

from connections import repeat_bytes, report


VIDEO = "tos--video"
INPUT = "game--input"


def event(name, time, **data):
    return dict(name=name, time=time, data=data)


def packet(side, number, time, *frames, kind="1RTT"):
    return event(f"quic:packet_{side}", time,
                 header=dict(packet_type=kind, packet_number=number), frames=list(frames))


def stream(sid, offset, length, **fields):
    return dict(frame_type="stream", stream_id=sid, offset=offset, raw=dict(payload_length=length), **fields)


def alias(cid, direction, track):
    return dict(event="track_alias", local_cid=cid, direction=direction, track_alias=0, track=track)


def datagram(event, group, time, **fields):
    return dict(event=event, track=INPUT, group_id=group, object_id=0, monotonic_us=time, **fields)


def write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def trace(root, node, cid, peer_cid, *records):
    write(root / node / "qlog" / f"{cid}.sqlog", [
        dict(trace=dict(common_fields=dict(reference_time=dict(wall_clock_time="2026-01-02T03:04:05.123456789Z")))),
        event("moq_cli:connection_ids", 0.1, scid=cid, peer_scid=peer_cid),
        *records])


class ConnectionsTest(unittest.TestCase):
    def test_partial_offset_repeats_count_once_per_send(self):
        ranges = []
        self.assertEqual([repeat_bytes(ranges, a, b) for a, b in [(0, 5), (10, 15), (3, 12), (0, 15)]],
                         [0, 0, 4, 15])
        self.assertEqual(ranges, [(0, 15)])

    def test_recovery_subgroup_signals_and_datagrams_by_direction(self):
        def header(verb, sid):
            return event(f"moqt:subgroup_header_{verb}", 1.25, stream_id=sid, track_alias=0, group_id=3,
                         subgroup_id=None if sid == 3 else 7)

        def obj(verb, sid, oid, time):
            return event(f"moqt:subgroup_object_{verb}", time, stream_id=sid, object_id=oid, object_payload_length=10)

        reset = dict(frame_type="reset_stream", stream_id=3, error_code=0x52e4a40fa8dd)
        stop = dict(frame_type="stop_sending", stream_id=7, error_code=0x52e4a40fa8dc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "topology.json").write_text(json.dumps(dict(shared_clock=True, connections=[
                dict(nodes=["origin", "client"], physical_links=["origin--relay", "relay--client"]),
                dict(nodes=["server", "origin"], physical_links=["server--origin"])])))
            trace(root, "origin", "a", "b",
                  header("created", 3), obj("created", 3, 7, 2.5), obj("created", 3, 8, 2.6),
                  obj("created", 3, 9, 2.7), header("created", 7), obj("created", 7, 10, 3),
                  packet("sent", 0, 3, kind="initial"),
                  packet("sent", 0, 4, stream(3, 0, 10), kind="0RTT"),
                  packet("sent", 1, 5, stream(3, 5, 12), stream(7, 0, 5, fin=True)),
                  packet("sent", 2, 6, reset), packet("sent", 3, 7, reset),
                  packet("received", 1, 9, stop),
                  event("quic:recovery_metrics_updated", 7.5, cf_lost_packets=dict(total=2), smoothed_rtt=14.5),
                  event("quic:recovery_metrics_updated", 8.5, cf_lost_packets=dict(total=3), congestion_window=8000))
            trace(root, "client", "b", "a",
                  header("parsed", 3), obj("parsed", 3, 7, 3.5), obj("received", 3, 7, 4.0),
                  obj("parsed", 3, 8, 5.2), header("parsed", 7), obj("parsed", 7, 10, 6.0),
                  packet("received", 1, 5.5), packet("received", 0, 6, kind="0RTT"),
                  packet("received", 2, 8, reset), packet("sent", 1, 8, stop))
            write(root / "origin/app.jsonl", [alias("a", "tx", VIDEO), alias("a", "rx", INPUT),
                                              datagram("datagram_received", 0, 25)])
            write(root / "client/app.jsonl", [alias("b", "rx", VIDEO), alias("b", "tx", INPUT),
                                              datagram("datagram_send", 0, 20, outcome="submitted"),
                                              datagram("datagram_send", 1, 21, outcome="submitted"),
                                              datagram("datagram_send", 2, 22, outcome="dropped")])
            result = report(root, (1, 10))
            self.assertEqual(result["scope"], "full_trace")
            self.assertNotIn("schema_version", result)
            self.assertEqual(result["missing_connections"], [["server", "origin"]])
            connection, = result["connections"]
            self.assertEqual(connection["physical_links"], ["origin--relay", "relay--client"])
            first, second = sorted(connection["directions"], key=lambda d: d["from"], reverse=True)
            self.assertEqual((first["from"], first["to"]), ("origin", "client"))
            quic = first["quic"]
            self.assertEqual([quic[k] for k in ("packets_sent", "packets_not_observed_at_peer",
                                               "packets_declared_lost", "packets_reordered_at_peer",
                                               "repeated_stream_bytes")], [5, 2, 3, 1, 5])
            self.assertEqual(quic["smoothed_rtt_us"]["median"], 14500)
            video = first["tracks"][VIDEO]
            self.assertEqual([video[k] for k in ("streams_opened", "logical_subgroups_sent", "streams_with_fin_sent",
                                                "streams_with_reset_sent", "streams_with_stop_sending_received",
                                                "object_headers_queued", "object_headers_parsed",
                                                "object_payloads_completed")], [2, 1, 1, 1, 1, 4, 3, 1])
            self.assertEqual(video["header_to_payload_complete_us"]["median"], 1500)
            self.assertEqual(video["streams_with_repeated_bytes"],
                             [dict(stream_id=3, group_id=3, subgroup_id=7, bytes=5)])
            record, = video["resets"]
            self.assertEqual(record["first_sent_unix_us"], 1767323045129456)
            self.assertEqual(record["moq_code_name"], "DeliveryTimeout")
            self.assertIsNone(record["local_cause"])
            self.assertTrue(record["observed_at_peer"])
            self.assertEqual(record["parsed_objects_without_completion"], [8])
            self.assertEqual(record["queued_objects_without_parsed_header"], [9])
            self.assertEqual(video["stop_sending"][0]["initiator"], "client")
            self.assertEqual(video["stop_sending"][0]["moq_code_name"], "Canceled")
            inputs = second["tracks"][INPUT]
            self.assertEqual([inputs[k] for k in ("submitted", "local_send_drops", "received",
                                                  "submitted_not_observed_at_peer")], [2, 1, 1, 1])
            self.assertEqual(inputs["submission_to_receive_us"]["median"], 5)

    def test_archived_chain_and_missing_quic_or_ambiguous_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for a, b, tx, rx in [("server", "origin", "a", "b"), ("origin", "relay", "c", "d"),
                                 ("relay", "client", "e", "f")]:
                trace(root, a, tx, rx, event("moqt:subgroup_header_created", 1, stream_id=3,
                                           group_id=0, subgroup_id=0, track_alias=0))
                trace(root, b, rx, tx, event("moqt:subgroup_header_parsed", 2, stream_id=3,
                                           group_id=0, subgroup_id=0, track_alias=0))
            trace(root, "relay", "unused", "missing")
            write(root / "origin/app.jsonl", [alias("c", "tx", VIDEO),
                                              alias("b", "tx", INPUT), alias("c", "tx", INPUT),
                                              datagram("datagram_send", 0, 4, outcome="submitted")])
            write(root / "relay/app.jsonl", [alias("d", "rx", VIDEO), alias("d", "rx", INPUT),
                                             datagram("datagram_received", 0, 7)])
            summary = report(root, (1, 10))
            connections = summary["connections"]
            self.assertEqual([c["id"] for c in connections], ["server--origin", "origin--relay", "relay--client"])
            self.assertEqual(connections[0]["role"], "producer_local")
            self.assertEqual([t["cid"] for t in summary["unpaired_traces"]], ["unused"])
            self.assertIsNone(connections[1]["physical_links"])
            direction = connections[1]["directions"][0]
            self.assertTrue(all(v is None for v in direction["quic"].values()))
            self.assertEqual(direction["unattributed_subgroup_streams"], 1)
            self.assertNotIn(VIDEO, direction["tracks"])
            game = direction["tracks"][INPUT]
            self.assertEqual(game["received"], 1)
            self.assertIsNone(game["submitted"])
            self.assertIsNone(game["submitted_not_observed_at_peer"])
            self.assertIsNone(game["submission_to_receive_us"])

    def test_cloud_timing_uses_pair_error_and_wall_clock_datagrams(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            topology = dict(shared_clock=False, connections=[
                dict(nodes=["server", "relay"], physical_links=["server--relay"])],
                clock_sync=dict(max_pair_error_us=1000,
                                node_error_us=dict(server=600, relay=500, client=None)))
            (root / "topology.json").write_text(json.dumps(topology))
            trace(root, "server", "a", "b",
                  event("moqt:subgroup_header_created", 1, stream_id=3, track_alias=0,
                        group_id=3, subgroup_id=7),
                  event("moqt:subgroup_object_created", 2, stream_id=3, object_id=7,
                        object_payload_length=10))
            trace(root, "relay", "b", "a",
                  event("moqt:subgroup_header_parsed", 1, stream_id=3, track_alias=0,
                        group_id=3, subgroup_id=7),
                  event("moqt:subgroup_object_parsed", 2, stream_id=3, object_id=7,
                        group_id=3, subgroup_id=7, object_payload_length=10),
                  event("moqt:subgroup_object_received", 4, stream_id=3, object_id=7,
                        group_id=3, subgroup_id=7))
            send = dict(event="datagram_send", track=INPUT, group_id=0, object_id=0,
                        outcome="submitted", monotonic_us=9000, observed_us=1000, local_cid="a")
            receive = dict(event="datagram_received", track=INPUT, group_id=0, object_id=0,
                           monotonic_us=2, observed_us=1500, local_cid="b")
            input_alias_server = dict(alias("a", "tx", INPUT), track_alias=1)
            input_alias_relay = dict(alias("b", "rx", INPUT), track_alias=1)
            write(root / "server/app.jsonl", [
                alias("a", "tx", VIDEO), input_alias_server, send])
            write(root / "relay/app.jsonl", [
                alias("b", "rx", VIDEO), input_alias_relay, receive])

            def tracks():
                result = report(root, (1, 10))
                direction = next(d for c in result["connections"] for d in c["directions"]
                                 if (d["from"], d["to"]) == ("server", "relay"))
                return direction["tracks"]

            output = tracks()
            self.assertEqual(output[VIDEO]["header_to_payload_complete_us"]["median"], 2000)
            self.assertEqual(output[INPUT]["submission_to_receive_us"]["median"], 500)
            self.assertEqual(output[INPUT]["received"], 1)

            topology["clock_sync"]["node_error_us"].update(server=400, relay=500)
            (root / "topology.json").write_text(json.dumps(topology))
            output = tracks()
            self.assertEqual(output[VIDEO]["header_to_payload_complete_us"]["median"], 2000)
            self.assertEqual(output[INPUT]["submission_to_receive_us"]["median"], 500)
