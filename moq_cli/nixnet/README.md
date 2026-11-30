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
outperformed the other. All runs store their output under `results/`, with a
numbered directory per target. The default, `#noq`, and `#noq-local` runs do not
enable multipath.

## Quiche measurement

Run `nix run ./moq_cli/nixnet#measure` from the repository root. This uses the
same three-node topology as the default smoke test and stores each run in a
new `results/moq-measure-00`, `results/moq-measure-01`, etc. directory. NixNet refuses to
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
results/moq-measure-00`; raw inputs are never modified.

## LEO: end-to-end versus split relay

```sh
nix run ./moq_cli/nixnet#measure-leo-direct
nix run ./moq_cli/nixnet#measure-leo-split
```

Both targets use **one physical topology**:

```text
player (client) -- LEO -- relay node 1 (relay) -- Internet -- origin -- producer (server)
```

- LEO: 16 ms RTT (8 ms each direction), independent 0.05% packet loss
  in each direction.
- Internet: 16 ms RTT (8 ms each direction), no added loss.
- Producer–origin: a local veth with no added impairment.
- `direct`: relay node 1 only forwards IP; the player connects to the origin.
- `split`: relay node 1 also runs a MoQ relay; the player connects to it and
  it connects to the origin. Each segment has independent QUIC recovery.
- In both modes the producer actively connects to and publishes to the origin.

These are single-path quiche/WebTransport runs, not MPQUIC. All targets use the
hash-pinned 1920-pixel Tears of Steel movie and its audio, looping at the end.
The video is re-encoded as H.264 at its native resolution and frame rate;
audio is encoded as AAC. Encoder settings, cache settings, and the 500 ms player
startup target are the same in both modes. No bandwidth cap or variable
delay is added. Link impairments use NixNet's declarative netem settings.

Each run plays for 120 seconds and writes a fresh
`results/moq-measure-leo-direct-00` or `results/moq-measure-leo-split-00` directory, incrementing
the suffix on subsequent runs. Alongside the existing measurement files,
the run retains final netem counters (`qdisc.json` per impaired
node), and `summary.json`. The direct mode's routing-only node has no
application trace or qlog. Smoke tests and `#measure` still play for two seconds.

Compare retained runs, or regenerate summaries:

```sh
python3 moq_cli/nixnet/summary.py results/moq-measure-leo-direct-00 results/moq-measure-leo-split-00
```

The command writes each run's `summary.json` and prints a JSON array. It reports
audio and video separately: played frames, late drops, source/playout join
coverage and statuses, encoder-to-play and encoder-to-decoded-ready latency,
signed/absolute playout jitter, and underrun count/duration. Percentiles use
linear interpolation at `(n - 1) * p`; times are microseconds. The latency
outlier fraction uses uniquely joined played frames whose latency exceeds
that run/track's median by more than its median frame duration.
Compare absolute latency too:
a uniformly slower run need not have more relative outliers.

Missing joins, pre-subscription packets, and trailing packets beyond the
measurement horizon are reported separately, **not counted as network
losses**. Readiness latency includes joined late drops; play latency does not.
Underruns are clipped to the player's explicit measurement horizon. Startup
time is excluded from underruns, but latency distributions include played
startup frames. The unchanged 500 ms buffer and MP4 fragmentation can mask
network differences, so compare readiness as well as actual playout.
Repeat alternating modes before attributing differences to relaying rather
than random loss or startup timing.

**Long-run limitation:** the existing fMP4 output writer scales and accumulates
timestamps according to its cached-object backlog. The roughly one-second source
fragments can trigger catch-up scaling even on a healthy link, compressing the
output media clock relative to live production. The fixed-clock player then
reports progressively late frames. These are real application deadline misses,
not inferred packet losses. If this happens, played-only latency and jitter
have survivor bias, and changing relay placement also changes the pacing input.
Do not interpret that comparison as an isolated QUIC recovery experiment.
These targets deliberately preserve the application's current behavior.

Offline checks: `python3 -m unittest -v test_export test_summary` from this
directory. `test-measure-player.py /path/to/measure-player` additionally checks
FIFO playback, packet offsets, gaps, default/custom duration, and invalid
duration arguments; it requires `ffmpeg` and `ffprobe` on `PATH`.
