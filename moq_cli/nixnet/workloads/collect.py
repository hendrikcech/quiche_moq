#!/usr/bin/env python3
"""Timestamp FFmpeg packet-stat lines as they arrive, without buffering them."""
import argparse
import json
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor


def main():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--track", default="tos--video")
    parser.add_argument("output")
    parser.add_argument("encoder")
    parser.add_argument("mux")
    args = parser.parse_args()
    with open(args.output, "w", buffering=1) as out:
        lock = threading.Lock()

        def collect(path, stage):
            with open(path) as source:
                for line in source:
                    observed_us = time.time_ns() // 1000
                    seq, tb, pts, dts, size, key = line.split()
                    if key not in ("K", "N"):
                        raise ValueError(f"invalid packet keyframe marker: {key}")
                    num, den = map(int, tb.split("/"))
                    record = dict(track=args.track, stage=stage, observed_us=observed_us,
                                  seq=int(seq), timebase_num=num, timebase_den=den,
                                  pts=int(pts), dts=int(dts), payload_bytes=int(size), keyframe=key == "K")
                    with lock:
                        out.write(json.dumps(record, separators=(",", ":")) + "\n")

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(collect, args.encoder, "enc_post"),
                       pool.submit(collect, args.mux, "mux_pre")]
            for future in futures:
                future.result()


if __name__ == "__main__":
    main()
