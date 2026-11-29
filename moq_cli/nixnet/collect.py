#!/usr/bin/env python3
"""Timestamp FFmpeg packet-stat lines as they arrive, without buffering them."""
import json
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor


def main():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    output, *fifos = sys.argv[1:]
    if len(fifos) != 4:
        raise ValueError("expected four stats FIFOs")
    with open(output, "w", buffering=1) as out:
        lock = threading.Lock()

        def collect(path, track, stage):
            with open(path) as source:
                for line in source:
                    observed_us = time.time_ns() // 1000
                    seq, tb, pts, dts, size, key = line.split()
                    if key not in ("K", "N"):
                        raise ValueError(f"invalid packet keyframe marker: {key}")
                    num, den = map(int, tb.split("/"))
                    record = dict(track=track, stage=stage, observed_us=observed_us,
                                  seq=int(seq), timebase_num=num, timebase_den=den,
                                  pts=int(pts), dts=int(dts), payload_bytes=int(size), keyframe=key == "K")
                    with lock:
                        out.write(json.dumps(record, separators=(",", ":")) + "\n")

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(collect, path, track, stage)
                       for path, track, stage in zip(
                           fifos, ("tos--video", "tos--video", "tos--audio", "tos--audio"),
                           ("enc_post", "mux_pre", "enc_post", "mux_pre"))]
            for future in futures:
                future.result()


if __name__ == "__main__":
    main()
