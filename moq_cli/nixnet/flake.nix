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
          inherit (pkgs) lib;
          nixnet = inputs'.nixnet.legacyPackages;
          moqPackages = inputs'.moq.packages;
          runExperiment =
            withPlayer: experiment:
            let
              stock = nixnet.mkExperiment experiment;
              # shortcut: NixNet drops extra args; remove once its launcher forwards them.
              launcher =
                if !withPlayer then
                  stock
                else
                  stock.overrideAttrs (old: {
                    installPhase = old.installPhase + ''
                      substituteInPlace "$out/bin/1-cli" \
                        --replace-fail '"$0" "$_RUN_NUM" || true' '"$0" "$_RUN_NUM" "''${@:2}" || true' \
                        --replace-fail '/2-launch-testbed-jail"' '/2-launch-testbed-jail" "''${@:2}"'
                      substituteInPlace "$out/bin/2-launch-testbed-jail" \
                        --replace-fail '/3-run-testbed"' '/3-run-testbed" "$@"'
                    '';
                  });
            in
            pkgs.writeShellScriptBin experiment.name ''
              set -e
              ${lib.optionalString withPlayer ''
                if [[ "$#" == 1 && "$1" == --help ]]; then
                  exec ${lib.getExe player} --help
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
              exec ${lib.getExe launcher} "$@"
            '';
          tosVideoDir = pkgs.fetchzip {
            url = "https://ftp.nluug.nl/pub/graphics/blender/demo/movies/ToS/ToS-4k-1920.mov.zip";
            hash = "sha256-d3wRk7jsJRlIKJXtslt/GlvL7esGXzKUkbIKA51WYp8=";
            stripRoot = false; # The archive contains the movie without a wrapper directory.
          };
          movieOptions = ''
            -stream_loop -1 -re -i ${tosVideoDir}/ToS-4k-1920.mov \
            -map 0:v:0 -c:v libx264 -preset ultrafast -g 20 -bf 0 -threads 1'';
          muxOptions = "-movflags empty_moov+default_base_moof+frag_every_frame -flush_packets 1 -f mp4 /tmp/pv.mp4";
          cacheDepth = 512;
          relayCommand = command: upstream: duplex: ''
            ${command} --listen 443 ${
              lib.optionalString (upstream != null)
                "--connect 'https://${upstream}${lib.optionalString (!duplex) "#upstream"}'"
            } \
              --relay-namespace "tos--*" ${lib.optionalString duplex ''--relay-namespace "game--*"''} --sub "*" --pub "*" \
              --cache-max-obj 1048576 --cache-avg-obj 65536 --cache-depth ${toString cacheDepth}
          '';
          smoke = import ./smoke.nix {
            inherit
              pkgs
              cacheDepth
              movieOptions
              muxOptions
              relayCommand
              ;
          };
          multipath = import ./multipath.nix {
            inherit
              pkgs
              cacheDepth
              runExperiment
              relayCommand
              ;
            base = smoke "noq" moqPackages.moq-cli;
            multipathMoq = moqPackages.moq-cli-multipath;
          };

          mkNetwork =
            links:
            let
              count = builtins.length links;
              nodes = [ "client" ] ++ map (link: link.to) links ++ [ "server" ];
              segments = lib.imap0 (
                i: link:
                let
                  number = toString (i + 1);
                  subnet = "10.0.${number}";
                in
                {
                  iface = "veth${number}";
                  from = builtins.elemAt nodes i;
                  inherit (link) to;
                  netem = link.netem or null;
                  network = "${subnet}.0";
                  left = "${subnet}.1";
                  right = "${subnet}.2";
                }
              ) (links ++ [ { to = "server"; } ]);
              segment = builtins.elemAt segments;
              path = lib.take count segments;
              interface =
                link: address: via: destinations:
                lib.nameValuePair link.iface (
                  {
                    ipv4.addresses = [
                      {
                        inherit address;
                        prefixLength = 24;
                      }
                    ];
                    ipv4.routes = map (destination: {
                      address = destination.network;
                      prefixLength = 24;
                      inherit via;
                    }) destinations;
                  }
                  // lib.optionalAttrs (link.netem ? extraArgs) { netem.extraArgs = link.netem.extraArgs; }
                );
            in
            assert lib.assertMsg (
              count >= 1 && count <= 254 && (lib.last links).to == "origin"
            ) "A measurement topology must have 1–254 links ending at origin";
            assert lib.assertMsg (
              lib.all (node: builtins.match "[a-z][a-z0-9_-]*" node != null) nodes
              && builtins.length (lib.unique nodes) == builtins.length nodes
            ) "Measurement topology node names must be distinct, shell-safe names";
            {
              clientNeighbor = (segment 0).right;
              originAddress = (segment (count - 1)).right;
              originLocal = (segment count).left;
              physicalConnections = map (link: {
                nodes = [
                  link.to
                  link.from
                ];
                physical_links = [ "${link.to}--${link.from}" ];
              }) (lib.reverseList segments);
              relayPeers = builtins.listToAttrs (
                lib.imap0 (i: link: lib.nameValuePair link.to (segment (i + 1)).right) (lib.init links)
              );
              # Netem loss bursts advance per packet, so sparse ARP and QUIC retries
              # can time out without sending enough packets to get through a startup burst.
              warmup = lib.concatMapStrings (
                link:
                lib.optionalString (link.netem ? loss.state) ''
                  # Resolve the veth peers without ARP, which backs off during a loss burst.
                  read -r _ _ left_mac _ <<< "$(ip -n ${link.from} -br link show dev ${link.iface})"
                  read -r _ _ right_mac _ <<< "$(ip -n ${link.to} -br link show dev ${link.iface})"
                  ip -n ${link.from} neigh replace ${link.right} lladdr "$right_mac" nud permanent dev ${link.iface}
                  ip -n ${link.to} neigh replace ${link.left} lladdr "$left_mac" nud permanent dev ${link.iface}
                  # Advance the packet-based loss model in both directions before QUIC starts.
                  ip netns exec ${link.from} ${pkgs.iputils}/bin/ping -nq -I ${link.iface} -c 1 -i 0.02 -w 5 ${link.right} || {
                    echo "burst-loss link warm-up failed: ${link.from} -> ${link.to}" >&2
                    exit 1
                  }
                ''
              ) path;
              veths = builtins.listToAttrs (
                map (
                  link:
                  lib.nameValuePair link.iface {
                    netem = if link.netem == null then null else builtins.removeAttrs link.netem [ "extraArgs" ];
                    a.node = link.from;
                    b.node = link.to;
                  }
                ) segments
              );
              nodes = builtins.listToAttrs (
                lib.imap0 (
                  i: node:
                  let
                    left = segment (i - 1);
                    right = segment i;
                  in
                  lib.nameValuePair node (
                    {
                      workDir = node;
                      networking.interfaces = builtins.listToAttrs (
                        # The producer's local subnet is not routed through the chain.
                        lib.optional (i > 0) (
                          interface left left.right left.left (lib.optionals (i <= count) (lib.take (i - 1) path))
                        )
                        ++ lib.optional (i <= count) (interface right right.left right.right (lib.drop (i + 1) path))
                      );
                    }
                    // lib.optionalAttrs (i > 0 && i < count) {
                      sysctl."net.ipv4.ip_forward" = 1;
                    }
                  )
                ) nodes
              );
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
          duration = 10;
          playerTimeout = duration + 45;
          play = "timeout ${toString playerTimeout}s measure-player";
          playerFiles = ''"''${args[@]}" /tmp/sv.mp4 "$PWD/player.jsonl" ${toString duration}'';
          metricsEnv = ''
            export QLOGDIR="$PWD/qlog" MOQ_METRICS="$PWD/app.jsonl"
            mkdir -p "$QLOGDIR"
          '';
          encode = command: options: ''
            # Length-prefixed NALs keep encoder and fMP4 sample sizes equal for the exporter.
            ${command} -nostdin -y -v error -xerror \
              ${options} \
              -stats_enc_post /tmp/video-enc -stats_enc_post_fmt '{n} {tb} {pts} {dts} {size} {key}' \
              -stats_mux_pre /tmp/video-mux -stats_mux_pre_fmt '{n} {tb} {pts} {dts} {size} {key}' \
              ${muxOptions}
          '';
          simplexWorkload = {
            playVideo = "exec ${play} ${playerFiles}";
            encoder = encode "exec ffmpeg" movieOptions;
          };
          duplexWorkload = {
            clientMoqArgs = ''--pub game --pub "game--input#passive&datagram" --in "game--input#file=/tmp/input"'';
            serverMoqArgs = ''--sub "game--input#filter=next-group-start" --out "game--input#file=/tmp/input"'';
            playVideo = ''
              trap 'kill "''${player_pid:-}" "''${probe_pid:-}" 2>/dev/null || true; touch .player-done' EXIT
              # Keep the publisher's input open while the final probes drain.
              exec 3<>/tmp/input
              ${play} --profile live --probe-marker ${playerFiles} &
              player_pid=$!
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
            '';
            encoder =
              encode "ffmpeg" ''
                -f rawvideo -pixel_format gray -video_size 1280x720 -framerate 60 -i /tmp/video-raw \
                -map 0:v:0 -c:v libx264 -preset ultrafast -tune zerolatency -g 60 -sc_threshold 0 -bf 0 \
                -pix_fmt yuv420p -b:v 6M -maxrate 8M -bufsize 2M -threads 2 -x264-params annexb=0''
              + ''
                touch .encoder-done
              '';
            serverScripts.renderer.exec = ''
              exec python3 ${./synthetic-input.py} render /tmp/input render.jsonl \
                --stop-file .render-stop > /tmp/video-raw
            '';
            postSetup = ''
              jail enter client ${pkgs.coreutils}/bin/mkfifo /tmp/input
              jail enter server ${pkgs.coreutils}/bin/mkfifo /tmp/input /tmp/video-raw
              client_clock=$(jail enter client ${pkgs.coreutils}/bin/readlink /proc/self/ns/time)
              server_clock=$(jail enter server ${pkgs.coreutils}/bin/readlink /proc/self/ns/time)
              if [[ -z "$client_clock" || "$client_clock" != "$server_clock" ]]; then
                echo "client and server do not share a monotonic clock" >&2
                exit 1
              fi
            '';
            scripts = {
              drain-encoder = {
                await = true;
                exec = ''
                  timeout ${toString (playerTimeout + 5)}s ${pkgs.bash}/bin/bash -c '
                    until [[ -f client/.player-done ]]; do sleep 0.02; done
                  ' || {
                    echo "duplex client did not signal the end of playback" >&2
                    exit 1
                  }
                  # Drain the encoder while MoQ is still reading the MP4 FIFO.
                  touch server/.render-stop
                  timeout 15s ${pkgs.bash}/bin/bash -c '
                    until [[ -f server/.encoder-done ]]; do sleep 0.1; done
                  ' || {
                    echo "duplex video encoder did not drain successfully" >&2
                    exit 1
                  }
                  rm client/.player-done server/.render-stop server/.encoder-done
                '';
              };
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
          };
          reportScripts = pkgs.runCommand "moq-measure-reporting" { } ''
            mkdir -p "$out"
            cp ${./connections.py} "$out/connections.py"
            cp ${./export.py} "$out/export.py"
            cp ${./summary.py} "$out/summary.py"
          '';
          measurement =
            name: network: split: duplex:
            let
              workload = if duplex then duplexWorkload else simplexWorkload;
              clientPeer = if split then network.clientNeighbor else network.originAddress;
              relay = upstream: metricsEnv + relayCommand "exec moq --backend quiche" upstream duplex;
              topology = pkgs.writeText "topology.json" (
                builtins.toJSON {
                  shared_clock = true;
                  connections =
                    if split then
                      network.physicalConnections
                    else
                      [
                        (lib.head network.physicalConnections)
                        {
                          nodes = [
                            "origin"
                            "client"
                          ];
                          physical_links = lib.concatMap (c: c.physical_links) (lib.tail network.physicalConnections);
                        }
                      ];
                }
              );
            in
            {
              inherit name;
              inherit (network) veths;
              workDir = "./results/${name}-{run}";
              workDirEnsureEmpty = true;
              nodePackages = [
                moqPackages.moq-cli
                pkgs.coreutils
                pkgs.ffmpeg-headless
                pkgs.python3
                player
              ];
              testbedPackages = lib.mkOptionDefault [ pkgs.zstd ];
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
                cp ${topology} topology.json
                ${pkgs.python3}/bin/python3 ${reportScripts}/export.py .
                ${pkgs.python3}/bin/python3 ${reportScripts}/summary.py .
              '';
              postSetup = ''
                if (( $# )); then
                  printf '%s\0' "$@" > client/player-args
                fi
                jail enter client ${pkgs.coreutils}/bin/mkfifo /tmp/sv.mp4
                jail enter server ${pkgs.coreutils}/bin/mkfifo /tmp/pv.mp4 /tmp/video-enc /tmp/video-mux
              ''
              + (workload.postSetup or "")
              + network.warmup;
              scripts = workload.scripts or { };
              nodes = lib.recursiveUpdate network.nodes (
                {
                  origin.scripts.main.exec = relay null;
                  client.scripts = {
                    moq.exec = metricsEnv + ''
                      exec moq --backend quiche --connect https://${clientPeer} --cache-depth ${toString cacheDepth} \
                        --sub "tos--video#filter=next-group-start" \
                        --out "tos--video#file=/tmp/sv.mp4" ${workload.clientMoqArgs or ""}
                    '';
                    main = {
                      await = true;
                      exec = ''
                        args=()
                        if [[ -f player-args ]]; then
                          mapfile -d "" -t args < player-args
                        fi
                        ${workload.playVideo}
                      '';
                    };
                  };
                  server.scripts = (workload.serverScripts or { }) // {
                    main.exec = metricsEnv + ''
                      # The jail launcher can exit before MoQ finishes flushing its qlog.
                      trap ':' INT TERM
                      trap 'touch .moq-done' EXIT
                      moq --backend quiche --connect https://${network.originLocal} --pub tos --cache-depth ${toString cacheDepth} \
                        --pub "tos--video#passive" \
                        --in "tos--video#file=/tmp/pv.mp4" ${workload.serverMoqArgs or ""}
                    '';
                    ffmpeg.exec = workload.encoder;
                    collect.exec = ''
                      # Drain the stats FIFOs to EOF even if the jail launcher is stopped.
                      trap "" INT TERM
                      python3 ${./collect.py} "$PWD/source.jsonl" /tmp/video-enc /tmp/video-mux
                      touch .stats-done
                    '';
                  };
                }
                // lib.optionalAttrs split (
                  lib.mapAttrs (_: upstream: { scripts.main.exec = relay upstream; }) network.relayPeers
                )
              );
            };
          measurements = lib.concatMapAttrs (
            topology: links:
            let
              network = mkNetwork links;
            in
            assert lib.assertMsg (
              builtins.match "[a-z0-9]+(-[a-z0-9]+)*" topology != null
            ) "Use lowercase letters, digits and hyphens in measurement topology names";
            builtins.listToAttrs (
              lib.concatMap
                (
                  mode:
                  map
                    (
                      duplex:
                      let
                        workload = if duplex then "duplex" else "simplex";
                        target = "measure-${topology}-${workload}-${mode}";
                      in
                      lib.nameValuePair target (
                        runExperiment true (measurement "moq-${target}" network (mode == "split") duplex)
                      )
                    )
                    [
                      false
                      true
                    ]
                )
                [
                  "direct"
                  "split"
                ]
            )
          ) (import ./topologies.nix);
        in
        {
          devShells.default = pkgs.mkShell {
            packages = [
              pkgs.python3
              pkgs.zstd
            ];
          };
          packages = {
            default = runExperiment false (smoke "quiche" moqPackages.moq-cli);
            noq = runExperiment false (smoke "noq" moqPackages.moq-cli);
            noq-local = runExperiment false (smoke "noq" moqPackages.moq-cli-local-noq);
            measure-player = player;
            mermaid = nixnet.mkMermaid (smoke "quiche" moqPackages.moq-cli);
            mermaid-svg = nixnet.mkMermaidSvg (smoke "quiche" moqPackages.moq-cli);
          }
          // measurements
          // multipath;
          checks.measurement-chain =
            let
              jitter = [
                "delay"
                "8ms"
                "4ms"
                "distribution"
                "normal"
              ];
              network = mkNetwork [
                {
                  to = "relay1";
                  netem = {
                    delayMs = 8;
                    loss.state = {
                      p13 = 0.1;
                      p31 = 10;
                    };
                  };
                }
                {
                  to = "relay2";
                  netem = {
                    extraArgs = jitter;
                    loss.random.percent = 0.05;
                  };
                }
                { to = "origin"; }
              ];
              direct = measurement "test-direct" network false false;
              split = measurement "test-split" network true true;
              sameNetwork = lib.all (node: direct.nodes.${node}.networking == split.nodes.${node}.networking) (
                builtins.attrNames network.nodes
              );
            in
            assert direct.veths == split.veths && sameNetwork;
            assert direct.veths.veth2.netem == { loss.random.percent = 0.05; };
            assert lib.all (run: lib.hasInfix "ip -n client neigh replace 10.0.1.2" run.postSetup) [
              direct
              split
            ];
            assert !lib.hasInfix "ip -n relay1 neigh replace 10.0.2.2" split.postSetup;
            assert lib.all (node: direct.nodes.${node}.networking.interfaces.veth2.netem.extraArgs == jitter) [
              "relay1"
              "relay2"
            ];
            assert
              direct.nodes.relay1.networking.interfaces.veth2.ipv4.routes == [
                {
                  address = "10.0.3.0";
                  prefixLength = 24;
                  via = "10.0.2.2";
                }
              ];
            assert
              direct.nodes.relay2.networking.interfaces.veth2.ipv4.routes == [
                {
                  address = "10.0.1.0";
                  prefixLength = 24;
                  via = "10.0.2.1";
                }
              ];
            assert !(direct.nodes.relay1 ? scripts) && !(direct.nodes.relay2 ? scripts);
            assert lib.hasInfix "https://10.0.3.2" direct.nodes.client.scripts.moq.exec;
            assert lib.hasInfix "https://10.0.1.2" split.nodes.client.scripts.moq.exec;
            assert lib.hasInfix "https://10.0.2.2" split.nodes.relay1.scripts.main.exec;
            assert lib.hasInfix "https://10.0.3.2" split.nodes.relay2.scripts.main.exec;
            pkgs.runCommand "measurement-chain" { } "touch $out";
        };
    };
}
