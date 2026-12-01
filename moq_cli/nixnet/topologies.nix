{
  # Each link starts at the previous node (initially client). The final
  # destination is origin; the local origin–producer link is added separately.
  leo = [
    {
      to = "relay";
      netem = {
        delayMs = 8;
        loss.random.percent = 0.05;
      };
    }
    {
      to = "origin";
      netem.delayMs = 8;
    }
  ];

  wifi = [
    {
      to = "relay-home";
      netem = {
        delayMs = 2;
        # Start burst every 1/1000 packets and then drop 10 packets in a burst on average.
        loss.state = {
          p13 = 0.1;
          p31 = 10;
        };
      };
    }
    {
      to = "relay-leo";
      netem = {
        # rate necessary to avoid overtaking (in-network reordering)
        extraArgs = [ "delay" "8ms" "4ms" "distribution" "normal" "rate" "1gbit" ];
        loss.random.percent = 0.05;
      };
    }
    {
      to = "origin";
      netem.delayMs = 8;
    }
  ];
}
