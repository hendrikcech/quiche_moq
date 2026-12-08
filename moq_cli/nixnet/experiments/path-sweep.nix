{
  lib,
  sweepGrid,
  mkSweepPackage,
}:
let
  pad3 = value: lib.fixedWidthString 3 "0" (toString value);
  p1Suffix =
    basisPoints:
    {
      "0" = "0pct";
      "10" = "0p1pct";
      "100" = "1pct";
    }
    .${toString basisPoints};
  modes = [
    "direct"
    "split"
  ];
  cells = lib.concatMap (
    rttMs:
    lib.concatMap (
      d1Pct:
      lib.concatMap (
        p1BasisPoints:
        map (
          mode:
          let
            name = "sweep-rtt-${pad3 rttMs}ms_d1-${pad3 d1Pct}pct_p1-${p1Suffix p1BasisPoints}-${mode}";
          in
          {
            inherit
              name
              mode
              rttMs
              d1Pct
              p1BasisPoints
              ;
            p2BasisPoints = sweepGrid.p2_basis_points;
            duration = sweepGrid.duration_s;
          }
        ) modes
      ) sweepGrid.p1_basis_points
    ) sweepGrid.d1_pct
  ) sweepGrid.rtt_ms;
in
assert
  "sweep-rtt-${pad3 25}ms_d1-${pad3 10}pct_p1-${p1Suffix 10}-direct"
  == "sweep-rtt-025ms_d1-010pct_p1-0p1pct-direct";
builtins.listToAttrs (map (cell: lib.nameValuePair cell.name (mkSweepPackage cell)) cells)
