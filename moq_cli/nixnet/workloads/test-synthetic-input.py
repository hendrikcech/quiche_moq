#!/usr/bin/env python3
"""Run with: python3 test-synthetic-input.py."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from itertools import groupby
from pathlib import Path


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def until(path, ready):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        events = rows(path)
        if ready(events):
            return events
        time.sleep(.005)
    raise AssertionError(path)


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
    proc.wait(timeout=3)


cmd = [sys.executable, str(Path(__file__).with_name("synthetic-input.py"))]
with tempfile.TemporaryDirectory() as tmp:
    fifo, log, raw = (Path(tmp) / name for name in ("input.fifo", "events.jsonl", "frames.gray"))
    stop_file = Path(tmp) / "render.stop"
    os.mkfifo(fifo)
    with raw.open("wb") as out:
        renderer = subprocess.Popen([*cmd, "render", fifo, log, "--stop-file", stop_file], stdout=out)
        try:
            until(log, lambda events: len(events) >= 2)
            with fifo.open("wb", buffering=0) as writer:
                writer.write(b"3\n1")
                until(log, lambda events: any(e["probe_id"] == 3 for e in events))
                renderer.send_signal(signal.SIGSTOP)
                try:
                    assert os.WIFSTOPPED(os.waitpid(renderer.pid, os.WUNTRACED)[1])
                    time.sleep(.13)
                    writer.write(b"2\n11\n9\n0\nbogus\n4294967296\n")
                finally:
                    renderer.send_signal(signal.SIGCONT)
                events = until(log, lambda e: any(r["probe_id"] == 12 for r in e))
                n = len(events)
                writer.write(b"12\n6\n")
                events = until(log, lambda e: len(e) >= n + 4)
                assert [probe_id for probe_id, _ in groupby(e["probe_id"] for e in events)] == [0, 3, 12]
                assert all(e["probe_id"] == 12 for e in events[n:])
                assert [e["frame_id"] for e in events] == list(range(1, len(events) + 1))
                resumed = next(i for i, e in enumerate(events) if e["missed_ticks"] >= 4)
                assert events[resumed + 1]["rendered_mono_us"] - events[resumed]["rendered_mono_us"] >= 8_000
            stop_file.touch()
            assert renderer.wait(timeout=3) == 0
            assert raw.stat().st_size == len(rows(log)) * 1280 * 720
        finally:
            stop(renderer)

    log.unlink()
    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    generator = subprocess.Popen([*cmd, "probe", fifo, log, "--duration", ".6"])
    try:
        assert generator.wait(timeout=3) == 0
        events = rows(log)
        assert 3 <= len(events) <= 7
        assert os.read(fd, 4096).splitlines() == [str(i).encode() for i in range(1, len(events) + 1)]
        for i, e in enumerate(events):
            assert (e["probe_id"], e["group_id"]) == (i + 1, i)
        assert all(b["generated_mono_us"] - a["generated_mono_us"] >= 80_000
                   for a, b in zip(events, events[1:]))
        assert os.read(fd, 1) == b""
    finally:
        os.close(fd)
        stop(generator)

    log.unlink()
    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    generator = subprocess.Popen([*cmd, "probe", fifo, log], stderr=subprocess.PIPE, text=True)
    try:
        until(log, lambda events: len(events) >= 1)
    finally:
        os.close(fd)
    try:
        _, error = generator.communicate(timeout=3)
        assert generator.returncode == 1 and "Broken pipe" in error, error
        assert rows(log)[-1]["probe_id"] == rows(log)[-1]["group_id"] + 1
    finally:
        stop(generator)

print("Renderer FIFO buffering, persistent IDs, cadence recovery, clean stop and finite probe lifetime verified")
