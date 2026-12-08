# Two-path MPQUIC smoke test

The experiment definitions are in `experiments/`, media generation and
playback tools are in `workloads/`, and result processing is in `reporting/`.
Distributed runs live in `remote/`; generated run artifacts stay in `results/`.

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

The run fails unless FFmpeg decodes video and the subscriber logs the
requested scheduler and successful validation of the second path. That proves
path establishment, not that both paths carried media or that one scheduler
outperformed the other. Launch from anywhere inside the checkout; all runs
store their output under `moq_cli/nixnet/results/`, with a numbered directory per
target. The default, `#noq`, and `#noq-local` runs do not enable multipath.

## Quiche measurement

Run `nix run ./moq_cli/nixnet#measure-leo-simplex-direct` from the repository
root. Each run gets a new numbered directory under `moq_cli/nixnet/results/`.
NixNet refuses to overwrite a nonempty explicitly selected run directory. It
waits for the clocked video player, stops the nodes, compresses the qlogs with
zstd, and runs the pinned Python exporter and summary. A failing player or
exporter fails the run; keep the directory for diagnosis.
See [SCHEMA.md](SCHEMA.md) for the fields and measurement points of each artifact.

Each MoQ node has its own `app.jsonl` and `qlog/`; the client also has
`player.jsonl`, and the server has `source.jsonl`, timestamped when the two
FFmpeg video encoder/mux stats FIFOs are read. Qlogs are kept losslessly as `.zst`
archives. The reports read archived and plain qlogs without unpacking them to
disk. `frames.csv` contains source encoder packets, including packets that
could not be joined or played. `buffers.csv` combines application and player
queue events, sorted by `observed_us`. `summary.json` reads the qlogs directly
and pairs connection endpoints by reciprocal QUIC connection IDs. It reports
per-hop QUIC recovery, MoQ subgroup and object delivery, stream resets, and
duplex datagrams. `topology.json` maps MoQ connections to physical links;
archived runs without it can still be summarized.

Source-to-ingest joins require matching payload sizes and a uniquely supported
constant DTS shift (to account for a different MP4 timestamp origin).
Output-to-playout joins require an exact payload offset and unambiguous events. Missing and ambiguous
joins remain blank and their `status` identifies the missing or ambiguous
stage. An accepted subscription's explicit start location can classify an
earlier object as `before_subscription`; absent an unambiguous boundary no
such inference is made. Latency is encoder-stat observation to actual play;
playout lateness is actual minus scheduled play time, and signed jitter is
actual spacing minus scheduled spacing, only for adjacent played source units
with increasing scheduled and media timestamps and no player-reported
underrun between them. Drops and underruns leave jitter blank. Trailing cached
or written units can be `playout_missing` simply because they lie beyond the
measurement horizon, not because they were lost.
Playback joins are not QUIC byte transfers; qlog, application and player
evidence have different meanings.

### Playback profiles

```sh
nix run ./moq_cli/nixnet#measure-leo-simplex-direct -- --profile low-latency --target-ms 500
nix run ./moq_cli/nixnet#measure-leo-simplex-split -- --profile live
```

- **`fixed` (default):** wait for 500 ms of contiguous decoded video, then
  play at 1×. Use this profile to compare transports.
- **`low-latency`:** `--target-ms` sets both startup depth and the live-lag
  target (default 500 ms, range 1–1999 ms). Play at 1×, or at 1.03× when
  behind target and enough contiguous video is ready. Never slow below 1×.
  At 2 s of estimated lag, jump forward when a newer decoded position is
  available, retaining about the target depth when possible. Lag is estimated
  from the fastest observed decode arrival and the source media clock, so
  2 s is a catch-up threshold, not an end-to-end latency guarantee.
- **`live`:** start on the first decoded frame with no startup buffer.
  Present the freshest decoded frame at each presentation opportunity;
  replace queued stale frames instead of changing speed. This is a headless
  playout measurement, not an input-to-photon benchmark.

`low-latency` replaces `live-sports`, and `live` replaces `cloud-gaming`.
The old names are no longer accepted by the CLI.

Both adaptive profiles only skip **decoded** frames. They cannot bypass a
blocked or slow compressed stream before decode. Intentional skips are logged
as `catchup_drop`, separately from deadline misses (`late_drop`). The
standalone player is also available as `nix run ./moq_cli/nixnet#measure-player
-- --help`.

For offline checks and re-export, use Python and zstd from `nix develop
./moq_cli/nixnet` or install them locally. From the repository root, re-export
a retained run with `python3 moq_cli/nixnet/reporting/export.py
moq_cli/nixnet/results/moq-measure-leo-simplex-direct-00`; raw inputs are never modified.

## Direct versus split relay

```sh
nix run ./moq_cli/nixnet#measure-leo-simplex-direct
nix run ./moq_cli/nixnet#measure-leo-simplex-split
```

Both targets use **one physical topology**:

```text
player (client) -- LEO -- relay node 1 (relay) -- Internet -- publisher (origin)
```

- LEO: 16 ms RTT (8 ms each direction), independent 0.05% packet loss
  in each direction.
- Internet: 16 ms RTT (8 ms each direction), no added loss.
- `direct`: relay node 1 only forwards IP; the player connects to the origin.
- `split`: relay node 1 also runs a MoQ relay; the player connects to it and
  it connects to the origin. Each segment has independent QUIC recovery.
- In both modes the publisher is the origin and serves its local track on a
  listening MoQ socket. Its artifacts are in `server/`.

These are single-path quiche/WebTransport runs, not MPQUIC. These two targets use the
hash-pinned 1920-pixel Tears of Steel movie, looping at the end. The producer
publishes only video, re-encoded as H.264 at its native resolution and frame
rate, with a maximum keyframe interval of 20 frames and no B-frames.
FFmpeg flushes one MP4 fragment per frame, without waiting for a keyframe.
Encoder and cache settings are the same in both modes. The shared commands set
all MoQ caches to 512 objects per track
(about 8.5 seconds of 60 fps video, if the payload buffer fits). Choose the
same playback profile and target when comparing modes. No bandwidth cap or
variable delay is added to the LEO topology. Link impairments use NixNet's
declarative netem settings.

Each run plays for 10 seconds and writes a fresh `moq-measure-leo-simplex-direct-00`
or `moq-measure-leo-simplex-split-00` directory under `moq_cli/nixnet/results/`,
incrementing the suffix on subsequent runs. The run also writes `summary.json`.
The direct mode's routing-only nodes have no application trace or qlog.
Smoke tests still play for two seconds.

Compare retained runs, or regenerate summaries:

```sh
python3 moq_cli/nixnet/reporting/summary.py \
  moq_cli/nixnet/results/moq-measure-leo-simplex-direct-00 \
  moq_cli/nixnet/results/moq-measure-leo-simplex-split-00
```

The command writes each run's `summary.json` and prints a JSON array. For video,
it reports played frames, late drops, catch-up drops, source/playout join
coverage and statuses, encoder-to-play and encoder-to-decoded-ready latency,
signed/absolute playout jitter, underrun count/duration, and encoded video
bitrate. Bitrate uses source packet bytes and encoder media time, not just
packets that reached the player. It excludes MP4, MoQ, and QUIC overhead. Percentiles use
linear interpolation at `(n - 1) * p`; times are microseconds. The latency
outlier fraction uses uniquely joined played frames whose latency exceeds
that run/track's median by more than its median frame duration.
Compare absolute latency too:
a uniformly slower run need not have more relative outliers.

Missing joins, pre-subscription packets, and trailing packets beyond the
measurement horizon are reported separately, **not counted as network
losses**. Readiness latency includes joined drops; play latency does not.
The summary requires exactly one player `measurement` event and clips
underruns to its time window. Startup time is excluded from underruns, but
latency distributions include played startup frames. Startup buffering
can mask network differences, so compare readiness as well as
actual playout.
Repeat alternating modes before attributing differences to relaying rather
than random loss or startup timing.

Compare remote repetitions in a PDF (the development shell supplies Polars
and Matplotlib):

```sh
nix develop ./moq_cli/nixnet --command python3 moq_cli/nixnet/reporting/compare.py \
  -o moq_cli/nixnet/results/comparison.pdf \
  moq_cli/nixnet/results/moq-remote-stl2_fra_sto-*
```

The report groups remote run directory names by topology and mode and detects
gaming from the summary. It uses `tos--video`, pools valid frame/probe timing
samples, and plots counts and repeated bytes once per run and connection.
Incomplete runs and unavailable connection measurements produce warnings.
Percentiles use linear interpolation. The input files are not changed.

The MoQ fMP4 writer preserves source timestamps by default. Its opt-in
`moq --pace-fmp4-output` flag rewrites timestamps based on cache backlog
without changing byte emission timing. Leave it off for transport comparisons
and for the adaptive profiles, which adjust playout without rewriting media.

### Synthetic gaming workload

```sh
nix run ./moq_cli/nixnet#measure-leo-gaming-direct
nix run ./moq_cli/nixnet#measure-leo-gaming-split
```

These runs use the same physical links and impairments as the LEO simplex
targets, with one bidirectional MoQ session per hop. The client
publishes `game--input` in object datagrams and subscribes to `tos--video`
on the same connection. The producer does the reverse. Relays announce
both namespaces; `#upstream` is not used on the duplex links because it
rejects inbound `SUBSCRIBE` requests.

The client sends one small probe per ID on a seeded 80–120 ms schedule,
independent of video frame timing. It starts after playback and the
reverse subscription are ready and stops before the player finishes.
There are no retries or physical controller events.
[Moonlight's input code](https://github.com/moonlight-stream/moonlight-common-c/blob/master/src/InputStream.c)
is a reference for full-state controller reports and coalescing; this benchmark
does not reproduce Moonlight's cadence, controller semantics, or reliability.

The server generates seeded noise at 1280×720 and 60 fps, with a clean patch
for a pixel marker holding the frame ID, latest applied probe ID, and a
checksum. FFmpeg encodes H.264 targeting 6 Mb/s with a closed one-second GOP
and no B-frames. The actual bitrate depends on the encoder; check the reported
bitrate, frame sizes, and missed renderer ticks before comparing runs. The
traffic is repeatable synthetic load, not a representative game-video trace.

The primary measurement is successful client MoQ datagram submission to
server MoQ receipt, **before** cache insertion or FIFO output. Both processes
inherit the experiment's monotonic clock. The report counts probes that arrive
within 50 ms of submission. The separate
probe-to-playout metric uses the first headlessly played frame bearing that
exact probe ID (`live` is the default profile). A received probe can be
superseded before rendering, or its marked frames may never be played;
neither is an uplink loss. A probe absent at run end is not proof of a
specific packet loss.

### Gaming path sweep

From the repository root on Linux:

```sh
python3 moq_cli/nixnet/sweep.py run
python3 moq_cli/nixnet/sweep.py resume <sweep-dir> --repeats 5
nix develop ./moq_cli/nixnet --command python3 moq_cli/nixnet/reporting/heatmap.py <sweep-dir>
```

The sweep uses Quiche and the synthetic gaming workload, with 20 seconds of
`live` playback per run. It tests total added RTTs of 25, 50, 75, and 100 ms,
placing 0%, 10%, …, 100% of the RTT on the subscriber-to-relay link. Each link
gets half its assigned RTT as delay in each direction. The subscriber-side link
configures netem random loss of 0%, 0.1%, or 1% separately in each direction;
the publisher-side link has no added loss. Direct and split use both links.
Netem makes a loss decision per queued buffer, so with UDP segmentation
offload one drop can affect multiple datagrams.

The default is three direct/split pairs per cell (792 runs, or 4 h 24 min of
serial playback before setup and reporting). The runner shuffles the pairs
with a recorded seed and alternates the order of the modes across repetitions.
`--jobs 2` runs up to two pairs concurrently in separate NixNet jails; the two
modes of a pair remain sequential. The default is `--jobs 1`.
Concurrent runs share host CPU and may affect playback latency. To try a small
subset first, use `run --rtt-ms 25 --d1-pct 10 --p1-bps 10 --repeats 2 --jobs 2`
(`10` basis points is 0.1%).

The runner creates `results/moq-path-sweep-<UTC timestamp>/` under this
directory and prints its path. For example:

```text
moq-path-sweep-20261208T143000.123456Z/
  sweep.json
  rtt-025ms_d1-010pct_p1-0p1pct/rep-01/direct/attempt-01/
    trial.json
    launch.log
    artifacts/
      netem.json
      run.json
      topology.json
      summary.json
      frames.csv
      ...
```

`sweep.json` records the grid, schedule, workload, and build provenance;
`trial.json` records the exact impairments, mode, repetition, build, and
outcome. `netem.json` captures the qdiscs installed on both ends of each link.
The usual raw application, encoder, player, and compressed qlog artifacts
remain available for offline analysis.

`resume` skips completed trials. It gives failed or interrupted trials new
attempt directories and retains their logs. If a previous launcher is still
running, its lock prevents resume from starting a duplicate. Increasing
`--repeats` appends pairs to each cell. The sweep keeps its Nix source and
launchers rooted so normal resume uses the original MoQ build even if the
checkout moves. To deliberately use
another build for pending trials, pass `--flake <ref> --allow-version-mismatch`
to `resume`. For example, `<ref>` can be
`git+file:///path/to/quiche_moq?dir=moq_cli/nixnet&rev=<commit>`.
Each attempt retains its actual build ID.

The offline report writes `heatmaps.pdf`, `runs.csv`, and `cells.csv` in the
sweep directory. The PDF has one panel per loss level on each of four pages:
median split p99 encoder-to-playout latency, median relative improvement,
median absolute improvement, and sample standard deviation of the paired
absolute improvements. Each trial contributes one p99; both improvement
pages compare direct and split within each repetition before taking the
median. Positive improvement means split was faster. Cells show contributing
counts when data are missing, and variation needs at least two usable pairs.
The CSVs retain sample counts, join coverage, and the per-mode p99 variation.
Use `--allow-version-mismatch` on the report only when you intend to combine
builds; the report labels mixed-build results.

## Video call measurement

Peer A (`client`) and Peer B (`server`) simultaneously publish `peer-a--video`
and `peer-b--video` and play the opposite track. Both use the same video preset:
real-time synthetic 720p30, H.264 at a 1.5 Mbit/s target, one keyframe every
500 ms, no B-frames, and one fragment per frame. The headless player uses
`live`: it starts on the first decoded frame and skips older decoded frames
when a newer frame is ready. Holding the last frame during underruns is
reflected in the reported underrun duration.

```sh
nix run ./moq_cli/nixnet#measure-leo-call-split
nix run ./moq_cli/nixnet#measure-wifi-call-direct
nix run ./moq_cli/nixnet#measure-wifi-call-split
```

In the local [link list](experiments/topologies.nix), the last intermediate
node before `server` is the required SFU. Any preceding intermediate nodes
are optional relays on A's leg and carry media in both directions. `split`
runs MoQ on them; `direct` leaves them as IP forwarders so A has one MoQ
session to the SFU over the same physical links. B always connects directly
to the SFU. LEO has zero optional relays and Wi-Fi has one.

### Cloud call

Use the [same provisioned inventory](#distributed-gaming-measurement) and
controller as the gaming workload. The first entry in the cloud
`relay_chain` (ordered from `server` toward `client`) is the SFU; the remaining
entries are optional relays on A's leg. `stl2_fra_sto_us` uses Stockholm as
the SFU, Frankfurt as the optional relay, and US East as B. `stl2_fra_sto`
uses Frankfurt as the SFU with no optional relays.

```sh
./moq_cli/nixnet/remote/run measure --workload call --topology stl2_fra_sto_us --mode direct --seconds 10
./moq_cli/nixnet/remote/run measure --workload call --topology stl2_fra_sto_us --mode split --seconds 10
```

`remote/run create` provisions the call-forwarding rules as well as the
gaming rules. For an existing `stl2_fra_sto_us` inventory, rerun `create` on
the provisioning checkout or use the [manual setup procedure](#distributed-gaming-measurement):
on Frankfurt, forward to Stockholm's MoQ port and pass `call` as the fifth
argument to `direct-forward.sh` (`setup STOCKHOLM_HOST 8080 18082 call`).
The call forwarding port starts at UDP `18082`, skipping the node's
configured MoQ and gaming-direct ports. Each forwarder targets the next
node's call forwarding port, except the one nearest the SFU, which targets
the SFU's MoQ listener. The `moq_cloud_call_direct` nftables table has request
and reply counters. `measure` checks the rules without changing them.
Supply `--inventory` on controllers without OpenTofu state.

### Call results

Both peers keep publishing until both players finish. The report uses the
overlap of the two player windows. `summary.json` maps `a_to_b` and `b_to_a`
to `tracks` entries with encoder-to-playout and encoder-to-decoded-ready
percentiles, drops, underruns, and join coverage. These are headless
playout timestamps, not display measurements. Cloud summaries also report
the combined endpoint clock-error bound. Use `reporting/summary.py` on both
run directories to compare direct and split.

## Adding a topology

Add a named link list to [`topologies.nix`](experiments/topologies.nix). The first link
starts at `client`; each link's `to` becomes the next link's starting node.
End at `server`, the publisher and origin. Use distinct lowercase node names
and omit `netem` for an unshaped link. NixNet applies link-level `netem` in
both directions. The `delayMs` value is one-way, and `loss.random.percent`
is a percentage. The generator copies
`netem.extraArgs` to both endpoint interfaces because NixNet only accepts it
there. For custom delay in `extraArgs`, omit `delayMs` on that link. No node
scripts or routes need to be copied.

For links with `netem.loss.state`, setup installs static IPv4 neighbors and
pings across the link until it receives a reply (up to five seconds). This
clears initial packet-loss bursts before QUIC starts, without disabling loss
or adding background traffic to the measurement.

Each entry generates four simplex/gaming targets:
`measure-<name>-simplex-direct`, `measure-<name>-simplex-split`,
`measure-<name>-gaming-direct`, and `measure-<name>-gaming-split`. There is no
default measurement topology. To compare direct and split,
use the same player arguments in both runs. For example, pass
`-- --profile low-latency --target-ms 150` to use a 150 ms player target. This
does not change the gaming input metric's fixed 50 ms reporting threshold.

## Distributed gaming measurement

The distributed runner uses the same packaged MoQ, FFmpeg and player commands
as local NixNet. Only the orchestration and routing differ. The publisher is
the listening origin. The client can connect directly or through relays.
Both named topologies run the client on `testbed-02` in the `stl2` network
namespace:

| Topology | Relays, starting from the client | Publisher |
|---|---|---|
| `stl2_fra_sto` | Frankfurt (`eu-central-1`) | Stockholm (`eu-north-1`) |
| `stl2_fra_sto_us` | Frankfurt (`eu-central-1`), Stockholm (`eu-north-1`) | US East (`us-east-1`) |

The `testbed-02-stl2` SSH alias reaches a socket-activated `sshd` through
`/run/ssh-stl2.sock`. The controller on `testbed-02` connects through `socat`
locally; the laptop reaches the same socket by running `socat` over its
normal `testbed-02` SSH connection. Each machine has its own `~/.ssh/stl2`
key. There is no SSH TCP listener in `stl2`. To check the login from either
machine, run `ssh testbed-02-stl2 'readlink /proc/self/ns/net'`.

Add permanent layouts under [`remote/topologies/`](remote/topologies/).
Each file defines the client, EC2 nodes, and relay order. Copy
[`terraform.tfvars.example`](remote/tofu/terraform.tfvars.example) to
`remote/tofu/terraform.tfvars` only for local overrides such as public key and
ingress rules.

Use existing AWS CLI credentials for an identity with permission to provision
and delete EC2 instances and their VPC networking, security groups, tags and
imported key pairs in the selected regions. Check which identity is active:

```sh
aws sts get-caller-identity
```

If you use a named profile, run `export AWS_PROFILE=your-profile` first and
keep it set in the shell where you run OpenTofu. If you have not configured
credentials yet, follow the
[AWS CLI authentication instructions](https://docs.aws.amazon.com/cli/latest/userguide/cli-chap-authentication.html);
avoid using root-user access keys. IAM Identity Center users can instead run
`aws configure sso --profile moq-lab` once, then
`aws sso login --profile moq-lab` and `export AWS_PROFILE=moq-lab`.
The identity check confirms that credentials work, not that they have all
the required permissions.

Configure the measurement controller's SSH identity in OpenSSH. Only the
public key goes in OpenTofu's configuration. The client endpoint's
`~/.ssh/stl2` key is separate from the AWS credentials. The controller connects
in batch mode and records new host keys in OpenSSH's configured known-hosts
file. Changed keys are rejected. To verify a host's identity before the first
connection, add its verified key to that file before running the controller.

From the repository root on the provisioning machine:

```sh
./moq_cli/nixnet/remote/run create --topology stl2_fra_sto
tofu -chdir=moq_cli/nixnet/remote/tofu output -state=.state/stl2_fra_sto.tfstate -json inventory > aws-inventory.json
scp aws-inventory.json testbed-02:aws-inventory.json
```

Keep the OpenTofu state on the provisioning machine for teardown. Run the
measurement controller from a checkout on a Linux host with the same CPU
architecture as the workload hosts. On `testbed-02`, run the controller in
the default network namespace.

```sh
nix develop ./moq_cli/nixnet
./moq_cli/nixnet/remote/run measure --topology stl2_fra_sto --inventory ~/aws-inventory.json --seconds 10
./moq_cli/nixnet/remote/run measure --topology stl2_fra_sto --inventory ~/aws-inventory.json --mode direct --seconds 10
./moq_cli/nixnet/remote/run measure --topology stl2_fra_sto --inventory ~/aws-inventory.json --mode e2e --seconds 10
```

Omit `--inventory` when measuring from the provisioning checkout. An inventory
supplies host addresses and must match the required `--topology`; legacy
inventory exports are also supported. Each named topology has separate
[local state](remote/tofu/README.md), which also documents migration from the
old `cloud/aws` layout. To tear down a topology, use
`./moq_cli/nixnet/remote/run destroy --topology stl2_fra_sto` (or `stl2_fra_sto_us`).

`--mode split` (the default) runs MoQ at each relay. `--mode direct` uses the
same chain but runs MoQ only at the two endpoints. The client connects to the
nearest relay's direct UDP port, and each relay forwards to the next relay or
publisher using Linux DNAT and masquerading. Direct mode uses UDP `18080`
by default (`18081` if the relay's MoQ port is `18080`); set `direct_port` on
a relay to override it.

`--mode e2e` connects the client directly to the publisher's configured
endpoint and does not contact the configured relays. The publisher's UDP port
must be reachable from the client. The network route is not controlled by the
runner and may include other intermediate nodes.

The `create` command sets up persistent forwarding after the AWS hosts have
their public addresses. Direct measurements check that the
relay is configured for the current inventory; they do not change the rules
or require sudo. For a manually managed relay, an administrator can use the
same setup script, for example:

```sh
ssh relay-a 'sudo -n sh -s -- setup next-host 8080 18080' \
  < moq_cli/nixnet/remote/direct-forward.sh
```

In this example, `next-host` is the publisher. If the next host is another
relay, use its direct UDP port instead of `8080`. Relays need systemd,
`nftables`, `iproute2`, and a firewall that allows the forwarded traffic.
Reapply setup if the upstream address or port changes.

For manually managed hosts, declare a matching topology and provide a full
inventory. `relay_chain` lists the relays from the publisher towards the
client and must match the topology. Use `[]` and omit relay entries for a
topology with no intermediate nodes. The optional client entry is taken from
the topology.
`ssh` is the management target and `endpoint` is the IPv4 address or
hostname MoQ peers connect to. Use `clock_ssh` if chrony is reachable
through a different SSH endpoint on the same host. The runner samples `testbed-02-stl2`
through the host namespace, or locally if the controller is on `testbed-02`.

```json
{
  "nodes": {
    "origin": {"role": "publisher", "ssh": "publisher-a", "endpoint": "192.0.2.10", "port": 8080},
    "relay-a": {"role": "relay", "ssh": "relay-a", "endpoint": "192.0.2.20", "port": 8080},
    "player": {"role": "client", "ssh": "testbed-02-stl2"}
  },
  "relay_chain": ["relay-a"]
}
```

The controller stages all roles in parallel with `nrr --no-exec` before
starting any workload. It then uses foreground SSH sessions through `nrr`.
Closing a session's input tells its role to stop; each remote supervisor
also has a runtime deadline in case the connection drops. Results and
retrieved artifacts are written to `moq_cli/nixnet/results/`, for example
`moq-remote-stl2_fra_sto_us-split-20261204T111111Z`. Names use a UTC timestamp
at second resolution. A run with the same name fails rather than overwriting
existing artifacts. Remote logs and Nix GC roots are kept under
`~/.cache/moq-remote/`.
`topology.json` records the topology name, mode, ordered relay chain and, for direct runs,
the forwarding destinations. The relay's `moq_cloud_direct` nftables table
has request and reply counters for checking the live path.

The AWS VMs synchronize with the Amazon Time Sync Service at
`169.254.169.123`. The runner saves `chronyc` diagnostics and each node's
estimated error before and after the measurement. It warns if a sample is
unavailable or a relevant pair's combined bound exceeds 1 ms. The reports
still compute cross-host wall-clock measurements; client-local
probe-to-playback uses the client's monotonic clock.

## Offline checks

`nix flake check ./moq_cli/nixnet` from the repository root checks generated
routes and relay placement for a two-relay chain.

Offline checks from this directory: `python3 -m unittest -v test_clock_sync`,
`python3 -m unittest discover -v -s reporting`, and
`python3 workloads/test-synthetic-input.py`.
Check the distributed controller with `python3 -m unittest discover -s remote`.
`python3 workloads/test-measure-player.py /path/to/measure-player` additionally checks
FIFO playback, packet offsets, adaptive profiles, and marker decoding after
H.264 encoding; it requires `ffmpeg` and `ffprobe` on `PATH`.
