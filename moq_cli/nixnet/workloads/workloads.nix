{ lib, tosVideoDir }:
let
  cacheDepth = 512;
  cacheOptions = [
    "--cache-max-obj"
    "1048576"
    "--cache-avg-obj"
    "65536"
    "--cache-depth"
    (toString cacheDepth)
  ];
  relayMoqArgs =
    duplex:
    [
      "--relay-namespace"
      "tos--*"
    ]
    ++ lib.optionals duplex [
      "--relay-namespace"
      "game--*"
    ]
    ++ [
      "--sub"
      "*"
      "--pub"
      "*"
    ]
    ++ cacheOptions;
  clientBaseArgs = [
    "--sub"
    "tos--video#filter=next-group-start"
    "--out"
  ];
  clientDuplexArgs = [
    "--pub"
    "game"
    "--pub"
    "game--input#passive&datagram"
    "--in"
  ];
  publisherBaseArgs = [
    "--pub"
    "tos"
    "--pub"
    "tos--video#passive"
    "--in"
  ];
  publisherDuplexArgs = [
    "--sub"
    "game--input#filter=next-group-start"
    "--out"
  ];
in
{
  inherit
    cacheDepth
    clientBaseArgs
    clientDuplexArgs
    publisherBaseArgs
    publisherDuplexArgs
    relayMoqArgs
    ;

  callRelayArgs = [
    "--relay-namespace"
    "peer-a--*"
    "--relay-namespace"
    "peer-b--*"
    "--sub"
    "*"
    "--pub"
    "*"
  ]
  ++ cacheOptions;
  callPeerArgs = local: remote: [
    "--cache-depth"
    (toString cacheDepth)
    "--pub"
    "peer-${local}"
    "--pub"
    "peer-${local}--video#passive"
    "--in"
    "peer-${local}--video#file=publish.mp4"
    "--sub"
    "peer-${remote}--video#filter=next-group-start"
    "--out"
    "peer-${remote}--video#file=play.mp4&format=fmp4"
  ];
  callEncoderArgs = [
    "-re"
    "-f"
    "lavfi"
    "-i"
    "testsrc2=size=1280x720:rate=30"
    "-c:v"
    "libx264"
    "-preset"
    "ultrafast"
    "-tune"
    "zerolatency"
    "-g"
    "15"
    "-sc_threshold"
    "0"
    "-bf"
    "0"
    "-pix_fmt"
    "yuv420p"
    "-b:v"
    "1500k"
    "-maxrate"
    "1500k"
    "-bufsize"
    "750k"
    "-threads"
    "2"
    "-x264-params"
    "annexb=0"
  ];

  ffmpegCommonArgs = [
    "-nostdin"
    "-y"
    "-v"
    "error"
    "-xerror"
  ];
  ffmpegStatsArgs =
    { encoder, mux }:
    [
      "-stats_enc_post"
      encoder
      "-stats_enc_post_fmt"
      "{n} {tb} {pts} {dts} {size} {key}"
      "-stats_mux_pre"
      mux
      "-stats_mux_pre_fmt"
      "{n} {tb} {pts} {dts} {size} {key}"
    ];
  ffmpegMuxArgs = output: [
    "-movflags"
    "empty_moov+default_base_moof+frag_every_frame"
    "-flush_packets"
    "1"
    "-f"
    "mp4"
    output
  ];
  simplexEncoderArgs = [
    "-stream_loop"
    "-1"
    "-re"
    "-i"
    "${tosVideoDir}/ToS-4k-1920.mov"
    "-map"
    "0:v:0"
    "-c:v"
    "libx264"
    "-preset"
    "ultrafast"
    "-g"
    "20"
    "-bf"
    "0"
    "-threads"
    "1"
  ];
  duplexEncoderArgs = rawVideo: [
    "-f"
    "rawvideo"
    "-pixel_format"
    "gray"
    "-video_size"
    "1280x720"
    "-framerate"
    "60"
    "-i"
    rawVideo
    "-map"
    "0:v:0"
    "-c:v"
    "libx264"
    "-preset"
    "ultrafast"
    "-tune"
    "zerolatency"
    "-g"
    "60"
    "-sc_threshold"
    "0"
    "-bf"
    "0"
    "-pix_fmt"
    "yuv420p"
    "-b:v"
    "6M"
    "-maxrate"
    "8M"
    "-bufsize"
    "2M"
    "-threads"
    "2"
    "-x264-params"
    "annexb=0"
  ];
}
