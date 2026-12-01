{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-parts.url = "github:hercules-ci/flake-parts";
    nixnet.url = "github:birneee/nixnet";
    moq.url = "path:../..";
  };
  outputs =
    inputs@{ flake-parts, ... }:
    flake-parts.lib.mkFlake { inherit inputs; } {
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      perSystem =
        { pkgs, inputs', ... }:
        let
          nixnet = inputs'.nixnet.legacyPackages;
          runExperiment = withPlayer: experiment:
            let
              stock = nixnet.mkExperiment experiment;
              # shortcut: NixNet drops extra args; remove once its launcher forwards them.
              launcher = if !withPlayer then stock else stock.overrideAttrs (old: {
                installPhase = old.installPhase + ''
                  substituteInPlace "$out/bin/${experiment.name}" \
                    --replace-fail '"$0" "$_RUN_NUM" || true' '"$0" "$_RUN_NUM" "''${@:2}" || true' \
                    --replace-fail '"$(dirname "$_SELF")/.${experiment.name}-wrapped"' \
                      '"$(dirname "$_SELF")/.${experiment.name}-wrapped" "''${@:2}"'
                '';
              });
            in
            pkgs.writeShellScriptBin experiment.name ''
              set -e
              ${pkgs.lib.optionalString withPlayer ''
                if [[ "$#" == 1 && "$1" == --help ]]; then
                  exec ${pkgs.lib.getExe player} --help
                fi
                if [[ "''${1:-}" == --* ]]; then
                  set -- "" "$@"
                fi
              ''}
              while [[ ! -f moq_cli/nixnet/flake.nix ]]; do
                if [[ "$PWD" == / ]]; then
                  echo "Run this experiment from inside the MoQ checkout." >&2
                  exit 1
                fi
                cd -P -- ./..
              done
              cd -- ./moq_cli/nixnet
              exec ${pkgs.lib.getExe launcher} "$@"
            '';
          tosVideoDir = pkgs.fetchzip {
            url = "https://ftp.nluug.nl/pub/graphics/blender/demo/movies/ToS/ToS-4k-1920.mov.zip";
            hash = "sha256-d3wRk7jsJRlIKJXtslt/GlvL7esGXzKUkbIKA51WYp8=";
            stripRoot = false; # The archive contains the movie without a wrapper directory.
          };
          config = backend: moq: scheduler: let
            inherit (pkgs.lib) optional optionalAttrs optionalString;
            multipath = scheduler != null;
            name = if multipath then "moq-mpquic-${scheduler}" else "moq-${backend}";
            edgeMoq = if multipath then "${inputs'.moq.packages.moq-cli-multipath}/bin/moq" else "moq";
            edgeFlags = optionalString multipath " --multipath --scheduler ${scheduler}";
          in {
            inherit name;
            workDir = "./results/${name}-{run}";
            workDirEnsureEmpty = true;
            nodePackages = with pkgs; [
              moq
              coreutils
              ffmpeg-headless
            ] ++ optional multipath pkgs.gnugrep;
            nodes = {
              client = {
                networking.interfaces = {
                  veth1.ipv4.addresses = [
                    {
                      address = "1.0.0.1";
                      prefixLength = 24;
                    }
                  ];
                } // optionalAttrs multipath {
                  veth3.ipv4.addresses = [
                    {
                      address = "3.0.0.1";
                      prefixLength = 24;
                    }
                  ];
                };
                scripts.main = {
                  exec = ''
                    mkfifo /tmp/sv.mp4
                    ${edgeMoq} --backend ${backend} ${optionalString (backend == "noq") "--noq-insecure"}${edgeFlags} \
                      --connect https://1.0.0.2${optionalString multipath " --bind 1.0.0.1:0 --additional-path 3.0.0.1:4443=3.0.0.2:443"} \
                      --cache-depth 128 \
                      --sub "tos--video#filter=next-group-start" \
                      --out "tos--video#file=/tmp/sv.mp4"${optionalString multipath " >/tmp/moq-subscriber.log 2>&1"} &
                    trap 'kill "$!" 2>/dev/null || true${optionalString multipath "; wait \"$!\" 2>/dev/null || true; cat /tmp/moq-subscriber.log"}' EXIT
                    timeout 30s ffmpeg -nostdin -v error -xerror -abort_on empty_output_stream \
                      -i /tmp/sv.mp4 -map 0:v:0 -t 2 -f null -
                    ${optionalString multipath ''
                      grep -Eq 'MPQUIC scheduler: ${scheduler}$' /tmp/moq-subscriber.log || {
                        echo "Subscriber did not report scheduler ${scheduler}" >&2
                        exit 1
                      }
                      grep -Eq 'MPQUIC path [^ ]+ established: 3\.0\.0\.1:[0-9]+ -> 3\.0\.0\.2:443$' /tmp/moq-subscriber.log || {
                        echo "Subscriber did not validate the second path" >&2
                        exit 1
                      }
                    ''}echo "Decoded video through the MoQ relay"
                  '';
                  await = true;
                };
              };
              relay = {
                networking.interfaces = {
                  veth1.ipv4.addresses = [
                    {
                      address = "1.0.0.2";
                      prefixLength = 24;
                    }
                  ];
                  veth2.ipv4.addresses = [
                    {
                      address = "2.0.0.1";
                      prefixLength = 24;
                    }
                  ];
                } // optionalAttrs multipath {
                  veth3.ipv4.addresses = [
                    {
                      address = "3.0.0.2";
                      prefixLength = 24;
                    }
                  ];
                };
                scripts.main = {
                  exec = ''
                    # The subscriber waits for the relay to advertise the publisher's namespace.
                    ${edgeMoq} --backend ${backend} ${optionalString (backend == "noq") "--noq-insecure"}${edgeFlags} \
                      --listen 443 \
                      --connect 'https://2.0.0.2#upstream' \
                      --relay-namespace "tos--*" \
                      --sub "*" \
                      --pub "*" \
                      --cache-max-obj 1048576 \
                      --cache-avg-obj 65536 \
                      --cache-depth 64
                  '';
                };
              };
              server = {
                networking.interfaces.veth2.ipv4.addresses = [
                  {
                    address = "2.0.0.2";
                    prefixLength = 24;
                  }
                ];
                scripts.main = {
                  exec = ''
                    mkfifo /tmp/pv.mp4
                    ffmpeg -nostdin -y -v error -xerror \
                      -stream_loop -1 -re -i ${tosVideoDir}/ToS-4k-1920.mov \
                      -map 0:v:0 -c:v libx264 -preset ultrafast -g 20 -bf 0 -threads 1 \
                      -movflags empty_moov+default_base_moof+frag_every_frame -flush_packets 1 -f mp4 /tmp/pv.mp4 &
                    moq --backend ${backend} --listen 443 \
                      --pub tos \
                      --cache-depth 128 \
                      --pub "tos--video#passive" \
                      --in "tos--video#file=/tmp/pv.mp4"
                  '';
                };
              };
            };
            veths = {
              veth1 = {
                netem.delayMs = 5;
                a.node = "client";
                b.node = "relay";
              };
              veth2 = {
                netem.delayMs = 5;
                a.node = "relay";
                b.node = "server";
              };
            } // optionalAttrs multipath {
              veth3 = {
                netem.delayMs = 25;
                a.node = "client";
                b.node = "relay";
              };
            };
          };
          player = pkgs.stdenv.mkDerivation {
            pname = "measure-player";
            version = "1";
            src = ./measure-player.c;
            dontUnpack = true;
            nativeBuildInputs = [ pkgs.pkg-config ];
            buildInputs = [ pkgs.ffmpeg-headless ];
            buildPhase = ''
              $CC $src -o measure-player $(pkg-config --cflags --libs libavformat libavcodec libavutil) -pthread
            '';
            installPhase = "install -Dm755 measure-player $out/bin/measure-player";
            meta.mainProgram = "measure-player";
          };
          measureRelay = upstream: duplex: ''
            export QLOGDIR="$PWD/qlog" MOQ_METRICS="$PWD/app.jsonl"
            mkdir -p "$QLOGDIR"
            exec moq --backend quiche --listen 443 ${pkgs.lib.optionalString (upstream != null) "--connect 'https://${upstream}${pkgs.lib.optionalString (!duplex) "#upstream"}'"} \
              --relay-namespace "tos--*" ${pkgs.lib.optionalString duplex ''--relay-namespace "game--*"''} --sub "*" --pub "*" \
              --cache-max-obj 1048576 --cache-avg-obj 65536 --cache-depth 64
          '';
          measurement = mode: duplex: let
            twoHop = mode != null;
            split = mode == "split";
            name = "moq-measure" + pkgs.lib.optionalString duplex "-duplex" + pkgs.lib.optionalString twoHop "-${mode}";
            duration = if twoHop then 10 else 2;
          in pkgs.lib.recursiveUpdate (pkgs.lib.recursiveUpdate (config "quiche" inputs'.moq.packages.moq-cli null) ({
            inherit name;
            workDir = "./results/${name}-{run}";
            workDirEnsureEmpty = true;
            nodePackages = [ inputs'.moq.packages.moq-cli pkgs.coreutils pkgs.ffmpeg-headless pkgs.python3 player ];
            testbedPackages = pkgs.lib.mkOptionDefault [ pkgs.zstd ];
            postRun = ''
              timeout 15s ${pkgs.bash}/bin/bash -c '
                until [ -f server/.moq-done ] && [ -f server/.stats-done ]; do sleep 0.1; done
              ' || {
                echo "measurement teardown did not complete for server" >&2
                exit 1
              }
              rm server/.moq-done server/.stats-done
              for qlog in */qlog/*.sqlog */qlog/*.qlog; do
                if [[ -f "$qlog" ]]; then
                  zstd -q --rm -- "$qlog"
                fi
              done
              ${pkgs.python3}/bin/python3 ${./export.py} .
             '' + pkgs.lib.optionalString twoHop ''
              ${pkgs.python3}/bin/python3 ${./summary.py} .
            '';
            nodes.client.workDir = "client";
            nodes.relay.workDir = "relay";
            nodes.server.workDir = "server";
             postSetup = ''
              if (( $# )); then
                printf '%s\0' "$@" > client/player-args
              fi
              jail enter client ${pkgs.bash}/bin/bash -c 'mkdir -p qlog; mkfifo /tmp/sv.mp4'
              jail enter server ${pkgs.bash}/bin/bash -c '
                mkdir -p qlog
                 mkfifo /tmp/pv.mp4 /tmp/video-enc /tmp/video-mux
               '
             '' + pkgs.lib.optionalString duplex ''
               jail enter client ${pkgs.coreutils}/bin/mkfifo /tmp/input
               jail enter server ${pkgs.coreutils}/bin/mkfifo /tmp/input /tmp/video-raw
               client_clock=$(jail enter client ${pkgs.coreutils}/bin/readlink /proc/self/ns/time)
               server_clock=$(jail enter server ${pkgs.coreutils}/bin/readlink /proc/self/ns/time)
               if [[ -z "$client_clock" || "$client_clock" != "$server_clock" ]]; then
                 echo "client and server do not share a monotonic clock" >&2
                 exit 1
               fi
             '';
             scripts = pkgs.lib.optionalAttrs duplex {
               probe-ready.exec = ''
                 until grep -Fq '"event":"measurement"' client/player.jsonl 2>/dev/null &&
                       awk '/"event":"subscription"/ && /"state":"accepted"/ && /"track":"game--input"/ {
                         found=1; exit
                       } END { exit !found }' server/app.jsonl 2>/dev/null; do
                   sleep 0.02
                 done
                 touch client/.probe-ready
               '';
             };
            nodes.client.scripts = {
              moq.exec = ''
                export QLOGDIR="$PWD/qlog" MOQ_METRICS="$PWD/app.jsonl"
                 exec moq --backend quiche --connect https://${if twoHop && !split then "2.0.0.2" else "1.0.0.2"} --cache-depth 128 \
                 --sub "tos--video#filter=next-group-start" \
                 --out "tos--video#file=/tmp/sv.mp4"${pkgs.lib.optionalString duplex '' \
                 --pub game --pub "game--input#passive&datagram" --in "game--input#file=/tmp/input"''}
              '';
              main = {
                await = true;
                exec = ''
                  args=()
                  if [[ -f player-args ]]; then
                    mapfile -d "" -t args < player-args
                  fi
                   ${if !duplex then ''
                     exec timeout ${toString (duration + 45)}s measure-player "''${args[@]}" /tmp/sv.mp4 "$PWD/player.jsonl" ${toString duration}
                   '' else ''
                     # Keep the publisher's input open while the final probes drain.
                     exec 3<>/tmp/input
                     timeout ${toString (duration + 45)}s measure-player --profile live --probe-marker \
                       "''${args[@]}" /tmp/sv.mp4 "$PWD/player.jsonl" ${toString duration} &
                     player_pid=$!
                     trap 'kill "$player_pid" "''${probe_pid:-}" 2>/dev/null || true' EXIT
                     until [[ -f .probe-ready ]]; do
                       if ! kill -0 "$player_pid" 2>/dev/null; then
                         echo "player stopped before the duplex measurement was ready" >&2
                         exit 1
                       fi
                       sleep 0.02
                     done
                     python3 ${./synthetic-input.py} probe /tmp/input probes.jsonl --duration ${toString (duration - 2)} &
                     probe_pid=$!
                     wait "$probe_pid"
                     wait "$player_pid"
                   ''}
                '';
              };
            };
            nodes.relay.scripts.main.exec =
               if twoHop && !split then ""
               else measureRelay "2.0.0.2" duplex;
             nodes.server.scripts = (pkgs.lib.optionalAttrs duplex {
               renderer.exec = ''
                 exec python3 ${./synthetic-input.py} render /tmp/input render.jsonl > /tmp/video-raw
               '';
             }) // {
              main.exec = ''
                export QLOGDIR="$PWD/qlog" MOQ_METRICS="$PWD/app.jsonl"
                # The jail launcher can exit before MoQ finishes flushing its qlog.
                trap ':' INT TERM
                trap 'touch .moq-done' EXIT
                 moq --backend quiche ${if twoHop then "--connect https://3.0.0.1" else "--listen 443"} --pub tos --cache-depth 128 \
                   --pub "tos--video#passive" \
                   --in "tos--video#file=/tmp/pv.mp4"${pkgs.lib.optionalString duplex '' \
                   --sub "game--input#filter=next-group-start" --out "game--input#file=/tmp/input"''}
               '';
               ffmpeg.exec = ''
                 # Length-prefixed NALs keep encoder and fMP4 sample sizes equal for the exporter.
                 exec ffmpeg -nostdin -y -v error -xerror \
                   ${if duplex then ''
                     -f rawvideo -pixel_format gray -video_size 1280x720 -framerate 60 -i /tmp/video-raw \
                     -map 0:v:0 -c:v libx264 -preset ultrafast -tune zerolatency -g 60 -sc_threshold 0 -bf 0 \
                     -pix_fmt yuv420p -b:v 6M -maxrate 8M -bufsize 2M -threads 2 -x264-params annexb=0 \
                   '' else ''
                     -stream_loop -1 -re -i ${tosVideoDir}/ToS-4k-1920.mov \
                     -map 0:v:0 -c:v libx264 -preset ultrafast -g 20 -bf 0 -threads 1 \
                   ''}\
                  -stats_enc_post /tmp/video-enc -stats_enc_post_fmt '{n} {tb} {pts} {dts} {size} {key}' \
                  -stats_mux_pre /tmp/video-mux -stats_mux_pre_fmt '{n} {tb} {pts} {dts} {size} {key}' \
                  -movflags empty_moov+default_base_moof+frag_every_frame -flush_packets 1 -f mp4 /tmp/pv.mp4
              '';
              collect.exec = ''
                # Drain the stats FIFOs to EOF even if the jail launcher is stopped.
                trap "" INT TERM
                python3 ${./collect.py} "$PWD/source.jsonl" /tmp/video-enc /tmp/video-mux
                touch .stats-done
              '';
            };
           })) (pkgs.lib.optionalAttrs twoHop {
            nodes = {
              client = {
                networking.interfaces.veth1.ipv4.routes = [
                  { address = "2.0.0.0"; prefixLength = 24; via = "1.0.0.2"; }
                ];
              };
              relay = {
                sysctl."net.ipv4.ip_forward" = 1;
              };
              origin = {
                workDir = "origin";
                networking.interfaces = {
                  veth2.ipv4.addresses = [ { address = "2.0.0.2"; prefixLength = 24; } ];
                  veth2.ipv4.routes = [
                    { address = "1.0.0.0"; prefixLength = 24; via = "2.0.0.1"; }
                  ];
                  veth3.ipv4.addresses = [ { address = "3.0.0.1"; prefixLength = 24; } ];
                };
                 scripts.main.exec = measureRelay null duplex;
              };
              server.networking.interfaces.veth2.ipv4.addresses = [
                { address = "3.0.0.2"; prefixLength = 24; }
              ];
            };
            veths = {
              veth1.netem = {
                delayMs = 8;
                lossPercent = 0.05;
              };
              veth2 = {
                netem.delayMs = 8;
                b.node = "origin";
              };
              veth3 = {
                a.node = "origin";
                b.node = "server";
                b.iface = "veth2";
              };
            };
          });
        in
        {
          devShells.default = pkgs.mkShell { packages = [ pkgs.python3 pkgs.zstd ]; };
          packages.default = runExperiment false (config "quiche" inputs'.moq.packages.moq-cli null);
          packages.noq = runExperiment false (config "noq" inputs'.moq.packages.moq-cli null);
          packages.noq-local = runExperiment false (config "noq" inputs'.moq.packages.moq-cli-local-noq null);
           packages.measure = runExperiment true (measurement null false);
           packages.measure-direct = runExperiment true (measurement "direct" false);
           packages.measure-split = runExperiment true (measurement "split" false);
           packages.measure-duplex-direct = runExperiment true (measurement "direct" true);
           packages.measure-duplex-split = runExperiment true (measurement "split" true);
          packages.measure-player = player;
          packages.mpquic-min-rtt = runExperiment false (config "noq" inputs'.moq.packages.moq-cli "min-rtt");
          packages.mpquic-blest = runExperiment false (config "noq" inputs'.moq.packages.moq-cli "blest");
          packages.mermaid = nixnet.mkMermaid (config "quiche" inputs'.moq.packages.moq-cli null);
          packages.mermaid-svg = nixnet.mkMermaidSvg (config "quiche" inputs'.moq.packages.moq-cli null);
        };
    };
}
