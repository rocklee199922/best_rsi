"""Latency statistics shared by the evaluator and device measurement adapters."""

from math import isfinite
from statistics import fmean, quantiles
from decimal import Decimal


METHOD = "Tukey 1.5 IQR, inclusive quartiles, arithmetic mean"


def filtered_timing(samples):
    values = list(samples)
    if not values or any(type(v) not in (int, float) or not isfinite(v) or v <= 0 for v in values):
        raise ValueError("Expected finite positive latency samples")
    kept, rejected = [], []
    # Fewer than four observations cannot support a quartile-based filter.
    low, high = min(values), max(values)
    if len(values) >= 4:
        q1, _, q3 = quantiles(values, n=4, method="inclusive")
        spread = 1.5 * (q3 - q1)
        low, high = q1 - spread, q3 + spread
    for value in values:
        (kept if low <= value <= high else rejected).append(value)
    return {"method": METHOD, "samples_us": values, "mean_us": fmean(kept),
            "kept_count": len(kept), "rejected_us": rejected, "fences_us": [low, high]}


def bracketed_kernel_times(rows, kernel, launches, marker="sol_clear"):
    """Verify a single-kernel benchmark with same-stream clear/compute/clear markers."""
    ordered = sorted(rows, key=lambda row: Decimal(row["Task Start Time(us)"].strip()))
    target = [row for row in ordered if row["Op Name"] == kernel]
    if len(target) != launches or len({r["Stream ID"] for r in target}) != 1:
        raise ValueError(f"Unexpected launch count or stream for {kernel}")
    stream = target[0]["Stream ID"]
    opened = False
    group, timings = [], []
    for row in ordered:
        if row["Stream ID"] != stream:
            continue
        if marker in row["Op Name"]:
            if opened:
                if len(group) != 1 or group[0]["Op Name"] != kernel:
                    raise ValueError(f"Unexpected work inside cache-clear markers for {kernel}")
                timings.append(float(group[0]["Task Duration(us)"]))
                group.clear()
            opened = not opened
        elif opened and row["Task Type"].startswith(("AI_", "MIX_")):
            group.append(row)
    if opened or len(timings) != launches:
        raise ValueError(f"Missing cache-clear boundaries for {kernel}")
    return timings
