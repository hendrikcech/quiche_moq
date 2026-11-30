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
          tosVideoDir = pkgs.fetchzip {
            url = "https://ftp.nluug.nl/pub/graphics/blender/demo/movies/ToS/ToS-4k-1920.mov.zip";
            hash = "sha256-d3wRk7jsJRlIKJXtslt/GlvL7esGXzKUkbIKA51WYp8=";
            stripRoot = false; # The archive contains the movie without a wrapper directory.
          };
          config = backend: moq: scheduler: let
            inherit (pkgs.lib) optional optionalAttrs optionalString;
            multipath = scheduler != null;
            edgeMoq = if multipath then "${inputs'.moq.packages.moq-cli-multipath}/bin/moq" else "moq";
            edgeFlags = optionalString multipath " --multipath --scheduler ${scheduler}";
          in {
            name = if multipath then "moq-mpquic-${scheduler}" else "moq-${backend}";
            workDir = "./results/${if multipath then "moq-mpquic-${scheduler}" else "moq-${backend}"}-{run}";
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
                    mkfifo /tmp/sv.mp4 /tmp/sa.mp4
                    ${edgeMoq} --backend ${backend} ${optionalString (backend == "noq") "--noq-insecure"}${edgeFlags} \
                      --connect https://1.0.0.2${optionalString multipath " --bind 1.0.0.1:0 --additional-path 3.0.0.1:4443=3.0.0.2:443"} \
                      --cache-depth 128 \
                      --sub "tos--video#filter=next-group-start" \
                      --sub "tos--audio#filter=next-group-start" \
                      --out "tos--video#file=/tmp/sv.mp4" \
                      --out "tos--audio#file=/tmp/sa.mp4"${optionalString multipath " >/tmp/moq-subscriber.log 2>&1"} &
                    trap 'kill "$!" 2>/dev/null || true${optionalString multipath "; wait \"$!\" 2>/dev/null || true; cat /tmp/moq-subscriber.log"}' EXIT
                    timeout 30s ffmpeg -nostdin -v error -xerror -abort_on empty_output_stream \
                      -i /tmp/sv.mp4 -i /tmp/sa.mp4 -map 0:v -map 1:a -t 2 -f null -
                    ${optionalString multipath ''
                      grep -Eq 'MPQUIC scheduler: ${scheduler}$' /tmp/moq-subscriber.log || {
                        echo "Subscriber did not report scheduler ${scheduler}" >&2
                        exit 1
                      }
                      grep -Eq 'MPQUIC path [^ ]+ established: 3\.0\.0\.1:[0-9]+ -> 3\.0\.0\.2:443$' /tmp/moq-subscriber.log || {
                        echo "Subscriber did not validate the second path" >&2
                        exit 1
                      }
                    ''}echo "Decoded audio and video through the MoQ relay"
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
                    mkfifo /tmp/pv.mp4 /tmp/pa.mp4
                    ffmpeg -nostdin -y -v error -xerror \
                      -stream_loop -1 -re -i ${tosVideoDir}/ToS-4k-1920.mov \
                      -map 0:v -c:v libx264 -preset ultrafast -g 25 -threads 1 \
                      -movflags empty_moov+default_base_moof+frag_keyframe -f mp4 /tmp/pv.mp4 \
                      -map 0:a -c:a aac -movflags empty_moov+default_base_moof \
                      -frag_duration 1000000 -f mp4 /tmp/pa.mp4 &
                    # Keep the group start and codec config when a whole fragment arrives at once.
                    moq --backend ${backend} --listen 443 \
                      --pub tos \
                      --cache-depth 128 \
                      --pub "tos--video#passive" \
                      --pub "tos--audio#passive" \
                      --in "tos--video#file=/tmp/pv.mp4" \
                      --in "tos--audio#file=/tmp/pa.mp4"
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
            duration = if leo then 120 else 2;
          in pkgs.lib.recursiveUpdate (pkgs.lib.recursiveUpdate (config "quiche" inputs'.moq.packages.moq-cli null) ({
            inherit name;
            workDir = "./results/${name}-{run}";
            workDirEnsureEmpty = true;
            nodePackages = [ inputs'.moq.packages.moq-cli pkgs.coreutils pkgs.ffmpeg-headless pkgs.python3 player ];
            postRun = ''
              # The publisher wrapper also drains the FFmpeg stats collector.
              timeout 15s ${pkgs.bash}/bin/bash -c 'while [ ! -f server/.done ]; do sleep 0.1; done' || {
                echo "measurement teardown did not complete for server" >&2
                exit 1
              }
              rm server/.done
              ${pkgs.lib.optionalString leo ''
                for node in client relay origin; do
                  ip netns exec "$node" ${pkgs.iproute2}/bin/tc -j -s qdisc show > "$node/qdisc.json"
                done
              ''}
              ${pkgs.python3}/bin/python3 ${./export.py} .
            '' + pkgs.lib.optionalString leo ''
              ${pkgs.python3}/bin/python3 ${./summary.py} .
            '';
            nodes.client.workDir = "client";
            nodes.relay.workDir = "relay";
            nodes.server.workDir = "server";
            postSetup = ''
              jail enter client ${pkgs.bash}/bin/bash -c 'mkdir -p qlog; mkfifo /tmp/sv.mp4 /tmp/sa.mp4'
            '';
            nodes.client.scripts = {
              moq.exec = ''
                export QLOGDIR="$PWD/qlog" MOQ_METRICS="$PWD/app.jsonl"
                exec moq --backend quiche --connect https://${if leo && !split then "2.0.0.2" else "1.0.0.2"} --cache-depth 128 \
                --sub "tos--video#filter=next-group-start" --sub "tos--audio#filter=next-group-start" \
                --out "tos--video#file=/tmp/sv.mp4" --out "tos--audio#file=/tmp/sa.mp4"
              '';
              main = {
                await = true;
                exec = ''
                  exec timeout ${toString (duration + 45)}s measure-player /tmp/sv.mp4 /tmp/sa.mp4 "$PWD/player.jsonl" ${toString duration}
                '';
              };
            };
            nodes.relay.scripts.main.exec =
              if leo && !split then ""
              else measureRelay "2.0.0.2";
            nodes.server.scripts.main.exec = ''
              export QLOGDIR="$PWD/qlog" MOQ_METRICS="$PWD/app.jsonl"
              mkdir -p "$QLOGDIR"
              mkfifo /tmp/pv.mp4 /tmp/pa.mp4 /tmp/video-enc /tmp/video-mux /tmp/audio-enc /tmp/audio-mux
              python3 ${./collect.py} "$PWD/source.jsonl" /tmp/video-enc /tmp/video-mux /tmp/audio-enc /tmp/audio-mux &
              collector=$!
              ffmpeg -nostdin -y -v error -xerror \
                -stream_loop -1 -re -i ${tosVideoDir}/ToS-4k-1920.mov \
                -map 0:v -c:v libx264 -preset ultrafast -g 25 -bf 0 -threads 1 \
                -stats_enc_post /tmp/video-enc -stats_enc_post_fmt '{n} {tb} {pts} {dts} {size} {key}' \
                -stats_mux_pre /tmp/video-mux -stats_mux_pre_fmt '{n} {tb} {pts} {dts} {size} {key}' \
                -movflags empty_moov+default_base_moof+frag_keyframe -f mp4 /tmp/pv.mp4 \
                -map 0:a -c:a aac \
                -stats_enc_post /tmp/audio-enc -stats_enc_post_fmt '{n} {tb} {pts} {dts} {size} {key}' \
                -stats_mux_pre /tmp/audio-mux -stats_mux_pre_fmt '{n} {tb} {pts} {dts} {size} {key}' \
                -movflags empty_moov+default_base_moof -frag_duration 1000000 -f mp4 /tmp/pa.mp4 &
              encoder=$!
              cleanup() {
                trap "" INT TERM
                kill -INT "$encoder" "$publisher" 2>/dev/null || true
                wait "$encoder" 2>/dev/null || true
                wait "$publisher" 2>/dev/null || true
                wait "$collector"
                touch .done
              }
              trap cleanup EXIT
              trap 'exit 0' INT TERM
              moq --backend quiche ${if leo then "--connect https://3.0.0.1" else "--listen 443"} --pub tos --cache-depth 128 \
                --pub "tos--video#passive" --pub "tos--audio#passive" \
                --in "tos--video#file=/tmp/pv.mp4" --in "tos--audio#file=/tmp/pa.mp4" &
              publisher=$!
              wait "$publisher"
            '';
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
          packages.default = nixnet.mkExperiment (config "quiche" inputs'.moq.packages.moq-cli null);
          packages.noq = nixnet.mkExperiment (config "noq" inputs'.moq.packages.moq-cli null);
          packages.noq-local = nixnet.mkExperiment (config "noq" inputs'.moq.packages.moq-cli-local-noq null);
          packages.measure = nixnet.mkExperiment measure;
          packages.measure-leo-direct = nixnet.mkExperiment (measurement "direct");
          packages.measure-leo-split = nixnet.mkExperiment (measurement "split");
          packages.mpquic-min-rtt = nixnet.mkExperiment (config "noq" inputs'.moq.packages.moq-cli "min-rtt");
          packages.mpquic-blest = nixnet.mkExperiment (config "noq" inputs'.moq.packages.moq-cli "blest");
          packages.mermaid = nixnet.mkMermaid (config "quiche" inputs'.moq.packages.moq-cli null);
          packages.mermaid-svg = nixnet.mkMermaidSvg (config "quiche" inputs'.moq.packages.moq-cli null);
        };
    };
}
