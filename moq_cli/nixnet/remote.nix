{
  pkgs,
  lib,
  moq,
  player,
  workloads,
}:
let
  commonRuntimeInputs = [
    moq
    pkgs.coreutils
    pkgs.gnugrep
  ];
  runtime = pkgs.writeShellScript "moq-remote-runtime" ''
    set -euo pipefail
    source ${./kill-role-group.sh}
    role=$1
    RUN_DIR=$2
    DURATION=$((10#$3))
    shift 3

    mkdir -p -- "$RUN_DIR"
    cd -- "$RUN_DIR"
    RUN_DIR=$(pwd -P)
    mkdir -p -- "$RUN_DIR/qlog"
    export MOQ_METRICS="$RUN_DIR/app.jsonl" QLOGDIR="$RUN_DIR/qlog" RUST_LOG=info

    scratch=$(mktemp -d /tmp/moq-nixnet.XXXXXXXX)
    moq_pid=
    renderer_pid=
    encoder_pid=
    collector_pid=
    player_pid=
    probe_pid=
    # timeout owns the role process group; its child Bash inherits that PGID.
    role_group=$PPID
    cleanup() {
      local pid live=0
      for pid in "$probe_pid" "$player_pid" "$renderer_pid" "$encoder_pid" "$collector_pid" "$moq_pid"; do
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
          live=1
          kill -TERM "$pid" 2>/dev/null || true
        fi
      done
      if (( live )); then
        kill_role_group_after_grace "$role_group"
      fi
      rm -rf -- "$scratch"
    }
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    start_moq() {
      moq --backend quiche "$@" </dev/null >"$RUN_DIR/moq.log" 2>&1 &
      moq_pid=$!
    }

    wait_listener() {
      local port=$1 i
      for ((i = 0; i < 600; i++)); do
        if grep -Fqs "listening on 0.0.0.0:$port" "$RUN_DIR/moq.log"; then
          return 0
        fi
        if ! kill -0 "$moq_pid" 2>/dev/null; then
          wait "$moq_pid" || true
          echo "MoQ exited before listening; see $RUN_DIR/moq.log" >&2
          return 1
        fi
        sleep 0.05
      done
      echo "MoQ did not listen on port $port; see $RUN_DIR/moq.log" >&2
      return 1
    }

    stop_moq() {
      local i
      if kill -0 "$moq_pid" 2>/dev/null; then
        kill -TERM "$moq_pid" 2>/dev/null || true
        for ((i = 0; i < 100; i++)); do
          kill -0 "$moq_pid" 2>/dev/null || break
          sleep 0.1
        done
        kill -KILL "$moq_pid" 2>/dev/null || true
      fi
      wait "$moq_pid" || true
      moq_pid=
    }

    stdin_is_open() {
      local status
      if IFS= read -r -t 0.1; then
        return 0
      else
        status=$?
      fi
      (( status > 128 ))
    }

    wait_for_eof_or_exit() {
      local worker pid name
      while :; do
        for worker in "$@"; do
          pid=''${worker%%:*}
          name=''${worker#*:}
          if ! kill -0 "$pid" 2>/dev/null; then
            wait "$pid" || true
            echo "$name exited before controller EOF" >&2
            return 1
          fi
        done
        if ! stdin_is_open; then return 0; fi
        sleep 0.05
      done
    }

    case "$role" in
      publisher)
        port=$1
        cd -- "$scratch"
        mkfifo pv.mp4 video-raw video-enc video-mux input
        python3 ${./workloads/collect.py} "$RUN_DIR/source.jsonl" video-enc video-mux \
          </dev/null >"$RUN_DIR/collector.log" 2>&1 &
        collector_pid=$!
        start_moq --listen "$port" --cache-depth ${toString workloads.cacheDepth} \
          ${lib.escapeShellArgs workloads.publisherBaseArgs} \
          "tos--video#file=pv.mp4" \
          ${lib.escapeShellArgs workloads.publisherGamingArgs} \
          "game--input#file=input"
        wait_listener "$port"
        python3 ${./workloads/synthetic-input.py} render input "$RUN_DIR/render.jsonl" \
          --stop-file "$RUN_DIR/.render-stop" >video-raw 2>"$RUN_DIR/renderer.log" </dev/null &
        renderer_pid=$!
        ffmpeg \
          ${lib.escapeShellArgs workloads.ffmpegCommonArgs} \
          ${lib.escapeShellArgs (workloads.gamingEncoderArgs "video-raw")} \
          ${
            lib.escapeShellArgs (
              workloads.ffmpegStatsArgs {
                encoder = "video-enc";
                mux = "video-mux";
              }
            )
          } \
          ${lib.escapeShellArgs (workloads.ffmpegMuxArgs "pv.mp4")} \
          </dev/null >"$RUN_DIR/ffmpeg.log" 2>&1 &
        encoder_pid=$!
        if ! wait_for_eof_or_exit \
          "$moq_pid:MoQ" "$renderer_pid:renderer" "$encoder_pid:encoder" "$collector_pid:collector"; then
          exit 1
        fi
        touch -- "$RUN_DIR/.render-stop"
        drain_deadline=$((SECONDS + 15))
        while kill -0 "$renderer_pid" 2>/dev/null \
          || kill -0 "$encoder_pid" 2>/dev/null \
          || kill -0 "$collector_pid" 2>/dev/null; do
          if (( SECONDS >= drain_deadline )); then
            echo "publisher did not drain its renderer, encoder, and collector" >&2
            exit 1
          fi
          sleep 0.1
        done
        wait "$renderer_pid"
        renderer_pid=
        wait "$encoder_pid"
        encoder_pid=
        wait "$collector_pid"
        collector_pid=
        stop_moq
        ;;

      relay)
        port=$1
        upstream=$2
        start_moq --listen "$port" --connect "$upstream" \
          ${lib.escapeShellArgs (workloads.relayMoqArgs true)}
        wait_listener "$port"
        if ! wait_for_eof_or_exit "$moq_pid:MoQ"; then exit 1; fi
        stop_moq
        ;;

      call-relay)
        port=$1
        stop_file=$3
        connect=()
        if [[ "$2" != - ]]; then connect=(--connect "$2"); fi
        start_moq --listen "$port" "''${connect[@]}" ${lib.escapeShellArgs workloads.callRelayArgs}
        wait_listener "$port"
        if [[ "$stop_file" == - ]]; then
          wait_for_eof_or_exit "$moq_pid:MoQ"
        else
          until [[ -f "$stop_file" ]]; do
            if ! kill -0 "$moq_pid" 2>/dev/null; then
              wait "$moq_pid" || true
              echo "call relay exited before teardown; see $RUN_DIR" >&2
              exit 1
            fi
            sleep 0.05
          done
        fi
        stop_moq
        ;;

      call-peer)
        peer=$1
        side=$2
        stop_file=$3
        cd -- "$scratch"
        mkfifo publish.mp4 play.mp4 video-enc video-mux encoder-control
        if [[ "$side" == a ]]; then
          other=b
          media_args=(${lib.escapeShellArgs (workloads.callPeerArgs "a" "b")})
        else
          other=a
          media_args=(${lib.escapeShellArgs (workloads.callPeerArgs "b" "a")})
        fi
        python3 ${./workloads/collect.py} --track "peer-$side--video" "$RUN_DIR/source.jsonl" \
          video-enc video-mux </dev/null >"$RUN_DIR/collector.log" 2>&1 &
        collector_pid=$!
        start_moq --connect "$peer" "''${media_args[@]}"
        # Give FFmpeg its own control input so 'q' drains it without taking the controller's stdin.
        exec 3<>encoder-control
        ffmpeg ${lib.escapeShellArgs workloads.ffmpegCommonArgs} -stdin \
          ${lib.escapeShellArgs workloads.callEncoderArgs} ${
            lib.escapeShellArgs (
              workloads.ffmpegStatsArgs {
                encoder = "video-enc";
                mux = "video-mux";
              }
            )
          } ${lib.escapeShellArgs (workloads.ffmpegMuxArgs "publish.mp4")} \
          <&3 3>&- >"$RUN_DIR/ffmpeg.log" 2>&1 &
        encoder_pid=$!
        timeout --foreground --signal=TERM --kill-after=5s "$((DURATION + 45))s" \
          measure-player --profile live --track "peer-$other--video" play.mp4 "$RUN_DIR/player.jsonl" "$DURATION" \
          </dev/null 3>&- >"$RUN_DIR/player.log" 2>&1 &
        player_pid=$!
        while :; do
          for worker in "$moq_pid:MoQ" "$encoder_pid:encoder" "$collector_pid:collector"; do
            pid=''${worker%%:*}
            if ! kill -0 "$pid" 2>/dev/null; then
              wait "$pid" || true
              echo "''${worker#*:} exited before both call players finished; see $RUN_DIR" >&2
              exit 1
            fi
          done
          if [[ -n "$player_pid" ]] && ! kill -0 "$player_pid" 2>/dev/null; then
            wait "$player_pid"
            player_pid=
            touch "$RUN_DIR/.player-done"
          fi
          if [[ "$stop_file" == - ]]; then
            if ! stdin_is_open; then break; fi
          elif [[ -f "$stop_file" ]]; then
            break
          fi
          sleep 0.05
        done
        if [[ -n "$player_pid" ]]; then
          echo "controller stopped the call before playback finished" >&2
          exit 1
        fi
        printf 'q\n' >&3
        exec 3>&-
        drain_deadline=$((SECONDS + 12))
        while kill -0 "$encoder_pid" 2>/dev/null || kill -0 "$collector_pid" 2>/dev/null; do
          if (( SECONDS >= drain_deadline )); then
            echo "call encoder or collector did not drain; see $RUN_DIR" >&2
            exit 1
          fi
          sleep 0.05
        done
        wait "$encoder_pid"
        encoder_pid=
        wait "$collector_pid"
        collector_pid=
        stop_moq
        touch "$RUN_DIR/.call-done"
        ;;

      client)
        peer=$1
        cd -- "$scratch"
        mkfifo input video
        exec 3<>input
        moq --backend quiche --connect "$peer" --cache-depth ${toString workloads.cacheDepth} \
          ${lib.escapeShellArgs workloads.clientBaseArgs} \
          "tos--video#file=video" \
          ${lib.escapeShellArgs workloads.clientGamingArgs} \
          "game--input#file=input" \
          </dev/null >"$RUN_DIR/moq.log" 2>&1 &
        moq_pid=$!
        timeout --foreground --signal=TERM --kill-after=5s "$((DURATION + 45))s" \
          measure-player --profile live --probe-marker video "$RUN_DIR/player.jsonl" "$DURATION" \
          </dev/null >"$RUN_DIR/player.log" 2>&1 &
        player_pid=$!
        while [[ ! -f "$RUN_DIR/.probe-ready" ]]; do
          if ! kill -0 "$moq_pid" 2>/dev/null; then
            wait "$moq_pid" || true
            echo "MoQ client stopped before the gaming measurement was ready" >&2
            exit 1
          fi
          if ! kill -0 "$player_pid" 2>/dev/null; then
            wait "$player_pid" || true
            echo "player stopped before the gaming measurement was ready" >&2
            exit 1
          fi
          if ! stdin_is_open; then
            echo "controller closed the client input before probe readiness" >&2
            exit 1
          fi
          sleep 0.02
        done
        python3 ${./workloads/synthetic-input.py} probe input "$RUN_DIR/probes.jsonl" \
          --duration "$((DURATION - 2))" </dev/null >"$RUN_DIR/probe.log" 2>&1 &
        probe_pid=$!
        probe_done=0
        player_done=0
        while (( !probe_done || !player_done )); do
          if ! kill -0 "$moq_pid" 2>/dev/null; then
            wait "$moq_pid" || true
            echo "MoQ client stopped during the gaming measurement" >&2
            exit 1
          fi
          if (( !probe_done )) && ! kill -0 "$probe_pid" 2>/dev/null; then
            if ! wait "$probe_pid"; then
              echo "probe generation failed" >&2
              exit 1
            fi
            probe_pid=
            probe_done=1
          fi
          if (( !player_done )) && ! kill -0 "$player_pid" 2>/dev/null; then
            if ! wait "$player_pid"; then
              echo "player measurement failed" >&2
              exit 1
            fi
            player_pid=
            player_done=1
          fi
          if ! stdin_is_open; then
            echo "controller closed the client input during the gaming measurement" >&2
            exit 1
          fi
          sleep 0.05
        done
        exec 3>&-
        stop_moq
        ;;

      *)
        echo "unknown remote role: $role" >&2
        exit 2
        ;;
    esac
  '';

  mkRole =
    name: role: count: roleInputs:
    let
      runtimePath = lib.makeBinPath (commonRuntimeInputs ++ roleInputs);
    in
    pkgs.writeShellScriptBin name ''
      set -euo pipefail
      export PATH=${runtimePath}:$PATH
      if (( $# != ${toString count} )); then
        echo "usage: ${name} RUN_DIR SECONDS ${
          if role == "publisher" then
            "PORT"
          else if role == "relay" then
            "PORT UPSTREAM_HTTPS_URL"
          else if role == "call-relay" then
            "PORT UPSTREAM_HTTPS_URL_OR_DASH STOP_FILE_OR_DASH"
          else if role == "call-peer" then
            "PEER_HTTPS_URL a|b STOP_FILE_OR_DASH"
          else
            "PEER_HTTPS_URL"
        }" >&2
        exit 2
      fi
      RUN_DIR=$1
      DURATION=$2
      if [[ "$RUN_DIR" != /* ]]; then
        echo "RUN_DIR must be absolute" >&2
        exit 2
      fi
      if [[ ! "$DURATION" =~ ^[0-9]{1,3}$ ]] || (( 10#$DURATION < 4 || 10#$DURATION > 300 )); then
        echo "SECONDS must be an integer from 4 through 300" >&2
        exit 2
      fi
      DURATION=$((10#$DURATION))
      ${lib.optionalString (role != "client" && role != "call-peer") ''
        PORT=$3
        if [[ ! "$PORT" =~ ^[0-9]{1,5}$ ]] || (( 10#$PORT < 1 || 10#$PORT > 65535 )); then
          echo "PORT must be an integer from 1 through 65535" >&2
          exit 2
        fi
        PORT=$((10#$PORT))
      ''}
      ${lib.optionalString (role == "relay") ''
        if [[ "$4" != https://* ]]; then
          echo "UPSTREAM_HTTPS_URL must use https://" >&2
          exit 2
        fi
      ''}
      ${lib.optionalString (role == "call-relay") ''
        if [[ ( "$4" != - && "$4" != https://* ) || ( "$5" != - && "$5" != /* ) ]]; then
          echo "Expected an https:// URL or - and an absolute stop file path or -" >&2
          exit 2
        fi
      ''}
      ${lib.optionalString (role == "client" || role == "call-peer") ''
        if [[ "$3" != https://* ]]; then
          echo "PEER_HTTPS_URL must use https://" >&2
          exit 2
        fi
      ''}
      ${lib.optionalString (role == "call-peer") ''
        if [[ ( "$4" != a && "$4" != b ) || ( "$5" != - && "$5" != /* ) ]]; then
          echo "Expected a or b and an absolute stop file path or -" >&2
          exit 2
        fi
      ''}
      exec ${pkgs.coreutils}/bin/timeout --signal=TERM --kill-after=5s "$((DURATION + 90))s" \
        ${pkgs.bash}/bin/bash ${runtime} ${role} "$@"
    '';
in
{
  remote-publisher = mkRole "remote-publisher" "publisher" 3 [
    pkgs.ffmpeg-headless
    pkgs.python3
  ];
  remote-relay = mkRole "remote-relay" "relay" 4 [ ];
  remote-call-relay = mkRole "remote-call-relay" "call-relay" 5 [ ];
  remote-call-peer = mkRole "remote-call-peer" "call-peer" 5 [
    pkgs.ffmpeg-headless
    pkgs.python3
    player
  ];
  remote-client = mkRole "remote-client" "client" 3 [
    pkgs.python3
    player
  ];
}
