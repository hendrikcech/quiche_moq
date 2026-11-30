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
    timestamps = []
    pos = 0
    while pos < len(data):
        size, tag = struct.unpack_from(">I4s", data, pos)
        assert size >= 8
        if tag == b"moof":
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
