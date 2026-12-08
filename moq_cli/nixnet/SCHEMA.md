# NixNet measurement artifacts

Paths are relative to one directory under `results/`. `server` is the video
producer, `client` is the subscriber and headless player, and `origin` is the
producer's local MoQ relay. Intermediate nodes are named by the topology.
They run MoQ relays in split mode and route IP without a MoQ trace in direct
mode. The video track is `tos--video`; the synthetic gaming runs also carry
`game--input` in the reverse direction.

Wall-clock timestamps are Unix microseconds unless noted. Media timestamps,
durations, latency, and jitter in `_us` fields are microseconds, not Unix
timestamps. Media ticks are converted using the accompanying time base or
timescale. An empty CSV cell means not applicable, unavailable, or not joined;
it is not zero. Raw JSONL records can omit inapplicable fields or use `null`.
Fields named `monotonic_us` or ending in `_mono_us` instead use the monotonic
clock. On runs marked `shared_clock: false`, cross-node application timing uses
wall-clock timestamps. Qlog comparisons use UTC reference times. Clock-health
warnings describe uncertainty but do not suppress available timing results.

## `buffers.csv`

One row per raw `buffer` event, sorted across nodes by `observed_us`, with
untimestamped rows last. The MoQ writer and player measure different queues.

| Field | Measurement |
| --- | --- |
| `source` | `app` for the MoQ file writer; `player` for the decoded-video queue. |
| `node` | Node directory the exporter read the record from. |
| `event` | Always `buffer`. |
| `track` | Namespace-qualified media track. |
| `observed_us` | Wall-clock time of the snapshot: when the writer emits its metric or when the player logs the queue under its lock. |
| `stage` | `moq_output` at the client's cache-to-fMP4 writer; `decoded_playout` at the client's decoded-video queue. |
| `reason` | Writer: `fragment_staged` after building a fragment, before writing it to the FIFO; `no_ready_object` on entering a state with no next object ready to drain. Player: `decoded` after enqueue, `startup` when the clock starts, `played`/`late_drop`/`catchup_drop` after dequeue, `rate_change` after a speed change, and `underrun`/`recovered` on underrun transitions. |
| `ready_count` | Writer, `fragment_staged`: one for the staged object plus complete objects after it up to the first in-progress object, excluding canceled objects. Writer, `no_ready_object`: all complete cached objects after the output cursor, even beyond an in-progress object. Player: number of queued decoded frames, excluding the currently presented frame. |
| `pacing_backlog_objects` | Writer's count after the staged object (`ready_count - 1`), logged only with opt-in fMP4 timestamp pacing. |
| `pacing_factor` | Writer's multiplier for the estimated fMP4 sample duration when timestamp pacing is enabled; does not control write timing. |
| `playhead_us` | Player's media position on its playout clock; before startup, the first queued frame's presentation timestamp. |
| `contiguous_ready_us` | Media time covered from the playhead by the current frame and adjacent decoded frames, stopping at a timestamp gap beyond the player's tolerance. |
| `startup_target_us` | Contiguous media required before starting. `live` uses zero but still requires one decoded frame. |
| `playback_rate_pct` | Player clock rate: `100` for 1× or `103` for 1.03×. |
| `estimated_live_lag_us` | `low-latency` after startup only: inferred live position minus playhead, using the fastest observed decode arrival and an assumed 1× source clock. Not an absolute end-to-end delay. |
| `underrun` | Player's current underrun flag. `fixed` and `low-latency` detect empty contiguous coverage; `live` detects an empty queue with no frame still active. |

## `frames.csv`

One row per server video encoder packet (`enc_post`), in encoder-record order.
The exporter joins encoder to pre-mux by track and packet sequence, requiring
equal payload sizes. It joins pre-mux to publisher ingest by track, payload
size, and exact DTS after applying a constant shift. The shift must have a
unique best fit supported by at least two mux packets. It joins ingest to
client cache/output by track, group, and object ID, then output to player by
track and exact payload byte offset in the client's fMP4 stream.

| Field | Measurement |
| --- | --- |
| `track` | Source track name. |
| `source_seq` | FFmpeg encoder packet sequence number. |
| `timebase_num`, `timebase_den` | Encoder packet time base; one tick is `timebase_num / timebase_den` seconds. |
| `pts`, `dts` | Encoder packet presentation and decode timestamps, in encoder ticks. |
| `payload_bytes` | Encoder packet size in bytes, excluding MP4 and network framing. |
| `source_keyframe` | FFmpeg encoder packet's keyframe flag. |
| `keyframe` | Sync-sample flag reported by the publisher's fMP4 demuxer. |
| `encoded_us` | Server collector receives the FFmpeg post-encode stats line; not source capture time. |
| `mux_us` | Server collector receives the matching FFmpeg pre-mux stats line; not completion of the MP4 write. |
| `group_id`, `object_id` | MoQ location assigned or attempted by the publisher for this sample. |
| `ingest_us` | Publisher's metric after demuxing the sample and attempting to insert it in the local MoQ cache. |
| `source_dts_ticks`, `source_duration_ticks` | Decode timestamp and sample duration as read from the publisher's input MP4, in source ticks. |
| `source_timescale` | Publisher input MP4 track timescale, in ticks per second. |
| `accepted` | Whether the publisher inserted the sample into its local cache. |
| `dts_shift_num`, `dts_shift_den` | Exact rational offset in seconds added to the pre-mux DTS (converted to seconds) to match the publisher's demuxed DTS. |
| `cache_ready_us` | Client MoQ application observes the object become complete in its local cache, if uniquely matched. |
| `cache_status` | `ready`, `missing`, or `ambiguous` when there are one, zero, or multiple client `cache_ready` events for the object. Independent of the final join status. |
| `output_staged_us` | Client MoQ application has constructed the output fragment in memory. |
| `fifo_written_us` | Client MoQ application has written the entire staged fragment to the FIFO; not the reader's arrival time. |
| `fragment_seq` | Sequence number assigned by the client's fMP4 writer. |
| `output_dts` | Decode timestamp written to the client's fragment (`tfdt`), in output ticks. |
| `output_timescale` | Client fMP4 track timescale, in ticks per second. |
| `declared_duration_ticks` | Duration written in the client fMP4 sample, in output ticks. Estimated from consecutive source decode timestamps (zero for the first sample), optionally scaled by writer timestamp pacing. |
| `payload_byte_offset` | Zero-based offset of the compressed sample payload from the start of the client fMP4 byte stream, including preceding container bytes. |
| `decoded_ready_us` | Client player obtains the decoded frame from FFmpeg, before enqueue or any wait for queue space. |
| `playout_due_us` | Client player's scheduled presentation time. For a `live` frame actually played, it is no earlier than decode readiness. |
| `played_us` | Client player consumes the frame for headless presentation; no display or scan-out is measured. Blank for drops. |
| `media_pts_us` | Client decoder's best-effort presentation timestamp converted to media microseconds. |
| `duration_us` | Duration used by the player, from the decoded frame or the nominal frame rate if the duration is absent or too large. |
| `latency_us` | `played_us - encoded_us`: server encoder-stat observation to headless presentation. Blank when a required timestamp is unavailable; clock-health warnings do not suppress it. |
| `playout_lateness_us` | `played_us - playout_due_us`: presentation time minus the player's deadline. |
| `played_interval_us` | Elapsed wall time between adjacent played source packets eligible for jitter measurement. |
| `jitter_us` | `played_interval_us` minus the difference between the two scheduled presentation times. Only for consecutive source sequence numbers, both played, with increasing media and scheduled times and no intervening reported underrun. Signed; not packet-arrival jitter. |
| `status` | Result of the join or the player's outcome, as listed below. |

| `status` | Meaning |
| --- | --- |
| `mux_missing`, `mux_ambiguous` | Zero or multiple pre-mux records for the encoder packet's track and sequence. |
| `mux_payload_mismatch` | The single pre-mux match has a different payload size. |
| `shift_unresolved` | No uniquely supported pre-mux-to-ingest DTS shift for the track. |
| `ingest_missing`, `ingest_ambiguous` | Zero or multiple publisher ingest records match the shifted DTS, track, and payload size. |
| `ingest_rejected` | The matched publisher record reports that local cache insertion failed. |
| `before_subscription` | No client cache-ready or output event, and the object precedes the only recorded accepted start boundary for the track. |
| `output_missing`, `output_ambiguous` | No usable output byte offset, or output records repeat an event kind or disagree on the offset. |
| `playout_missing`, `playout_ambiguous` | Zero or multiple player outcomes at the matched track and offset. A trailing frame beyond the measurement window can be missing. |
| `played`, `late_drop`, `catchup_drop` | Player presented the decoded frame, missed its presentation window, or intentionally skipped it to catch up. |
| `playout_unknown` | A matched player record did not specify an outcome. |

Missing joins and drops are not counts of lost network packets.

## `summary.json`

Written from `frames.csv` and `client/player.jsonl` by the direct and split targets or
when `summary.py` is run manually. The CLI writes one object per run and
prints those objects as a JSON array.

Call workloads also read `server/player.jsonl`. `workload` is `call`,
`directions` maps `a_to_b` and `b_to_a` to the corresponding keys in `tracks`,
and `player_windows` records the individual receiver windows keyed by node.
`horizon_source` is `player_window_overlap` and `common_window` records that
overlap. The call summary counts presentations, drops, and underruns within
that window and samples latency by the timestamp of the endpoint event being
measured (`played_us` or `decoded_ready_us`). `matched_played_frames` counts
unique encoder-to-playout joins in that window. Raw export status, join
coverage and source bitrate use the full run. For cloud calls,
`endpoint_clock_error_bound_us` is the sum of the two endpoints' bounds,
or `null` if either is unavailable. The call topology lists the required
`sfu` separately from the optional `relay_chain` (ordered from A to the SFU).

| Field | Measurement |
| --- | --- |
| `run` | Run directory as passed to the summary tool (usually `.` when generated by the testbed). |
| `percentile_method` | Linear interpolation between sorted samples at index `(n - 1) * p`. |
| `horizon_source` | `measurement`: time window comes from the player's single `measurement` event. |
| `profile`, `target_us` | Copied from that player event. Historical runs keep the name they originally recorded. |
| `clock_sync` | Cloud-only copy of `topology.json` clock samples and error metadata. Unhealthy or over-budget clocks generate warnings, not timing filters. |
| `tracks` | Object keyed by track name. Each value has the fields below. |
| `moq_connections` | Per-connection and per-direction report from raw qlogs and application events, described below. |
| `gaming` | End-to-end synthetic input and reaction metrics, present only for gaming workloads. |

| Per-track field | Measurement |
| --- | --- |
| `played_frames` | Raw `played` events with a presentation timestamp, whether joined or not. |
| `late_drop`, `catchup_drop` | Raw player counts by drop outcome, whether joined or not. |
| `source_rows`, `export_status_counts` | Number of encoder rows and the breakdown by `frames.csv` status. |
| `source_bitrate` | Video payload bitrate before container or transport overhead. `media_duration_seconds` spans the encoder DTS range plus one median interval between distinct DTS values for the last sample. `mean_bits_per_second` uses all encoder packet bytes. `full_second_buckets_bits_per_second` counts bits by DTS in each complete one-second media bucket starting at the first DTS. If any source row lacks valid size or timing, or fewer than two distinct DTS values exist, duration and mean are `null` and buckets are empty. Player joins do not affect these values. |
| `source_frame_size_bytes`, `source_keyframe_size_bytes` | Distributions of nonnegative encoder packet sizes for all frames and for source keyframes. Both fields and `source_bitrate` are omitted if no valid sizes exist. |
| `join_coverage.joined_playout` | Rows with a `played` or drop outcome that agrees with a unique raw player event at an offset unique on both sides. |
| `join_coverage.player_playout` | Number of raw player `playout` records, including drops. |
| `join_coverage.source_fraction`, `join_coverage.player_fraction` | `joined_playout` divided by `source_rows` and by `player_playout`, respectively; `null` for a zero denominator. |
| `encoder_to_play_us` | Distribution of `played_us - encoded_us` for joined played frames with nonnegative latency. |
| `encoder_to_decoded_ready_us` | Distribution of `decoded_ready_us - encoded_us` for joined frames, including drops, with nonnegative latency. |
| `nominal_frame_duration_us` | Median of positive player durations on joined rows, including drops; `null` when unavailable. |
| `latency_outliers.threshold_us` | Median encoder-to-play latency plus `nominal_frame_duration_us`, or `null` if either is missing. |
| `latency_outliers.count`, `latency_outliers.sample_count`, `latency_outliers.fraction` | Samples strictly above the threshold, total valid encoder-to-play samples, and their ratio. Count and fraction are `null` without a threshold. |
| `playout_jitter_us`, `absolute_playout_jitter_us` | Distributions of signed `jitter_us` and its magnitude, using joined played rows with jitter available. |
| `underrun.count`, `underrun.duration_us` | Number and total wall time of positive-length underruns from player buffer-state transitions, clipped to the measurement window. Startup buffering is excluded. |
| `underrun.start_us`, `underrun.end_us` | Start (inclusive) and end (exclusive) of the player's measurement window, not of an individual underrun. |

Each distribution contains `count` (sample count), `median` (p50), `p95`,
and `p99`. Percentiles are `null` for an empty sample set. Only underrun
intervals are explicitly clipped to the measurement window by the summary.

### `moq_connections`

`scope` is `full_trace`: counts include startup and teardown. `player_window`
gives `start_unix_us` and `end_unix_us` for reference, not as a filter.
`connections` contains reciprocal CID pairs in producer-to-subscriber order.
`unpaired_traces` lists qlogs without a unique reciprocal match, and
`missing_connections` lists expected node pairs from the topology with no
matched trace. `null` means unavailable evidence, not an observed zero.

| Connection field | Measurement |
| --- | --- |
| `id`, `role`, `physical_links` | Run-local connection name, `producer_local` (`server`–`origin`) or `measured_path`, and underlying links from `topology.json`. `physical_links` is `null` on older runs without the manifest. Direct spans the entire impaired path in one connection; split has one connection per link. |
| `endpoints`, `trace_pairing` | Node, local and peer CID, relative qlog path, and the qlog reference and last recorded timestamp in Unix microseconds where available. Pairs are matched only by reciprocal CIDs. |
| `directions` | One entry each way, with `from`, `to`, `quic`, and `tracks`. `unattributed_subgroup_streams` counts observed streams without a unique track mapping. |

| `quic` field | Measurement |
| --- | --- |
| `packets_sent`, `packets_not_observed_at_peer`, `packets_reordered_at_peer` | Distinct numbered sends, sends without a peer receive record, and matched receives below the highest packet number already seen in the same number space. Packet non-observation does not prove a link drop. |
| `packets_declared_lost` | Sender's final `cf_lost_packets.total` from `quic:recovery_metrics_updated`; may include packets that arrived after a loss decision. |
| `smoothed_rtt_us`, `congestion_window_bytes` | Distributions of qlog samples, not time-weighted; include startup samples. |
| `repeated_stream_bytes` | STREAM bytes whose offsets overlap previously logged sends on the same connection, direction and stream. Counts each repeated transmission, including probes or spurious repeats, not physical packet losses or exact object payload bytes. |

| `tracks.<track>` field | Measurement |
| --- | --- |
| `delivery` | `subgroup_stream` for reliable video or `datagram` for input. A subgroup stream's track is resolved using the connection-local, direction-specific aliases in the app logs. |
| `logical_subgroups_sent`, `streams_opened` | Distinct group/subgroup pairs and distinct stream IDs with a sender subgroup header. More than one stream can carry a subgroup. The first object ID resolves an implicit subgroup ID when observed. |
| `streams_with_fin_sent`, `streams_with_reset_sent`, `streams_with_stop_sending_received` | Distinct streams with the corresponding frame logged at the media sender. A FIN sent is not confirmation of delivery. |
| `object_headers_queued`, `object_headers_parsed`, `object_payloads_completed` | Distinct object IDs per stream at sender header creation, receiver header parsing, and receiver payload completion respectively. Queuing a header is not sending it on the wire. |
| `header_to_payload_complete_us` | Distribution for matched sender header and receiver completion records when both qlogs have a clock reference. Includes sender queuing time; clock-health warnings do not suppress it. |
| `repeated_stream_bytes`, `streams_with_repeated_bytes` | Same repeated bytes as in `quic`, restricted to the track, with a breakdown by stream and subgroup. |
| `resets`, `stop_sending` | One record per observed stream and signal. Each includes the initiator, stream/group/subgroup IDs, first logged send time, reception evidence, raw error code and decoded WebTransport/MoQ code. A reset also lists queued objects whose headers were never parsed, and parsed objects without payload completion **on that stream**. It does not imply the object couldn't arrive on another stream. `local_cause` is `null`: the wire code does not identify a cache eviction or other local policy decision. |
| `submitted`, `local_send_drops`, `received` | Datagram application event counts. Old logs without a connection ID are only used when the track and direction map to one local connection. |
| `submitted_not_observed_at_peer`, `submission_to_receive_us` | Submitted datagram locations with no matching receiver event, and elapsed time between first submission and first receipt. Cloud timing uses app wall-clock timestamps; shared-clock local runs retain monotonic timing. Clock-health warnings do not suppress timing. Missing receipt is not a confirmed wire drop. |

## `server/source.jsonl`

One record per FFmpeg packet-stat line, from two independent FIFO readers.
Records from the two readers can interleave.

| Field | Measurement |
| --- | --- |
| `track` | Source track name. |
| `stage` | `enc_post` for FFmpeg's post-encode packet stats, or `mux_pre` for its pre-mux packet stats. |
| `observed_us` | Server collector's wall-clock timestamp when it reads the stats line, before parsing it. |
| `seq` | FFmpeg packet sequence at this stage. |
| `timebase_num`, `timebase_den` | This stage's FFmpeg packet time base, in seconds per tick as a ratio. |
| `pts`, `dts` | Packet presentation and decode timestamps at this stage, in that time base. |
| `payload_bytes` | FFmpeg packet size at this stage in bytes. |
| `keyframe` | Packet keyframe marker from FFmpeg, converted to a boolean. |

## `<node>/app.jsonl`

One record per MoQ application metric. Common fields are `event` (kind),
`track` (namespace-qualified name), and `observed_us` (wall clock sampled
at metric emission on that node). The file's directory identifies the node.

| `event` | Where logged and additional fields |
| --- | --- |
| `ingest` | Producer, after an input fMP4 sample is demuxed and local cache insertion attempted. `group_id`, `object_id`: attempted MoQ location. `source_dts_ticks`, `source_duration_ticks`, `source_timescale`: input MP4 timing. `payload_bytes`: sample size. `keyframe`: input sync flag. `accepted`: insertion result. |
| `subscription` | Receiving MoQ node, upon sending a subscription request, processing acceptance, or removing the subscription. `state`: `requested`, `accepted`, or `ended`. `request_id`: MoQT request ID, or `null` at end if unassigned. On acceptance only: `track_alias` and the resolved `start_group_id`, `start_object_id` (defaults to `(0, 0)` when no start resolves). |
| `track_alias` | MoQ connection processing, on first observation of a track/alias/direction mapping for that connection. `local_cid`: local QUIC connection ID. `track_alias`: numeric MoQT alias. `direction`: `tx` for outgoing objects, `rx` for subscriptions. |
| `cache_ready` | Receiving MoQ node, on transition to a complete cached object after a payload read or on receipt of a datagram or zero-payload object. `group_id`, `object_id`: completed location. This is separate from header parsing and packet receipt. |
| `cache_rejected` | Receiving MoQ node, when object header or datagram insertion fails. `group_id`, `object_id`: attempted location. `reason`: `CacheFull` (no room) or `Mismatch` (conflicting object information at that location). |
| `line_ingested` | Producer, after attempting to admit a line to the local track. Records `group_id`, `object_id`, admission (`accepted`), and `monotonic_us`. |
| `datagram_send` | Sender, after submitting an object datagram to the transport or getting a send error. Records `group_id`, `object_id`, `outcome`, any error `reason`, and `monotonic_us`. Submission is not confirmation of wire transmission. |
| `datagram_received` | Receiver, on reading an MoQ object datagram, before cache insertion. Records `group_id`, `object_id`, and `monotonic_us`. An older reordered object can be visible here even when it never reaches the output FIFO. |
| `output_staged`, `fifo_written` | Client MoQ writer, after building a fragment or after finishing its FIFO write. Both carry `group_id`, `object_id`, `fragment_seq`, `payload_byte_offset`, `output_dts`, `output_timescale`, and `declared_duration_ticks` as defined in [frames.csv](#framescsv). |
| `buffer` | Client MoQ writer's `moq_output` snapshot. Adds `stage`, `reason`, `ready_count`, `pacing_backlog_objects`, and `pacing_factor` as defined in [buffers.csv](#bufferscsv). Pacing fields are `null` when unused. |

## `client/player.jsonl`

One record per player event. The player runs its scheduler on the monotonic
clock and maps timestamps to Unix microseconds using a wall-clock offset
sampled at process start.

| `event` | Fields and measurement point |
| --- | --- |
| `measurement` | Logged at playback startup, once per run. `start_us`, `end_us`: scheduled measurement bounds; `duration_us`: configured window length. `profile`: `fixed`, `low-latency`, or `live`; `target_us`: configured startup depth (also the lag target for `low-latency`). No `track` or `observed_us` on this event. |
| `buffer` | Snapshot of the decoded queue. `track`, `observed_us`, `stage`, `reason`, `ready_count`, `playhead_us`, `contiguous_ready_us`, `startup_target_us`, `playback_rate_pct`, `estimated_live_lag_us` (when applicable), and `underrun` are defined in [buffers.csv](#bufferscsv). |
| `playout` | One record per frame removed from the decoded queue. `track`; `observed_us`: time of the present/drop decision. `payload_byte_offset`: demuxed packet position carried through decode. `decoded_ready_us`, `playout_due_us`, `media_pts_us`, and `duration_us` are defined in [frames.csv](#framescsv). `outcome`: `played`, `late_drop`, or `catchup_drop`. `played_us` is present only for `played` and equals the decision timestamp. With `--probe-marker`, valid decoded markers add `frame_id` and `probe_id`; valid played markers also carry `played_mono_us`. |

## Synthetic gaming artifacts

- `client/probes.jsonl`: `probe_id`, its zero-based `group_id`, and
  `generated_mono_us`, sampled just before submitting the ID to the local FIFO.
- `server/render.jsonl`: `frame_id`, latest applied `probe_id` (zero before any
  input), `rendered_mono_us` sampled after drawing the marker and before writing
  the frame, and `missed_ticks` since the previous rendered frame.

### `probes.csv`

`summary.py` writes one row per generated probe when `client/probes.jsonl`
exists. It joins application events on `game--input` by group and object
location, and render/playout by exact probe ID. A played marker must match
both `frame_id` and `probe_id` in a render record. The earliest event by
monotonic timestamp is selected at each stage; distributed submission/receive
elapsed times use app wall-clock timestamps. Missing evidence stays blank.

| Field | Measurement |
| --- | --- |
| `probe_id`, `group_id`, `object_id` | Generated ID and its MoQ location; object ID is always zero. |
| `generated_mono_us` | Probe generation time before writing to the local FIFO. |
| `ingested_mono_us`, `admitted` | First local line-ingest time and cache admission result. |
| `send_outcome`, `send_mono_us` | First successful submission and its time, or first dropped send if no submission exists. |
| `received`, `first_received_mono_us` | Whether a server datagram-receive event exists, and the time of its first occurrence. Receipt precedes cache insertion. |
| `generation_to_first_receive_us`, `submission_to_first_receive_us` | Elapsed time to first receipt from generation and successful submission, respectively. Cloud runs omit generation-to-receive because the generator has no wall-clock timestamp; cloud submission-to-receive uses `observed_us` whenever timestamps are available and ordered. |
| `send_observed_us`, `first_received_observed_us` | Cloud-only app wall-clock timestamps used for submission-to-receive timing. |
| `received_on_time` | Whether submission-to-receipt is at most 50,000 µs; blank if that elapsed time is unavailable. |
| `first_rendered_frame_id`, `first_rendered_mono_us` | First rendered frame carrying the probe ID and its render time. |
| `first_played_frame_id`, `first_played_mono_us` | First headlessly played frame carrying the probe ID with a matching render record, and its player monotonic time. |
| `play_latency_us` | Generation to first matched headless play, blank if timestamps are missing or out of order; not input-to-photon latency. |

### `summary.json`: `gaming`

This object is present when `client/probes.jsonl` exists; the summary also
requires the client and server app logs and `server/render.jsonl`.

| Field | Measurement |
| --- | --- |
| `generated`, `admitted`, `submitted`, `received` | Counts of generated probes, successful local admissions, successful datagram submissions, and probes with a server receive event. |
| `on_time_deadline_us` | Submission-to-receipt deadline, 50,000 µs. |
| `received_on_time`, `received_late`, `received_timing_unknown` | Received probes with submission-to-receipt time at or below the deadline, above it, or unavailable, respectively. |
| `submitted_on_time_fraction` | Confirmed on-time receipts divided by all submitted probes; `null` if none were submitted. Unknown receipt timing is not counted as on time. |
| `local_unsent`, `submitted_not_received_by_run_end` | Probes neither submitted nor received, and submitted probes without a recorded receipt, respectively. No recorded arrival does not prove a specific datagram was lost on the wire. |
| `rendered`, `received_not_rendered`, `played`, `rendered_not_played` | Counts of probes with a render time, received without a render time, matched to a played frame, and rendered without a matched played frame. A probe can be superseded before rendering or its frames may not be played. |
| `renderer_missed_ticks` | Sum of `missed_ticks` across render records. |
| `played_markers.matched`, `played_markers.invalid`, `played_markers.unmatched` | Played frame counts with a marker matching a render pair, missing or non-integer marker IDs, and integer IDs without a matching render pair. |
| `generation_to_first_receive_us`, `submission_to_first_receive_us`, `generation_to_first_play_us` | Distributions of available nonnegative per-probe elapsed times. Cloud summaries omit generation-to-receive without a generation wall timestamp; generation-to-play uses client monotonic time. |

## Qlogs

`<node>/qlog/*.sqlog.zst` (or `*.qlog.zst`) preserve the raw per-connection
qlog stream with lossless zstd compression. The exporter also accepts
uncompressed inputs and streams decompression without extracting files.
The raw files use sequential qlog records, not plain JSONL.

| Record or field | Measurement |
| --- | --- |
| `file_schema`, `serialization_format`, `title`, `description`, `trace` | Qlog header identifies the format and trace; `trace.vantage_point` gives the connection role, and `trace.event_schemas` identifies the protocol schemas. |
| `trace.common_fields.reference_time` | Clock reference; the exporter uses `wall_clock_time` as the UTC anchor for relative event times. |
| `time`, `name`, `data` | Event time in milliseconds relative to the reference, event name, and protocol-specific data. QUIC packet and recovery events are used directly for the connection summary. |
| `moq_cli:connection_ids` | Logged once after QUIC establishment. `data.scid` and `data.peer_scid` are the local and peer connection IDs used to match reciprocal traces. |
| `moqt:subgroup_header_created`, `moqt:subgroup_header_parsed` | Sender logs after queuing the header to the QUIC stream; receiver logs after parsing it. `data` has `stream_id`, `track_alias`, `group_id`, `subgroup_id` (nullable if implicit), and `publisher_priority` (optional wire priority). |
| `moqt:subgroup_object_created`, `moqt:subgroup_object_parsed` | Sender logs after queuing the object header, receiver after parsing it; neither measures payload completion. `data` has `stream_id`, `object_id`, `object_payload_length`, `object_status`, `extension_headers_length` (encoded property bytes), and `extension_headers` (entries with `header_type` and either integer `header_value` or `header_length` and hex `payload.data`). Parsed records also give `group_id` and `subgroup_id`. |
| `moqt:subgroup_object_received` | Receiver logs after reading the last payload bytes from the stream into MoQT, before application cache completion. `data` has `stream_id`, `group_id`, `subgroup_id`, and `object_id`. |

## Run metadata

| Artifact or field | Meaning |
| --- | --- |
| `run.json`: `experiment`, `timestamp` | NixNet's Nix store path for the run and its launch timestamp. |
| `run.json`: `host.hostname`, `host.kernel`, `host.kernel_full`, `host.arch`, `host.load_avg` | Host name, kernel release and fuller `uname` description, architecture, and 1-, 5-, and 15-minute load averages at launch. |
| `run.json`: `host.cpu.model`, `host.cpu.cores`, `host.cpu.governor`, `host.cpu.freq_khz`, `host.cpu.turbo_disabled` | Host CPU model, available logical CPU count, CPU 0 frequency governor and instantaneous frequency, and the Intel P-state no-turbo flag when available. |
| `run.json`: `host.mem.total_mb`, `host.mem.transparent_hugepages` | Host memory in MiB and the active transparent huge pages mode at launch. |
| `run.json`: `host.sysctl` | Host network sysctl snapshot, not per-node network configuration or packet measurements. |
| `client/player-args` | NUL-delimited CLI arguments forwarded by the launcher, present only when player arguments were supplied. |
| `topology.json` | Expected MoQ connections, their underlying physical links, and whether the nodes share a clock. Cloud runs include before/after clock samples per host, `clock_sync.max_pair_error_us`, and `clock_sync.node_error_us` for every measurement node; each node value is the maximum sample error or `null` when unavailable or unhealthy. The controller warns once for missing node values and for each distinct connection or server–client endpoint pair whose error sum exceeds the limit. These warnings do not gate wall-clock timing. Metadata comes from the NixNet configuration and clock samples, not measured link statistics. |

Some NixNet versions can emit invalid JSON in `run.json` for sysctl values such
as bare `00`. The measurement exporter and summary do not read this file.

### Path sweep

The [gaming path sweep](README.md#gaming-path-sweep) stores campaign metadata
in `sweep.json` and one `trial.json` per attempt. The manifest lists the planned
pairs, intended repetitions, and pinned builds. `cell_id` and `repetition`
identify a pair; `mode` identifies one side. Each attempt has its own `build_id`
and status so a retry does not erase the original outcome.

`rtt_ms` is the total added round-trip delay, `d1_pct` is the share of that RTT
on the subscriber-side link, and `p1_basis_points` and `p2_basis_points` express
per-direction loss probabilities (`10` means 0.1%). An attempt's
`artifacts/netem.json` is the qdisc readback at setup, keyed by node and
interface in the endpoint records. It describes installed shaping settings;
it does not estimate the packet loss observed during the measurement.
