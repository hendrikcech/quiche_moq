# Two-path MPQUIC smoke test

From the repository root on Linux with network namespace support, point Nix at
a checkout of the **noq scheduler fork** (with the MinRTT and BLEST APIs):

```sh
noq_src="git+file:$(realpath ../noq)"
nix run ./moq_cli/nixnet#mpquic-min-rtt --override-input moq/noq-src "$noq_src"
nix run ./moq_cli/nixnet#mpquic-blest --override-input moq/noq-src "$noq_src"
```

Only the subscriber and relay use the multipath-enabled binary. The publisher
runs standard noq, so the relay-to-publisher hop remains single-path.

- Primary subscriber-to-relay link: `1.0.0.1` to `1.0.0.2`, 5 ms netem delay per direction.
- Additional subscriber-to-relay link: `3.0.0.1:4443` to `3.0.0.2:443`, 25 ms per direction.
- Relay-to-publisher link: `2.0.0.1` to `2.0.0.2`, 5 ms per direction.

The run fails unless FFmpeg decodes both tracks and the subscriber logs the
requested scheduler and successful validation of the second path. That proves
path establishment, not that both paths carried media or that one scheduler
outperformed the other. The MPQUIC runs log to the terminal and do not write to
`out/`. The default, `#noq`, and `#noq-local` runs do not enable multipath.

## Quiche measurement

Run `nix run ./moq_cli/nixnet#measure` from the repository root. This uses the
same three-node topology as the default smoke test and stores each run in a
new `moq-measure-00`, `moq-measure-01`, etc. directory. NixNet refuses to
overwrite a nonempty explicitly selected run directory. It waits for the
clocked audio/video player, stops the nodes, and then runs the pinned Python
standard-library exporter. A failing player or exporter fails the run; keep
the directory for diagnosis.

Each node has its own `app.jsonl` and `qlog/`; the client also has
`player.jsonl`, and the server has `source.jsonl`, timestamped when the four
FFmpeg encoder/mux stats FIFOs are read. Qlogs are retained unmodified.
`transport.csv` keeps the qlog-relative milliseconds as `qlog_time` and
converts them to Unix microseconds using the qlog header's UTC wall-clock
reference; without that reference `observed_us` is blank. `frames.csv` contains
source encoder packets, including packets that could not be joined or played;
`transport.csv` contains qlog MoQT records and separate application cache
events, with peers matched only by reciprocal connection IDs; `buffers.csv`
contains application and player buffer events. Relay nodes are discovered
from the run directory. Absolute timestamp fields ending in `_us` are Unix
microseconds; media offsets, durations, intervals, latency and jitter are
microsecond values, not Unix timestamps.

Source-to-ingest joins require matching payload sizes and a uniquely supported
constant DTS shift (to account for MP4/AAC priming). Output-to-playout joins
require an exact payload offset and unambiguous events. Missing and ambiguous
joins remain blank and their `status` identifies the missing or ambiguous
stage. An accepted subscription's explicit start location can classify an
earlier object as `before_subscription`; absent an unambiguous boundary no
such inference is made. Latency is encoder-stat observation to actual play;
playout lateness is actual minus scheduled play time, and signed jitter is
actual spacing minus scheduled spacing, only for adjacent played source units
with increasing scheduled and media timestamps and no player-reported
underrun between them. Drops and underruns leave jitter blank; normal variable
spacing from adaptive MoQ output pacing does not. The player starts after a
fixed 500 ms contiguous decoded-media target per track; actual buffer depth
varies, as does the application's adaptive output pacing. Its measurement
horizon is two seconds of playout: trailing cached or written units may be
`playout_missing` simply because they lie beyond that horizon, not because
they were lost.
These observations do not reconstruct QUIC byte transfers; qlog,
application and player evidence have different meanings.

Run the offline fixture with `cd moq_cli/nixnet && python3 -m unittest -v
test_export`. Re-export a retained run with `python3 moq_cli/nixnet/export.py
moq-measure-00`; raw inputs are never modified.
