#!/usr/bin/env python3
"""Find shared incremental speaker delays from three read-only seat measurements."""
import argparse
import json
import math
from itertools import permutations
from pathlib import Path

import numpy as np
from scipy.optimize import linprog


def bounded(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def load_seats(paths):
    arrivals, runs = [], []
    addresses = reference = microphone = None
    for path in paths:
        report = json.loads(path.read_text())
        if not isinstance(report, dict) or "applied" in report or "verification" in report:
            raise ValueError(f"{path.name}: use a read-only measurement from this seat.")
        run = report.get("run")
        if not isinstance(run, str) or not run or run in runs:
            raise ValueError(f"{path.name}: each seat needs its own probe run.")
        rows = report.get("speakers")
        if not isinstance(rows, dict) or len(rows) != 3 or not all(isinstance(r, dict) for r in rows.values()):
            raise ValueError(f"{path.name}: expected three measured speakers.")
        if not arrivals:
            addresses = sorted(rows)
            reference, microphone = report.get("reference"), report.get("microphone")
        if (sorted(rows) != addresses or reference not in rows or report.get("reference") != reference
                or not microphone or report.get("microphone") != microphone):
            raise ValueError(f"{path.name}: the three seats must use the same speakers, reference, and microphone.")
        values = []
        for address in addresses:
            r = rows[address]
            if (not bounded(r.get("arrivalRelativeMs"), -255, 255)
                    or type(r.get("repeats")) is not int or r["repeats"] < 4
                    or not bounded(r.get("repeatUncertaintyMs"), 0, 3)):
                raise ValueError(f"{path.name}: repeat the clicks for {address}; timing is missing or uncertain.")
            values.append(r["arrivalRelativeMs"])
        if values[addresses.index(reference)] != 0:
            raise ValueError(f"{path.name}: reference arrival must be zero.")
        runs.append(run)
        arrivals.append(values)
    return np.array(arrivals), addresses, reference, runs[-1]


def best_delays(arrivals, reference_index):
    # Variables are three incremental delays, three seat spreads, the worst
    # spread, and three absolute delays. Fix the arbitrary common delay at zero.
    n = 10
    bounds = [(-250., 250.)] * 3 + [(0., None)] * 7
    bounds[reference_index] = (0., 0.)
    constraints, limits = [], []
    for seat, times in enumerate(arrivals):
        for i, j in permutations(range(3), 2):
            row = np.zeros(n)
            row[i], row[j], row[3 + seat] = 1, -1, -1
            constraints.append(row)
            limits.append(times[j] - times[i])
        row = np.zeros(n)
        row[3 + seat], row[6] = 1, -1
        constraints.append(row)
        limits.append(0.)
    for i in range(3):
        for sign in (-1, 1):
            row = np.zeros(n)
            row[i], row[7 + i] = sign, -1
            constraints.append(row)
            limits.append(0.)

    # Break equal worst-seat scores by total seat spread, then by the size
    # of the changes to the existing calibration.
    for columns in ([6], [3, 4, 5], [7, 8, 9]):
        cost = np.zeros(n)
        cost[columns] = 1
        solution = linprog(cost, A_ub=constraints, b_ub=limits, bounds=bounds, method="highs")
        if not solution.success:
            raise ValueError(f"Could not fit shared timing: {solution.message}")
        constraints.append(cost)
        limits.append(solution.fun + 1e-6)
    return np.round(solution.x[:3], 3) + 0.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seats", type=Path, nargs=3, help="measure_room.py --json files in measurement order")
    args = parser.parse_args()
    try:
        arrivals, addresses, reference, last_run = load_seats(args.seats)
        changes = best_delays(arrivals, addresses.index(reference))
    except (ValueError, OSError) as error:
        parser.exit(1, f"Seat timing: {error}\n")
    before = np.ptp(arrivals, axis=1)
    after = np.ptp(arrivals + changes, axis=1)
    print(json.dumps({
        "run": last_run,
        "correctionsMs": dict(zip(addresses, changes)),
        "beforeWorstMs": round(float(max(before)), 3),
        "predictedWorstMs": round(float(max(after)), 3),
        "seats": [{"measurement": path.name, "beforeMs": round(float(old), 3),
                   "predictedMs": round(float(new), 3)}
                  for path, old, new in zip(args.seats, before, after)]
    }, indent=2))


if __name__ == "__main__":
    main()
