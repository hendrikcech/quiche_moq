{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-parts.url = "github:hercules-ci/flake-parts";
    nixnet.url = "github:birneee/nixnet";
    nix-run-remote.url = "github:birneee/nix-run-remote/e0f60eefbf7c0e3949d138d7c4462bc73f5ae5d4";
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
          tosVideoDir = pkgs.fetchzip {
            url = "https://ftp.nluug.nl/pub/graphics/blender/demo/movies/ToS/ToS-4k-1920.mov.zip";
            hash = "sha256-d3wRk7jsJRlIKJXtslt/GlvL7esGXzKUkbIKA51WYp8=";
            stripRoot = false; # The archive contains the movie without a wrapper directory.
          };
          workloads = import ./workloads/workloads.nix { inherit lib tosVideoDir; };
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
          movieOptions = lib.escapeShellArgs workloads.simplexEncoderArgs;
          muxOptions = lib.escapeShellArgs (workloads.ffmpegMuxArgs "/tmp/pv.mp4");
          cacheDepth = workloads.cacheDepth;
          relayCommand = command: upstream: duplex: ''
            ${command} --listen 443 ${
              lib.optionalString (upstream != null)
                "--connect 'https://${upstream}${lib.optionalString (!duplex) "#upstream"}'"
            } \
              ${lib.escapeShellArgs (workloads.relayMoqArgs duplex)}
          '';
          smoke = import ./experiments/smoke.nix {
            inherit
              pkgs
              cacheDepth
              movieOptions
              muxOptions
              relayCommand
              ;
          };
          multipath = import ./experiments/multipath.nix {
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
              nodes = [ "client" ] ++ map (link: link.to) links;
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
              ) links;
              segment = builtins.elemAt segments;
              path = segments;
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
              count >= 1 && count <= 254 && (lib.last links).to == "server"
            ) "A measurement topology must have 1–254 links ending at server";
            assert lib.assertMsg (
              lib.all (node: builtins.match "[a-z][a-z0-9_-]*" node != null) nodes
              && builtins.length (lib.unique nodes) == builtins.length nodes
            ) "Measurement topology node names must be distinct, shell-safe names";
            {
              clientNeighbor = (segment 0).right;
              serverAddress = (segment (count - 1)).right;
              inherit segments;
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
                        lib.optional (i > 0) (
                          interface left left.right left.left (lib.optionals (i <= count) (lib.take (i - 1) path))
                        )
                        ++ lib.optional (i < count) (interface right right.left right.right (lib.drop (i + 1) path))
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
            src = ./workloads/measure-player.c;
            dontUnpack = true;
            nativeBuildInputs = [ pkgs.pkg-config ];
            buildInputs = [ pkgs.ffmpeg-headless ];
            buildPhase = ''
              $CC $src -o measure-player $(pkg-config --cflags --libs libavformat libavcodec libavutil) -pthread
            '';
            installPhase = "install -Dm755 measure-player $out/bin/measure-player";
            meta.mainProgram = "measure-player";
          };
          remote = import ./remote.nix {
            inherit
              pkgs
              lib
              workloads
              player
              ;
            moq = moqPackages.moq-cli;
          };
          duration = 10;
          playerTimeout = duration + 45;
          play = seconds: "timeout ${toString (seconds + 45)}s measure-player";
          playerFiles = seconds: ''"''${args[@]}" /tmp/sv.mp4 "$PWD/player.jsonl" ${toString seconds}'';
          metricsEnv = ''
            export QLOGDIR="$PWD/qlog" MOQ_METRICS="$PWD/app.jsonl"
            mkdir -p "$QLOGDIR"
          '';
          encode = command: options: ''
            # Length-prefixed NALs keep encoder and fMP4 sample sizes equal for the exporter.
            ${command} ${lib.escapeShellArgs workloads.ffmpegCommonArgs} \
              ${lib.escapeShellArgs options} \
              ${
                lib.escapeShellArgs (
                  workloads.ffmpegStatsArgs {
                    encoder = "/tmp/video-enc";
                    mux = "/tmp/video-mux";
                  }
                )
              } \
              ${muxOptions}
          '';
          simplexWorkload = seconds: {
            playVideo = "exec ${play seconds} ${playerFiles seconds}";
            encoder = encode "exec ffmpeg" workloads.simplexEncoderArgs;
          };
          gamingWorkload =
            seconds:
            let
              playerTimeout = seconds + 45;
            in
            {
              clientMoqArgs = workloads.clientGamingArgs ++ [ "game--input#file=/tmp/input" ];
              serverMoqArgs = workloads.publisherGamingArgs ++ [ "game--input#file=/tmp/input" ];
              playVideo = ''
                trap 'kill "''${player_pid:-}" "''${probe_pid:-}" 2>/dev/null || true; touch .player-done' EXIT
                # Keep the publisher's input open while the final probes drain.
                exec 3<>/tmp/input
                ${play seconds} --profile live --probe-marker ${playerFiles seconds} &
                player_pid=$!
                until [[ -f .probe-ready ]]; do
                  if ! kill -0 "$player_pid" 2>/dev/null; then
                    echo "player stopped before the gaming measurement was ready" >&2
                    exit 1
                  fi
                  sleep 0.02
                done
                python3 ${./workloads/synthetic-input.py} probe /tmp/input probes.jsonl --duration ${toString (seconds - 2)} &
                probe_pid=$!
                wait "$probe_pid"
                wait "$player_pid"
              '';
              encoder = encode "ffmpeg" (workloads.gamingEncoderArgs "/tmp/video-raw") + ''
                touch .encoder-done
              '';
              serverScripts.renderer.exec = ''
                exec python3 ${./workloads/synthetic-input.py} render /tmp/input render.jsonl \
                  --stop-file .render-stop > /tmp/video-raw
              '';
              postSetup = ''
                jail enter client ${pkgs.coreutils}/bin/mkfifo /tmp/input
                jail enter server ${pkgs.coreutils}/bin/mkfifo /tmp/input /tmp/video-raw
              '';
              scripts = {
                drain-encoder = {
                  await = true;
                  exec = ''
                    timeout ${toString (playerTimeout + 5)}s ${pkgs.bash}/bin/bash -c '
                      until [[ -f client/.player-done ]]; do sleep 0.02; done
                    ' || {
                      echo "gaming client did not signal the end of playback" >&2
                      exit 1
                    }
                    # Drain the encoder while MoQ is still reading the MP4 FIFO.
                    touch server/.render-stop
                    timeout 15s ${pkgs.bash}/bin/bash -c '
                      until [[ -f server/.encoder-done ]]; do sleep 0.1; done
                    ' || {
                      echo "gaming video encoder did not drain successfully" >&2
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
            cp ${./reporting/connections.py} "$out/connections.py"
            cp ${./reporting/export.py} "$out/export.py"
            cp ${./reporting/summary.py} "$out/summary.py"
          '';
          reportRun = topology: ''
            for qlog in */qlog/*.sqlog */qlog/*.qlog; do
              if [[ -f "$qlog" ]]; then
                zstd -q --rm -- "$qlog"
              fi
            done
            cp ${topology} topology.json
            ${pkgs.python3}/bin/python3 ${reportScripts}/export.py .
            ${pkgs.python3}/bin/python3 ${reportScripts}/summary.py .
          '';
          netemSnapshot =
            network:
            let
              endpoints = lib.concatMap (link: [
                {
                  node = link.from;
                  inherit (link) iface;
                }
                {
                  node = link.to;
                  inherit (link) iface;
                }
              ]) network.segments;
              capture =
                endpoint:
                let
                  node = lib.escapeShellArg endpoint.node;
                  iface = lib.escapeShellArg endpoint.iface;
                in
                ''
                  qdisc=$(tc -n ${node} -j qdisc show dev ${iface})
                  printf '%s{"node":%s,"interface":%s,"qdisc":%s}' \
                    "$separator" ${lib.escapeShellArg (builtins.toJSON endpoint.node)} \
                    ${lib.escapeShellArg (builtins.toJSON endpoint.iface)} "$qdisc"
                  separator=,
                '';
            in
            ''
              {
                printf '{"endpoints":['
                separator=
                ${lib.concatMapStrings capture endpoints}
                printf ']}\n'
              } > netem.json
            '';
          measurementFor =
            seconds: recordNetem: sweepMetadata: name: network: split: duplex:
            let
              workload = (if duplex then gamingWorkload else simplexWorkload) seconds;
              clientPeer = if split then network.clientNeighbor else network.serverAddress;
              relay = upstream: metricsEnv + relayCommand "exec moq --backend quiche" upstream duplex;
              topology = pkgs.writeText "topology.json" (
                builtins.toJSON (
                  {
                    shared_clock = true;
                    connections =
                      if split then
                        network.physicalConnections
                      else
                        [
                          {
                            nodes = [
                              "server"
                              "client"
                            ];
                            physical_links = lib.concatMap (c: c.physical_links) network.physicalConnections;
                          }
                        ];
                  }
                  // lib.optionalAttrs recordNetem {
                    workload = "gaming";
                    mode = if split then "split" else "direct";
                    nodes = builtins.attrNames network.nodes;
                    links = map (
                      link:
                      {
                        from = link.from;
                        to = link.to;
                        interface = link.iface;
                        addresses = {
                          ${link.from} = link.left;
                          ${link.to} = link.right;
                        };
                      }
                      // lib.optionalAttrs (link.netem != null) { netem = link.netem; }
                    ) network.segments;
                  }
                  // sweepMetadata
                )
              );
            in
            {
              inherit name;
              inherit (network) veths;
              workDir = if recordNetem then "./artifacts" else "./results/${name}-{run}";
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
              ''
              + reportRun topology;
              postSetup = ''
                if (( $# )); then
                  printf '%s\0' "$@" > client/player-args
                fi
                jail enter client ${pkgs.coreutils}/bin/mkfifo /tmp/sv.mp4
                jail enter server ${pkgs.coreutils}/bin/mkfifo /tmp/pv.mp4 /tmp/video-enc /tmp/video-mux
              ''
              + (workload.postSetup or "")
              + network.warmup
              + lib.optionalString recordNetem (netemSnapshot network);
              scripts = workload.scripts or { };
              nodes = lib.recursiveUpdate network.nodes (
                {
                  client.scripts = {
                    moq.exec = metricsEnv + ''
                      exec moq --backend quiche --connect https://${clientPeer} --cache-depth ${toString cacheDepth} \
                        ${lib.escapeShellArgs workloads.clientBaseArgs} \
                        "tos--video#file=/tmp/sv.mp4" \
                        ${lib.escapeShellArgs (workload.clientMoqArgs or [ ])}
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
                      moq --backend quiche --listen 443 --cache-depth ${toString cacheDepth} \
                        ${lib.escapeShellArgs workloads.publisherBaseArgs} \
                        "tos--video#file=/tmp/pv.mp4" \
                        ${lib.escapeShellArgs (workload.serverMoqArgs or [ ])}
                    '';
                    ffmpeg.exec = workload.encoder;
                    collect.exec = ''
                      # Drain the stats FIFOs to EOF even if the jail launcher is stopped.
                      trap "" INT TERM
                      python3 ${./workloads/collect.py} "$PWD/source.jsonl" /tmp/video-enc /tmp/video-mux
                      touch .stats-done
                    '';
                  };
                }
                // lib.optionalAttrs split (
                  lib.mapAttrs (_: upstream: { scripts.main.exec = relay upstream; }) network.relayPeers
                )
              );
            };
          measurement = measurementFor duration false { };
          callMeasurement =
            name: network: split:
            let
              finalLink = lib.last network.segments;
              sfu = finalLink.from;
              legA = lib.init network.segments;
              sfuFromA = (lib.last legA).right;
              optionalRelays = builtins.removeAttrs network.relayPeers [ sfu ];
              relayStops = map (node: "${node}/.call-stop") (
                [ sfu ] ++ lib.optionals split (builtins.attrNames optionalRelays)
              );
              peer = side: endpoint: {
                scripts.main = {
                  await = true;
                  exec = ''
                    exec ${lib.getExe remote.remote-call-peer} "$PWD" ${toString duration} \
                      https://${endpoint} ${side} "$PWD/.call-stop"
                  '';
                };
              };
              relay = upstream: {
                scripts.main = {
                  await = true;
                  exec = ''
                    exec ${lib.getExe remote.remote-call-relay} "$PWD" ${toString duration} \
                      443 ${upstream} "$PWD/.call-stop"
                  '';
                };
              };
              topology = pkgs.writeText "topology.json" (
                builtins.toJSON {
                  workload = "call";
                  shared_clock = true;
                  mode = if split then "split" else "direct";
                  inherit sfu;
                  relay_chain = map (link: link.to) (lib.init legA);
                  connections =
                    if split then
                      network.physicalConnections
                    else
                      [
                        (builtins.head network.physicalConnections)
                        {
                          nodes = [
                            sfu
                            "client"
                          ];
                          physical_links = lib.concatMap (c: c.physical_links) (builtins.tail network.physicalConnections);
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
              testbedPackages = lib.mkOptionDefault [ pkgs.zstd ];
              postSetup = network.warmup;
              postRun = reportRun topology;
              scripts.finish-call = {
                await = true;
                exec = ''
                  timeout ${toString (playerTimeout + 5)}s ${pkgs.bash}/bin/bash -c '
                    until [[ -f client/.player-done && -f server/.player-done ]]; do sleep 0.05; done
                  ' || { echo "both call players did not finish" >&2; exit 1; }
                  touch client/.call-stop server/.call-stop
                  timeout 25s ${pkgs.bash}/bin/bash -c '
                    until [[ -f client/.call-done && -f server/.call-done ]]; do sleep 0.05; done
                  ' || { echo "both call encoders did not drain" >&2; exit 1; }
                  touch ${lib.escapeShellArgs relayStops}
                '';
              };
              nodes = lib.recursiveUpdate network.nodes (
                {
                  client = peer "a" (if split then network.clientNeighbor else sfuFromA);
                  server = peer "b" finalLink.left;
                  ${sfu} = relay "-";
                }
                // lib.optionalAttrs split (lib.mapAttrs (_: upstream: relay "https://${upstream}") optionalRelays)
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
                  (map
                    (
                      duplex:
                      let
                        workload = if duplex then "gaming" else "simplex";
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
                  ++ lib.optional (builtins.length links >= 2) (
                    let
                      target = "measure-${topology}-call-${mode}";
                    in
                    lib.nameValuePair target (
                      runExperiment false (callMeasurement "moq-${target}" network (mode == "split"))
                    )
                  )
                )
                [
                  "direct"
                  "split"
                ]
            )
          ) (import ./experiments/topologies.nix);
          sweepGrid = builtins.fromJSON (builtins.readFile ./sweep-grid.json);
          sweepNetem =
            delayUs: basisPoints:
            {
              extraArgs = [
                "delay"
                "${toString delayUs}us"
              ];
            }
            // lib.optionalAttrs (basisPoints > 0) {
              loss.random.percent = basisPoints / 100.0;
            };
          sweepNetwork =
            {
              rttMs,
              d1Pct,
              p1BasisPoints,
              p2BasisPoints,
            }:
            mkNetwork [
              {
                to = "relay";
                netem = sweepNetem (rttMs * d1Pct * 5) p1BasisPoints;
              }
              {
                to = "server";
                netem = sweepNetem (rttMs * (100 - d1Pct) * 5) p2BasisPoints;
              }
            ];
          pathSweep = import ./experiments/path-sweep.nix {
            inherit lib sweepGrid;
            mkSweepPackage =
              {
                name,
                mode,
                rttMs,
                d1Pct,
                p1BasisPoints,
                p2BasisPoints,
                duration,
              }:
              let
                network = sweepNetwork {
                  inherit
                    rttMs
                    d1Pct
                    p1BasisPoints
                    p2BasisPoints
                    ;
                };
                # NixNet uses the experiment name in helper script paths.
                experiment = measurementFor duration true {
                  sweep = {
                    rtt_ms = rttMs;
                    d1_pct = d1Pct;
                    p1_basis_points = p1BasisPoints;
                    p2_basis_points = p2BasisPoints;
                    duration_s = duration;
                  };
                } "moq-path-sweep" network (mode == "split") true;
                launcher = nixnet.mkExperiment experiment;
              in
              pkgs.writeShellScriptBin name ''
                exec ${lib.getExe launcher}
              '';
          };
        in
        {
          devShells.default = pkgs.mkShell {
            packages = [
              inputs'.nix-run-remote.packages.default
              pkgs.openssh
              pkgs.opentofu
              (pkgs.python3.withPackages (ps: [
                ps.matplotlib
                ps.polars
                ps.tqdm
              ]))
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
          // remote
          // measurements
          // pathSweep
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
                { to = "server"; }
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
            assert lib.hasInfix "--listen 443" direct.nodes.server.scripts.main.exec;
            assert !lib.hasInfix "--connect" direct.nodes.server.scripts.main.exec;
            pkgs.runCommand "measurement-chain" { } "touch $out";

          checks.path-sweep =
            let
              network = sweepNetwork {
                rttMs = 25;
                d1Pct = 50;
                p1BasisPoints = 10;
                p2BasisPoints = 0;
              };
              zeroDelay = sweepNetwork {
                rttMs = 25;
                d1Pct = 0;
                p1BasisPoints = 0;
                p2BasisPoints = 0;
              };
              metadata.sweep = {
                rtt_ms = 25;
                d1_pct = 50;
                p1_basis_points = 10;
                p2_basis_points = 0;
                duration_s = 20;
              };
              direct = measurementFor 20 true metadata "sweep-check-direct" network false true;
              split = measurementFor 20 true metadata "sweep-check-split" network true true;
              directMain = direct.nodes.client.scripts.main.exec;
            in
            assert lib.hasAttr "sweep-rtt-025ms_d1-010pct_p1-0p1pct-direct" pathSweep;
            assert lib.hasAttr "sweep-rtt-025ms_d1-010pct_p1-0p1pct-split" pathSweep;
            assert (sweepNetem 0 100).loss.random.percent == 1.0;
            assert !((sweepNetem 0 0) ? loss);
            assert network.veths.veth1.netem.loss.random.percent == 0.1;
            assert
              network.nodes.client.networking.interfaces.veth1.netem.extraArgs == [
                "delay"
                "6250us"
              ];
            assert
              network.nodes.relay.networking.interfaces.veth1.netem.extraArgs == [
                "delay"
                "6250us"
              ];
            assert
              network.nodes.relay.networking.interfaces.veth2.netem.extraArgs == [
                "delay"
                "6250us"
              ];
            assert !(network.veths.veth2.netem ? loss);
            assert
              zeroDelay.nodes.client.networking.interfaces.veth1.netem.extraArgs == [
                "delay"
                "0us"
              ];
            assert direct.workDir == "./artifacts" && direct.workDirEnsureEmpty;
            assert lib.hasInfix "timeout 65s" directMain && lib.hasInfix "--duration 18" directMain;
            assert lib.hasInfix "tc -n" direct.postSetup && lib.hasInfix "netem.json" direct.postSetup;
            assert !(direct.nodes.relay ? scripts) && split.nodes.relay ? scripts;
            assert lib.hasInfix "https://10.0.2.2" split.nodes.relay.scripts.main.exec;
            pkgs.runCommand "path-sweep" { } "touch $out";

          checks.call-chain =
            let
              baseline = callMeasurement "test-call-baseline" (mkNetwork [
                { to = "sfu"; }
                { to = "server"; }
              ]) true;
              network = mkNetwork [
                { to = "relay1"; }
                { to = "relay2"; }
                { to = "sfu"; }
                { to = "server"; }
              ];
              direct = callMeasurement "test-call-direct" network false;
              split = callMeasurement "test-call-split" network true;
            in
            assert lib.hasInfix "https://10.0.1.2 a" baseline.nodes.client.scripts.main.exec;
            assert lib.hasInfix "https://10.0.2.1 b" baseline.nodes.server.scripts.main.exec;
            assert direct.veths == split.veths;
            assert !(direct.nodes.relay1 ? scripts) && !(direct.nodes.relay2 ? scripts);
            assert lib.hasInfix "https://10.0.3.2 a" direct.nodes.client.scripts.main.exec;
            assert lib.hasInfix "https://10.0.1.2 a" split.nodes.client.scripts.main.exec;
            assert lib.hasInfix "https://10.0.2.2" split.nodes.relay1.scripts.main.exec;
            assert lib.hasInfix "https://10.0.3.2" split.nodes.relay2.scripts.main.exec;
            assert direct.nodes.sfu == split.nodes.sfu;
            assert direct.nodes.server == split.nodes.server;
            assert lib.hasInfix "443 -" split.nodes.sfu.scripts.main.exec;
            pkgs.runCommand "call-chain" { } "touch $out";

          checks.remote-process-group =
            pkgs.runCommand "remote-process-group"
              {
                nativeBuildInputs = [
                  pkgs.coreutils
                  pkgs.procps
                ];
              }
              ''
                worker_file=$(mktemp)
                ${pkgs.coreutils}/bin/timeout --signal=TERM --kill-after=10s 30s \
                  ${pkgs.bash}/bin/bash ${./test-role-group.sh} ${./kill-role-group.sh} "$worker_file" &
                check_pid=$!
                for ((i = 0; i < 100; i++)); do
                  [[ -s "$worker_file" ]] && break
                  kill -0 "$check_pid" 2>/dev/null || break
                  sleep 0.05
                done
                if [[ ! -s "$worker_file" ]]; then
                  echo "TERM-resistant worker did not start" >&2
                  kill -KILL -- "-$check_pid" 2>/dev/null || true
                  wait "$check_pid" 2>/dev/null || true
                  exit 1
                fi
                worker_pid=$(<"$worker_file")
                for ((i = 0; i < 150; i++)); do
                  state=$(ps -o stat= -p "$worker_pid" 2>/dev/null || true)
                  [[ -z "$state" || "$state" == Z* ]] && break
                  sleep 0.1
                done
                state=$(ps -o stat= -p "$worker_pid" 2>/dev/null || true)
                if [[ -n "$state" && "$state" != Z* ]]; then
                  echo "TERM-resistant worker survived the role-group kill" >&2
                  kill -KILL -- "-$check_pid" 2>/dev/null || true
                  exit 1
                fi
                set +e
                wait "$check_pid"
                status=$?
                set -e
                if (( status != 137 )); then
                  echo "expected the role group to receive SIGKILL, got $status" >&2
                  exit 1
                fi
                touch "$out"
              '';
        };
    };
}
