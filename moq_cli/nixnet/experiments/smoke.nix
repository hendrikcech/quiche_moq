{
  pkgs,
  cacheDepth,
  movieOptions,
  muxOptions,
  relayCommand,
}:
backend: moq:
let
  name = "moq-${backend}";
  command = "moq --backend ${backend}${pkgs.lib.optionalString (backend == "noq") " --noq-insecure"}";
  ipv4 = address: [
    {
      inherit address;
      prefixLength = 24;
    }
  ];
in
{
  inherit name;
  workDir = "./results/${name}-{run}";
  workDirEnsureEmpty = true;
  nodePackages = [
    moq
    pkgs.coreutils
    pkgs.ffmpeg-headless
  ];
  nodes = {
    client = {
      networking.interfaces.veth1.ipv4.addresses = ipv4 "1.0.0.1";
      scripts.main = {
        await = true;
        exec = ''
          mkfifo /tmp/sv.mp4
          ${command} --connect https://1.0.0.2 --cache-depth ${toString cacheDepth} \
            --sub "tos--video#filter=next-group-start" \
            --out "tos--video#file=/tmp/sv.mp4" &
          trap 'kill "$!" 2>/dev/null || true' EXIT
          timeout 30s ffmpeg -nostdin -v error -xerror -abort_on empty_output_stream \
            -i /tmp/sv.mp4 -map 0:v:0 -t 2 -f null -
          echo "Decoded video through the MoQ relay"
        '';
      };
    };
    relay = {
      networking.interfaces.veth1.ipv4.addresses = ipv4 "1.0.0.2";
      networking.interfaces.veth2.ipv4.addresses = ipv4 "2.0.0.1";
      scripts.main.exec = relayCommand command "2.0.0.2" false;
    };
    server = {
      networking.interfaces.veth2.ipv4.addresses = ipv4 "2.0.0.2";
      scripts.main.exec = ''
        mkfifo /tmp/pv.mp4
        ffmpeg -nostdin -y -v error -xerror \
          ${movieOptions} \
          ${muxOptions} &
        moq --backend ${backend} --listen 443 --pub tos --cache-depth ${toString cacheDepth} \
          --pub "tos--video#passive" --in "tos--video#file=/tmp/pv.mp4"
      '';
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
  };
}
