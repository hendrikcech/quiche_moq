#!/usr/bin/env python3
"""Generate paced gray video on stdout or drive its probe input FIFO."""
import argparse
import json
import os
import random
import stat
import struct
import sys
import time
import zlib
from pathlib import Path

WIDTH, HEIGHT = 1280, 720
FRAME_NS = 16_666_667
TILE = 16
COLUMNS, ROWS = 16, 8
MAX_ID = 2**32 - 1
MAGIC = b"MOQ1"


def noise_frames():
    rng = random.Random(9217)
    # shortcut: cycle 16 noise fields, expand if the experiment needs nonrepeating noise.
    frames = [bytearray(rng.randbytes(WIDTH * HEIGHT)) for _ in range(16)]
    clean = b"\x10" * ((COLUMNS + 2) * TILE)
    for frame in frames:
        for y in range((ROWS + 2) * TILE):
            frame[y * WIDTH:y * WIDTH + len(clean)] = clean
    return frames


def draw_marker(frame, frame_id, probe_id):
    # Keep in sync with probe_marker() in measure-player.c.
    payload = struct.pack(">4sII", MAGIC, frame_id, probe_id)
    bits = int.from_bytes(payload + struct.pack(">I", zlib.crc32(payload)), "big")
    tiles = (b"\x10" * TILE, b"\xeb" * TILE)
    for row in range(ROWS):
        line = b"".join(tiles[(bits >> bit) & 1]
                        for bit in range(127 - row * COLUMNS, 127 - (row + 1) * COLUMNS, -1))
        for y in range((row + 1) * TILE, (row + 2) * TILE):
            left = y * WIDTH + TILE
            frame[left:left + len(line)] = line


def open_fifo(path, flags, mode):
    fd = os.open(path, flags | os.O_NONBLOCK)
    if not stat.S_ISFIFO(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"{path}: expected a FIFO")
    return os.fdopen(fd, mode, buffering=0)


def latest_probe(fd, partial, last_probe):
    latest = last_probe
    while True:
        try:
            data = os.read(fd, 4096)
        except BlockingIOError:
            break
        if not data:
            break
        *lines, partial = (partial + data).split(b"\n")
        for line in lines:
            if len(line) <= 10 and line.isdigit():
                value = int(line)
                if latest < value <= MAX_ID:
                    latest = value
        if len(partial) > 10:
            partial = b"!"  # Reject the rest of this overlong line, through its newline.
    return latest, partial


def sleep_until(deadline):
    remaining = deadline - time.monotonic_ns()
    if remaining > 0:
        time.sleep(remaining / 1e9)


def write_event(log, **event):
    print(json.dumps(event, separators=(",", ":")), file=log)


def render(path, log_path, stop_file):
    with open_fifo(path, os.O_RDONLY, "rb") as fifo, open(log_path, "w", buffering=1) as log:
        frames = noise_frames()
        frame_id = probe_id = 0
        partial = b""
        deadline = time.monotonic_ns()
        while stop_file is None or not stop_file.exists():
            sleep_until(deadline)
            now = time.monotonic_ns()
            missed = (now - deadline) // FRAME_NS
            if now - deadline >= FRAME_NS // 2:
                # Restart cadence after a stall rather than sending catch-up frames.
                deadline = now
            probe_id, partial = latest_probe(fifo.fileno(), partial, probe_id)
            frame_id += 1
            frame = frames[(frame_id - 1) % len(frames)]
            draw_marker(frame, frame_id, probe_id)
            rendered = time.monotonic_ns() // 1000
            sys.stdout.buffer.write(frame)
            deadline += FRAME_NS
            sent = time.monotonic_ns()
            if sent >= deadline:
                missed += (sent - deadline) // FRAME_NS + 1
                deadline = sent + FRAME_NS
            write_event(log, frame_id=frame_id, probe_id=probe_id,
                        rendered_mono_us=rendered, missed_ticks=missed)


def probe(path, log_path, duration):
    with open_fifo(path, os.O_WRONLY, "wb") as fifo, open(log_path, "w", buffering=1) as log:
        rng = random.Random(3281)
        end = time.monotonic_ns() + int(duration * 1e9) if duration is not None else None
        for probe_id in range(1, MAX_ID + 1):
            deadline = time.monotonic_ns() + rng.randint(80_000_000, 120_000_000)
            if end is not None and deadline >= end:
                sleep_until(end)
                break
            sleep_until(deadline)
            generated = time.monotonic_ns()
            if end is not None and generated >= end:
                break
            data = f"{probe_id}\n".encode("ascii")
            if os.write(fifo.fileno(), data) != len(data):
                raise OSError(f"{path}: short probe write")
            write_event(log, probe_id=probe_id, group_id=probe_id - 1,
                        generated_mono_us=generated // 1000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    renderer = commands.add_parser("render")
    renderer.add_argument("input_fifo")
    renderer.add_argument("render_jsonl")
    renderer.add_argument("--stop-file", type=Path, help="stop between frames when this file appears")
    generator = commands.add_parser("probe")
    generator.add_argument("output_fifo")
    generator.add_argument("probes_jsonl")
    generator.add_argument("--duration", type=float, metavar="SECONDS",
                           help="exit after this time; keep a separate FIFO writer open to delay EOF")
    args = parser.parse_args()
    try:
        if args.command == "render":
            render(args.input_fifo, args.render_jsonl, args.stop_file)
        else:
            if args.duration is not None and not 0 < args.duration <= 3600:
                generator.error("--duration must be greater than zero and at most 3600 seconds")
            probe(args.output_fifo, args.probes_jsonl, args.duration)
    except OSError as err:
        parser.exit(1, f"{args.command}: {err}\n")


if __name__ == "__main__":
    main()
