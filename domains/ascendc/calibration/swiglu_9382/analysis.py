"""Validate and register a same-SKU, UB-resident SwiGLU throughput experiment."""
import argparse
import json
import math
import re
from pathlib import Path
from statistics import fmean

from harness.timing import filtered_timing


def summarize(data, scope):
    if (scope["operator"] != "moe_swiglu_fp16" or scope["cases"] != ["tokens4096_hidden2048"]
            or scope["reference"] != "torch.nn.functional.silu(gate.float()) * up.float()"
            or scope["protocol_id"] != "swiglu-npu-event-cold-3x50-v1"
            or scope["sku"] != data["sku"] or data["sku"] != "Atlas-800T-A3-9382"
            or scope["environment"]["cann"] != "9.1.0"
            or Path(data["cann"]).name != "cann-9.1.0" or data["arch"] != "dav-2201"
            or not re.search(r"NPU Name\s*:\s*9382\s*$", data["identity"], re.M)):
        raise ValueError("Calibration and frozen SwiGLU workload or device do not match")
    if (data["schema"], data["blocks"], data["tile"], data["warmups"]) != (1, 48, 4096, 10):
        raise ValueError("Unexpected throughput protocol")
    reps = (1024, 3072, 5120)
    observations = {}
    for record in data["trials"]:
        key = (record["op"], record["session"], record["repetitions"])
        if (key in observations or len(record["samples_us"]) != 50 or record["golden_passed"] is not True
                or not math.isfinite(record["max_abs_error"]) or record["max_abs_error"] < 0):
            raise ValueError("Invalid throughput trial")
        observations[key] = filtered_timing(record["samples_us"])["mean_us"]
    if len(observations) != 27:
        raise ValueError("Expected 27 distinct throughput trials")
    result = {}
    for op in ("exp", "div", "swiglu"):
        slopes = []
        for session in range(3):
            lo, mid, hi = (observations[op, session, r] for r in reps)
            if not lo < mid < hi or abs(mid - (hi + lo) / 2) > 0.05 * (hi - lo):
                raise ValueError(f"{op} fails held-out midpoint check in session {session}")
            slopes.append((hi - lo) / (reps[-1] - reps[0]))
        if max(slopes) / min(slopes) > 1.10:
            raise ValueError(f"{op} session slopes differ by more than 10%")
        throughput = 1e6 * data["blocks"] * data["tile"] / fmean(slopes)
        result[op] = dict(elements_per_second=throughput, slopes_us_per_repeat=slopes)
    return dict(rates=result, compute_chain_us=1e6 * 4096 * 2048 / result["swiglu"]["elements_per_second"],
                hostname=data["hostname"], device=data["device"], sku=data["sku"], cann=data["cann"])


def register(measurements, torch_anchor):
    from harness.sol_score import freeze
    anchor = json.loads(torch_anchor.read_text(encoding="utf-8"))
    data = json.loads(measurements.read_text(encoding="utf-8"))
    result = summarize(data, anchor["scope"])
    saved = freeze(torch_anchor.with_name("swiglu-ub-v1.json"), data)
    if saved != data:
        raise ValueError("A different measurement is already registered for this scope")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("measurements", type=Path)
    parser.add_argument("torch_anchor", type=Path)
    args = parser.parse_args()
    print(json.dumps(register(args.measurements, args.torch_anchor), indent=2))
