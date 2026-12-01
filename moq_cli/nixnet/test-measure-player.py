#!/usr/bin/env python3
"""Run with: python3 test-measure-player.py /path/to/measure-player."""
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True)


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    video = root / "video.mp4"
    run("ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
        "testsrc2=size=160x90:rate=25", "-t", "12", "-c:v", "libx264",
        "-preset", "ultrafast", "-g", "20", "-bf", "0", "-threads", "1",
        "-video_track_timescale", "1000000", "-movflags",
        "empty_moov+default_base_moof+frag_every_frame", "-flush_packets", "1", str(video))
    probe = json.loads(run("ffprobe", "-v", "error", "-show_packets",
                           "-show_entries", "packet=pos,flags", "-of", "json",
                           str(video)).stdout)
    offsets = {int(packet["pos"]) for packet in probe["packets"]}
    assert [i for i, packet in enumerate(probe["packets"]) if "K" in packet["flags"]] == list(range(0, 300, 20))
    vf, log = root / "video.fifo", root / "player.jsonl"
    os.mkfifo(vf)
    start = time.monotonic()
    player = subprocess.Popen([sys.argv[1], str(vf), str(log)])
    writer = subprocess.Popen(["sh", "-c", 'exec 3>"$2"; cat "$1" >&3; exec sleep 5',
                               "sh", str(video), str(vf)], stderr=subprocess.DEVNULL)
    try:
        assert player.wait(timeout=10) == 0
    finally:
        if player.poll() is None:
            player.kill()
            player.wait(timeout=3)
        if writer.poll() is None:
            writer.terminate()
        writer.wait(timeout=3)
    elapsed = time.monotonic() - start
    assert 2 <= elapsed < 10, elapsed
    events = [json.loads(line) for line in log.read_text().splitlines()]
    measurement = next(e for e in events if e["event"] == "measurement")
    assert measurement["end_us"] - measurement["start_us"] == measurement["duration_us"] == 2000000
    assert (measurement["profile"], measurement["target_us"]) == ("fixed", 500000)
    assert {e["track"] for e in events if "track" in e} == {"tos--video"}
    played = [e for e in events if e["event"] == "playout" and e["outcome"] == "played"]
    assert len(played) > 10, len(played)
    assert all(e["payload_byte_offset"] in offsets for e in played)
    assert all(e["decoded_ready_us"] <= e["played_us"] for e in played)
    buffers = [e for e in events if e["event"] == "buffer"]
    assert any(e["reason"] == "startup" and e["contiguous_ready_us"] >= 500000 for e in buffers)
    assert not any(e["underrun"] for e in buffers)
    print(f"FIFO playback and ffprobe packet offsets verified in {elapsed:.2f}s")
    # Shift decode timestamps without changing sample durations.
    data = video.read_bytes()
    timestamps, fragments = [], []
    pos = 0
    while pos < len(data):
        size, tag = struct.unpack_from(">I4s", data, pos)
        assert size >= 8
        if tag == b"moof":
            fragments.append(pos)
            tfdt = data.index(b"tfdt", pos, pos + size)
            assert data[tfdt + 4] == 1
            timestamps.append(tfdt + 8)
        pos += size
    assert len(timestamps) == len(offsets) == 300

    def write_gap(path, after, gap_us):
        modified = bytearray(data)
        for offset in timestamps[after:]:
            timestamp, = struct.unpack_from(">Q", data, offset)
            struct.pack_into(">Q", modified, offset, timestamp + gap_us)
        path.write_bytes(modified)

    paced = root / "paced.mp4"
    write_gap(paced, 7, 2085)
    run(sys.argv[1], str(paced), str(log), "1")
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert any(e.get("reason") == "startup" for e in events)
    assert not any(e.get("underrun") for e in events)
    print("Per-frame fragments and startup across a small pacing gap verified")
    gap = root / "gap.mp4"
    write_gap(gap, 7, 500000)
    blocked = subprocess.run([sys.argv[1], str(gap), str(log)], capture_output=True, text=True, timeout=3)
    assert blocked.returncode == 1 and "startup buffer filled" in blocked.stderr, blocked
    write_gap(gap, 25, 500000)
    run(sys.argv[1], str(gap), str(log))
    events = [json.loads(line) for line in log.read_text().splitlines()]
    video_buffers = [e for e in events if e["event"] == "buffer" and
                     e["track"] == "tos--video"]
    underrun = next(e for e in video_buffers if e["reason"] == "underrun")
    recovered = next(e for e in video_buffers if e["reason"] == "recovered")
    assert 300000 < recovered["playhead_us"] - underrun["playhead_us"] < 600000
    print("Timestamp gap produced a bounded underrun and recovery")
    start = time.monotonic()
    run(sys.argv[1], str(video), str(log), "1")
    elapsed = time.monotonic() - start
    events = [json.loads(line) for line in log.read_text().splitlines()]
    measurement = next(e for e in events if e["event"] == "measurement")
    assert measurement["end_us"] - measurement["start_us"] == measurement["duration_us"] == 1000000
    assert 1 <= elapsed < 4, elapsed
    for invalid in ("0", "-1", "3601", "1.5", "", "2s", "999999999999999999999"):
        result = subprocess.run([sys.argv[1], str(video), str(log), invalid],
                                capture_output=True, text=True, timeout=3)
        assert result.returncode == 2, (invalid, result)
        assert "DURATION_SECONDS must be" in result.stderr
    print("Custom duration and invalid duration arguments verified")

    def replay(options, data, bursts, seconds):
        with subprocess.Popen([sys.argv[1], *options, str(vf), str(log), str(seconds)],
                              stderr=subprocess.PIPE, text=True) as player:
            try:
                with vf.open("wb") as sink:
                    for start, end, pause in bursts:
                        sink.write(data[start:end])
                        sink.flush()
                        if pause:
                            time.sleep(pause)
                    assert player.wait(timeout=5) == 0, player.stderr.read()
            finally:
                if player.poll() is None:
                    player.kill()
        return [json.loads(line) for line in log.read_text().splitlines()]

    write_gap(gap, 25, 2_400_000)
    low_latency = replay(["--profile", "low-latency", "--target-ms", "360"], gap.read_bytes(),
                         [(0, fragments[25], 1.05), (fragments[25], fragments[100], 0)], 2)
    measurement = next(e for e in low_latency if e["event"] == "measurement")
    assert (measurement["profile"], measurement["target_us"]) == ("low-latency", 360000)
    buffers = [e for e in low_latency if e["event"] == "buffer"]
    assert {e["playback_rate_pct"] for e in buffers} == {100, 103}
    assert all(e["contiguous_ready_us"] >= 360000 for e in buffers
               if e["reason"] == "rate_change" and e["playback_rate_pct"] == 103)
    assert any(e["reason"] == "underrun" and e["playback_rate_pct"] == 100 for e in buffers)
    assert any(e.get("outcome") == "catchup_drop" for e in low_latency)
    played = [e for e in low_latency if e.get("outcome") == "played"]
    assert any(e["media_pts_us"] >= 3_400_000 for e in played)
    assert any(b["media_pts_us"] - a["media_pts_us"] == 40000 and
               38000 < b["playout_due_us"] - a["playout_due_us"] < 39500
               for a, b in zip(played, played[1:]))
    default_target = replay(["--profile", "low-latency"], data, [(0, fragments[30], 0)], 1)
    assert next(e for e in default_target if e["event"] == "measurement")["target_us"] == 500000

    live = replay(["--profile", "live"], data,
                  [(0, fragments[1], .25), (fragments[1], fragments[48], 0)], 1)
    measurement = next(e for e in live if e["event"] == "measurement")
    assert (measurement["profile"], measurement["target_us"]) == ("live", 0)
    startup = next(e for e in live if e.get("reason") == "startup")
    assert startup["ready_count"] == 1 and startup["startup_target_us"] == 0
    playout = [e for e in live if e["event"] == "playout"]
    played = [e for e in playout if e["outcome"] == "played"]
    assert played[0]["media_pts_us"] == 0 and played[-1]["media_pts_us"] == 47 * 40000
    assert any(e["outcome"] == "catchup_drop" for e in playout)
    assert {e["payload_byte_offset"] for e in playout} <= offsets
    assert all(b["played_us"] - a["played_us"] >= 40000 for a, b in zip(played, played[1:]))
    assert any(e.get("reason") == "underrun" for e in live)
    for options in (["--profile", "vod"], ["--target-ms", "500"],
                    ["--profile", "live-sports"], ["--profile", "cloud-gaming"],
                    ["--profile", "live", "--target-ms", "500"],
                    ["--profile", "low-latency", "--target-ms", "2000"]):
        result = subprocess.run([sys.argv[1], *options, str(video), str(log)],
                                capture_output=True, timeout=3)
        assert result.returncode == 2, (options, result)
    print("Low-latency speed-up and catch-up, live burst/stall recovery, and profile CLI verified")
