{
  pkgs,
  cacheDepth,
  runExperiment,
  base,
  multipathMoq,
  relayCommand,
}:
let
  config =
    scheduler:
    let
      name = "moq-mpquic-${scheduler}";
      edgeMoq = "${multipathMoq}/bin/moq --backend noq --noq-insecure --multipath --scheduler ${scheduler}";
      extraPath = address: [
        {
          inherit address;
          prefixLength = 24;
        }
      ];
    in
    pkgs.lib.recursiveUpdate base {
      inherit name;
      workDir = "./results/${name}-{run}";
      nodePackages = base.nodePackages ++ [ pkgs.gnugrep ];
      nodes.client = {
        networking.interfaces.veth3.ipv4.addresses = extraPath "3.0.0.1";
        scripts.main.exec = ''
          mkfifo /tmp/sv.mp4
          ${edgeMoq} --connect https://1.0.0.2 --bind 1.0.0.1:0 --additional-path 3.0.0.1:4443=3.0.0.2:443 \
            --cache-depth ${toString cacheDepth} --sub "tos--video#filter=next-group-start" \
            --out "tos--video#file=/tmp/sv.mp4" >/tmp/moq-subscriber.log 2>&1 &
          trap 'kill "$!" 2>/dev/null || true; wait "$!" 2>/dev/null || true; cat /tmp/moq-subscriber.log' EXIT
          timeout 30s ffmpeg -nostdin -v error -xerror -abort_on empty_output_stream \
            -i /tmp/sv.mp4 -map 0:v:0 -t 2 -f null -
          grep -Eq 'MPQUIC scheduler: ${scheduler}$' /tmp/moq-subscriber.log || {
            echo "Subscriber did not report scheduler ${scheduler}" >&2
            exit 1
          }
          grep -Eq 'MPQUIC path [^ ]+ established: 3\.0\.0\.1:[0-9]+ -> 3\.0\.0\.2:443$' /tmp/moq-subscriber.log || {
            echo "Subscriber did not validate the second path" >&2
            exit 1
          }
          echo "Decoded video through the MoQ relay"
        '';
      };
      nodes.relay = {
        networking.interfaces.veth3.ipv4.addresses = extraPath "3.0.0.2";
        scripts.main.exec = relayCommand edgeMoq "2.0.0.2" false;
      };
      veths.veth3 = {
        netem.delayMs = 25;
        a.node = "client";
        b.node = "relay";
      };
    };
in
{
  mpquic-min-rtt = runExperiment false (config "min-rtt");
  mpquic-blest = runExperiment false (config "blest");
}
