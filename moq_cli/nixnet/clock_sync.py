"""Helpers for reporting clock synchronization measurements."""
import csv
import io
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from itertools import combinations


def tracking_error_us(csv_text: str) -> int | None:
    """Return chronyc -c tracking's absolute clock-error bound in microseconds."""
    try:
        rows = list(csv.reader(io.StringIO(csv_text), strict=True))
        if len(rows) != 1 or len(rows[0]) != 14:
            return None
        fields = rows[0]
        if fields[0].strip() == "" or fields[-1].strip() != "Normal":
            return None
        values = [Decimal(fields[index].strip()) for index in range(2, 13)]
        if any(not value.is_finite() for value in values):
            return None
        stratum = values[0]
        system_time, root_delay, root_dispersion = values[2], values[8], values[9]
        if (not 1 <= stratum <= 15 or stratum != stratum.to_integral_value()
                or root_delay < 0 or root_dispersion < 0):
            return None
        bound = (abs(system_time) + root_dispersion + root_delay / 2) * 1_000_000
        return int(bound.to_integral_value(rounding=ROUND_CEILING))
    except (csv.Error, InvalidOperation, ValueError):
        return None


def clock_warnings(topology):
    """Return clock-health warnings for distributed connection and endpoint pairs."""
    if not isinstance(topology, dict) or topology.get("shared_clock") is not False:
        return []

    sync = topology.get("clock_sync")
    sync = sync if isinstance(sync, dict) else {}
    errors = sync.get("node_error_us")
    errors = errors if isinstance(errors, dict) else {}
    nodes, pairs = set(), set()
    connections = topology.get("connections", [])
    for connection in connections if isinstance(connections, list) else []:
        if not isinstance(connection, dict):
            continue
        endpoints = connection.get("nodes", [])
        if isinstance(endpoints, list):
            endpoints = [node for node in endpoints if isinstance(node, str)]
        else:
            endpoints = []
        nodes.update(endpoints)
        pairs.update(tuple(sorted(pair)) for pair in combinations(set(endpoints), 2))
    nodes.update(("server", "client"))
    pairs.add(("client", "server"))

    usable = {node: type(errors.get(node)) is int and errors[node] >= 0 for node in nodes}
    warnings = [f"clock error unavailable for node {node}"
                for node in sorted(nodes) if not usable[node]]
    limit = sync.get("max_pair_error_us")
    if type(limit) is int and limit >= 0:
        for first, second in sorted(pairs):
            if usable[first] and usable[second] and errors[first] + errors[second] > limit:
                warnings.append(
                    f"clock error for {first}--{second} is {errors[first] + errors[second]} us, "
                    f"above {limit} us")
    return warnings
