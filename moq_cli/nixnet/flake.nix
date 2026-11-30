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
          measureRelay = upstream: ''
            export QLOGDIR="$PWD/qlog" MOQ_METRICS="$PWD/app.jsonl"
            mkdir -p "$QLOGDIR"
            exec moq --backend quiche --listen 443 ${pkgs.lib.optionalString (upstream != null) "--connect 'https://${upstream}#upstream'"} \
              --relay-namespace "tos--*" --sub "*" --pub "*" \
              --cache-max-obj 1048576 --cache-avg-obj 65536 --cache-depth 64
          '';
          measure = measurement null;
          measurement = mode: let
            leo = mode != null;
            split = mode == "split";
            name = "moq-measure" + pkgs.lib.optionalString leo "-leo-${mode}";
            duration = if leo then 10 else 2;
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
            '' + pkgs.lib.optionalString leo ''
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
            '';
            nodes.client.scripts = {
              moq.exec = ''
                export QLOGDIR="$PWD/qlog" MOQ_METRICS="$PWD/app.jsonl"
                exec moq --backend quiche --connect https://${if leo && !split then "2.0.0.2" else "1.0.0.2"} --cache-depth 128 \
                --sub "tos--video#filter=next-group-start" \
                --out "tos--video#file=/tmp/sv.mp4"
              '';
              main = {
                await = true;
                exec = ''
                  args=()
                  if [[ -f player-args ]]; then
                    mapfile -d "" -t args < player-args
                  fi
                  exec timeout ${toString (duration + 45)}s measure-player "''${args[@]}" /tmp/sv.mp4 "$PWD/player.jsonl" ${toString duration}
                '';
              };
            };
            nodes.relay.scripts.main.exec =
              if leo && !split then ""
              else measureRelay "2.0.0.2";
            nodes.server.scripts = {
              main.exec = ''
                export QLOGDIR="$PWD/qlog" MOQ_METRICS="$PWD/app.jsonl"
                # The jail launcher can exit before MoQ finishes flushing its qlog.
                trap ':' INT TERM
                trap 'touch .moq-done' EXIT
                moq --backend quiche ${if leo then "--connect https://3.0.0.1" else "--listen 443"} --pub tos --cache-depth 128 \
                  --pub "tos--video#passive" \
                  --in "tos--video#file=/tmp/pv.mp4"
              '';
              ffmpeg.exec = ''
                exec ffmpeg -nostdin -y -v error -xerror \
                  -stream_loop -1 -re -i ${tosVideoDir}/ToS-4k-1920.mov \
                  -map 0:v:0 -c:v libx264 -preset ultrafast -g 20 -bf 0 -threads 1 \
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
          })) (pkgs.lib.optionalAttrs leo {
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
                scripts.main.exec = measureRelay null;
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
          packages.measure = runExperiment true measure;
          packages.measure-leo-direct = runExperiment true (measurement "direct");
          packages.measure-leo-split = runExperiment true (measurement "split");
          packages.measure-player = player;
          packages.mpquic-min-rtt = runExperiment false (config "noq" inputs'.moq.packages.moq-cli "min-rtt");
          packages.mpquic-blest = runExperiment false (config "noq" inputs'.moq.packages.moq-cli "blest");
          packages.mermaid = nixnet.mkMermaid (config "quiche" inputs'.moq.packages.moq-cli null);
          packages.mermaid-svg = nixnet.mkMermaidSvg (config "quiche" inputs'.moq.packages.moq-cli null);
        };
    };
}
