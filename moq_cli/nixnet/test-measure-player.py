#!/usr/bin/env python3
"""Run with: python3 test-measure-player.py /path/to/measure-player."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True)


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    video, audio = root / "video.mp4", root / "audio.mp4"
    run("ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
        "testsrc2=size=160x90:rate=25", "-t", "4", "-c:v", "libx264",
        "-preset", "ultrafast", "-g", "25", "-threads", "1", "-movflags",
        "empty_moov+default_base_moof+frag_keyframe", str(video))
    run("ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
        "sine=frequency=440", "-t", "4", "-c:a", "aac", "-movflags",
        "empty_moov+default_base_moof", "-frag_duration", "1000000", str(audio))
    offsets = {}
    for track, path in (("tos--video", video), ("tos--audio", audio)):
        probe = json.loads(run("ffprobe", "-v", "error", "-show_packets",
                               "-show_entries", "packet=pos", "-of", "json",
                               str(path)).stdout)
        offsets[track] = {int(packet["pos"]) for packet in probe["packets"]}
    vf, af, log = root / "video.fifo", root / "audio.fifo", root / "player.jsonl"
    os.mkfifo(vf)
    os.mkfifo(af)
    start = time.monotonic()
    player = subprocess.Popen([sys.argv[1], str(vf), str(af), str(log)])
    writers = [subprocess.Popen(["sh", "-c",
                                 'exec 3>"$2"; cat "$1" >&3; sleep 5',
                                 "sh", str(src), str(dst)],
                                stderr=subprocess.DEVNULL)
               for src, dst in ((video, vf), (audio, af))]
    try:
        assert player.wait(timeout=10) == 0
    finally:
        player.kill() if player.poll() is None else None
        for writer in writers:
            writer.terminate() if writer.poll() is None else None
            writer.wait(timeout=3)
    elapsed = time.monotonic() - start
    assert 2 <= elapsed < 10, elapsed
    events = [json.loads(line) for line in log.read_text().splitlines()]
    measurement = next(e for e in events if e["event"] == "measurement")
    assert measurement["end_us"] - measurement["start_us"] == measurement["duration_us"] == 2000000
    for track in offsets:
        played = [e for e in events if e["event"] == "playout" and
                  e["track"] == track and e["outcome"] == "played"]
        assert len(played) > 10, (track, len(played))
        assert all(e["payload_byte_offset"] in offsets[track] for e in played)
        assert all(e["decoded_ready_us"] <= e["played_us"] for e in played)
        buffers = [e for e in events if e["event"] == "buffer" and e["track"] == track]
        assert any(e["reason"] == "startup" and e["contiguous_ready_us"] >= 500000
                   for e in buffers)
        assert not any(e["underrun"] for e in buffers), track
    print(f"FIFO playback and ffprobe packet offsets verified in {elapsed:.2f}s")
    gap = root / "gap.mp4"
    run("ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
        "testsrc2=size=160x90:rate=25", "-t", "4", "-vf",
        r"setpts=PTS+if(gte(T\,1)\,0.5/TB\,0)", "-fps_mode", "passthrough",
        "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-threads",
        "1", "-movflags", "empty_moov+default_base_moof+frag_keyframe", str(gap))
    run(sys.argv[1], str(gap), str(audio), str(log))
    events = [json.loads(line) for line in log.read_text().splitlines()]
    video_buffers = [e for e in events if e["event"] == "buffer" and
                     e["track"] == "tos--video"]
    underrun = next(e for e in video_buffers if e["reason"] == "underrun")
    recovered = next(e for e in video_buffers if e["reason"] == "recovered")
    assert 300000 < recovered["playhead_us"] - underrun["playhead_us"] < 600000
    print("Timestamp gap produced a bounded underrun and recovery")
    start = time.monotonic()
    run(sys.argv[1], str(video), str(audio), str(log), "1")
    elapsed = time.monotonic() - start
    events = [json.loads(line) for line in log.read_text().splitlines()]
    measurement = next(e for e in events if e["event"] == "measurement")
    assert measurement["end_us"] - measurement["start_us"] == measurement["duration_us"] == 1000000
    assert 1 <= elapsed < 4, elapsed
    for invalid in ("0", "-1", "3601", "1.5", "", "2s", "999999999999999999999"):
        result = subprocess.run([sys.argv[1], str(video), str(audio), str(log), invalid],
                                capture_output=True, text=True, timeout=3)
        assert result.returncode == 2, (invalid, result)
        assert "DURATION_SECONDS must be" in result.stderr
    print("Custom duration and invalid duration arguments verified")
