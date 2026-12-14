#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Measure the frozen operator invariants on the target device.

The official CANNBench runner verifies precision (MERE/MARE / integer deltas) but does not report the
operator specification's structural invariants.  This probe runs on the NPU host inside the evaluation venv
(cann_bench installed, torch_npu available), rebuilds each official case from the task's cases.yaml with a
fixed seed, calls the candidate and the frozen official golden, and measures every invariant:

  GroupedMatmul (numeric y)
    container : output list length / per-tensor rank and width / total row coverage
    rows      : per-group row count equals c_g - c_{g-1} and their sum equals M
    empty     : an empty group returns a [0, N] tensor
    dtype     : output dtype equals the activation dtype and contains no NaN / Inf
    numeric   : per-group max|actual - golden| divided by atol = 10 * threshold * max(1, max|golden_g|)

  GroupedMatmulSwigluQuant (y int8 + y_scale float32)
    shape     : y is [M, N/2] int8, y_scale is [M] float32 and finite
    rows      : group_list is a valid cumsum over [0, M] and the outputs cover exactly M rows
    range     : y stays inside the int8 [-128, 127] range with no sign-reversing wrap-around
    scale     : max|y_scale - golden_scale| <= 10 * 0.001 * max(1, max|golden_scale|)
    numeric   : |y - golden_y| <= 1 elementwise (the official int8 quantization allowance)

Each invariant is reported as (max_error, tolerance).  Exact invariants use tolerance 0 and count
violations; the scale one reports max_abs_error/atol against tolerance 1.

Usage: python3 invariant_probe.py <task_dir> <reports_dir> <names.json> <source_dir>
"""

import importlib.util
import json
import os
import sys
import traceback

import torch
import yaml

try:  # registers the PrivateUse1 backend so that torch.npu is available in the evaluation venv
    import torch_npu  # noqa: F401
except ImportError:  # CPU-only rehearsal of this probe
    pass

import cann_bench

THRESHOLDS = {"float16": 2.0 ** -10, "bfloat16": 2.0 ** -7, "float32": 2.0 ** -13}
TORCH_DTYPE = {"float16": torch.float16, "bfloat16": torch.bfloat16, "float32": torch.float32,
               "int8": torch.int8}
KINDS = ("container", "rows", "empty", "dtype", "numeric")
GMSQ_KINDS = ("shape", "rows", "range", "scale", "numeric")


def kind_of(description):
    """Map a frozen GroupedMatmul invariant description to the check kind it names."""
    prefixes = {
        "输出容器形态": "container",
        "行划分完整": "rows",
        "空组形态": "empty",
        "输出 dtype 与有限性": "dtype",
        "逐组数值等价": "numeric",
    }
    for prefix, kind in prefixes.items():
        if description.strip().startswith(prefix):
            return kind
    return None


def gmsq_kind_of(description):
    """Map a frozen GroupedMatmulSwigluQuant invariant description to its check kind."""
    prefixes = {
        "输出形态与 dtype": "shape",
        "分组边界与行覆盖": "rows",
        "量化值域": "range",
        "y_scale 语义": "scale",
        "逐 token 数值等价": "numeric",
    }
    for prefix, kind in prefixes.items():
        if description.strip().startswith(prefix):
            return kind
    return None


def load_golden(task_dir):
    path = os.path.join(task_dir, "golden.py")
    spec = importlib.util.spec_from_file_location("official_golden", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def operator_name(task_dir):
    try:
        proto = yaml.safe_load(open(os.path.join(task_dir, "proto.yaml"), encoding="utf-8"))
        return str(((proto or {}).get("operator") or {}).get("name") or "")
    except (OSError, yaml.YAMLError):
        return ""


def uniform(shape, dtype, value_range, generator):
    low, high = float(value_range[0]), float(value_range[1])
    tensor = torch.empty(shape, dtype=torch.float32).uniform_(low, high, generator=generator)
    return tensor.to(dtype)


def integer_uniform(shape, dtype, value_range, generator):
    low, high = int(value_range[0]), int(value_range[1])
    tensor = torch.randint(low, high + 1, shape, generator=generator, dtype=torch.int32)
    return tensor.to(dtype)


def measure_case(case, golden_fn, device):
    cid = str(case["case_id"])
    shapes = case["input_shape"]
    dtypes = case["dtype"]
    ranges = case["value_range"]
    attrs = case["attrs"]
    split_item = int(attrs.get("split_item", 0))
    transpose_weight = bool(attrs.get("transpose_weight", False))
    group_list = [int(v) for v in attrs["group_list"]]

    generator = torch.Generator(device="cpu").manual_seed(20260101 + int(cid))
    cpu_inputs = []
    for index, shape in enumerate(shapes):
        cpu_inputs.append(uniform(shape, TORCH_DTYPE[dtypes[index]], ranges[index], generator))
    x_cpu, w_cpu = cpu_inputs[0], cpu_inputs[1]
    b_cpu = cpu_inputs[2] if len(cpu_inputs) > 2 else None

    M, K = int(x_cpu.shape[0]), int(x_cpu.shape[1])
    E = int(w_cpu.shape[0])
    N = int(w_cpu.shape[1] if transpose_weight else w_cpu.shape[2])

    x = x_cpu.to(device)
    w = w_cpu.to(device)
    b = b_cpu.to(device) if b_cpu is not None else None
    out = cann_bench.grouped_matmul(x=x, weight=w, bias=b, group_list=group_list, split_item=split_item,
                                    transpose_weight=transpose_weight)
    out = [item.detach().cpu() for item in out]
    golden = golden_fn(x_cpu, w_cpu, b_cpu, group_list, split_item, transpose_weight)
    golden = [item.detach().cpu() for item in golden]

    starts = [0] + group_list[:-1]
    ends = list(group_list)
    rows_expected = [ends[g] - starts[g] for g in range(E)]

    container_errors = 0
    rows_errors = 0
    empty_errors = 0
    dtype_errors = 0
    if split_item in (0, 1):
        if len(out) != E:
            container_errors += abs(len(out) - E)
        for g in range(min(len(out), E)):
            tensor = out[g]
            if tensor.dim() != 2 or tensor.size(1) != N:
                container_errors += 1
            if tensor.size(0) != rows_expected[g]:
                rows_errors += 1
            if rows_expected[g] == 0 and tensor.numel() != 0:
                empty_errors += 1
        if sum(rows_expected) != M:
            rows_errors += 1
    else:
        if len(out) != 1:
            container_errors += abs(len(out) - 1)
        elif tuple(out[0].shape) != (M, N):
            container_errors += 1
        if sum(rows_expected) != M:
            rows_errors += 1

    for tensor, reference in zip(out, golden):
        if tensor.dtype != x_cpu.dtype:
            dtype_errors += 1
        if tensor.numel():
            # A finite input may still have a mathematically infinite fp16/bf16 result (the official cases
            # include such value ranges), so only a finiteness pattern that disagrees with the reference is
            # a violation.
            bad = torch.isfinite(tensor).logical_not()
            reference_bad = torch.isfinite(reference).logical_not()
            dtype_errors += int((bad != reference_bad).sum().item())

    threshold = THRESHOLDS[dtypes[0]]
    worst_ratio = 0.0
    groups = []
    for g in range(E):
        if rows_expected[g] == 0:
            continue
        actual = out[g].float() if split_item in (0, 1) else out[0][starts[g]:ends[g]].float()
        reference = golden[g].float() if split_item in (0, 1) else golden[0][starts[g]:ends[g]].float()
        finite = torch.isfinite(reference)
        if actual.numel() and bool(finite.any()):
            error = float((actual[finite] - reference[finite]).abs().max().item())
            scale = float(reference[finite].abs().max().item())
        else:
            error = 0.0
            scale = 1.0
        atol = 10.0 * threshold * max(1.0, scale)
        ratio = error / atol if atol > 0 else 0.0
        worst_ratio = max(worst_ratio, ratio)
        groups.append({"group": g, "rows": rows_expected[g], "max_abs_error": error, "atol": atol,
                       "ratio": ratio})

    return {
        "case": cid, "M": M, "K": K, "N": N, "E": E, "split_item": split_item,
        "transpose_weight": transpose_weight,
        "checks": {
            "container": {"max_error": float(container_errors), "tolerance": 0.0},
            "rows": {"max_error": float(rows_errors), "tolerance": 0.0},
            "empty": {"max_error": float(empty_errors), "tolerance": 0.0},
            "dtype": {"max_error": float(dtype_errors), "tolerance": 0.0},
            "numeric": {"max_error": float(worst_ratio), "tolerance": 1.0},
        },
        "groups": groups,
    }


def measure_case_gmsq(case, golden_fn, device):
    """Measure the five frozen GroupedMatmulSwigluQuant invariants for one official case."""
    cid = str(case["case_id"])
    shapes = case["input_shape"]
    dtypes = case["dtype"]
    ranges = case["value_range"]
    attrs = case["attrs"]
    group_list = [int(v) for v in attrs["group_list"]]

    generator = torch.Generator(device="cpu").manual_seed(20260101 + int(cid))
    cpu_inputs = []
    for index, shape in enumerate(shapes):
        dtype = TORCH_DTYPE[dtypes[index]]
        if dtype == torch.int8:
            cpu_inputs.append(integer_uniform(shape, dtype, ranges[index], generator))
        else:
            cpu_inputs.append(uniform(shape, dtype, ranges[index], generator))
    x_cpu, w_cpu, ws_cpu, xs_cpu = cpu_inputs[0], cpu_inputs[1], cpu_inputs[2], cpu_inputs[3]

    M, K = int(x_cpu.shape[0]), int(x_cpu.shape[1])
    E, _, N = [int(v) for v in w_cpu.shape]
    n_out = N // 2

    x = x_cpu.to(device)
    w = w_cpu.to(device)
    ws = ws_cpu.to(device)
    xs = xs_cpu.to(device)
    y_out, ys_out = cann_bench.grouped_matmul_swiglu_quant(x, w, ws, xs, group_list)
    y = y_out.detach().cpu()
    y_scale = ys_out.detach().cpu()
    golden_y, golden_scale = golden_fn(x_cpu, w_cpu, ws_cpu, xs_cpu, group_list)
    golden_y = golden_y.detach().cpu()
    golden_scale = golden_scale.detach().cpu()

    # 1) output shape / dtype / finiteness
    shape_errors = 0
    if tuple(y.shape) != (M, n_out) or y.dtype != torch.int8:
        shape_errors += 1
    if tuple(y_scale.shape) != (M,) or y_scale.dtype != torch.float32:
        shape_errors += 1
    if y_scale.numel() and not bool(torch.isfinite(y_scale).all().item()):
        shape_errors += int(torch.isfinite(y_scale).logical_not().sum().item())

    # 2) group boundaries and full row coverage
    rows_errors = 0
    previous = 0
    for value in group_list:
        if value < previous or value < 0 or value > M:
            rows_errors += 1
        previous = value
    if not group_list or group_list[-1] != M:
        rows_errors += 1
    if int(y.shape[0]) != M or int(y_scale.numel()) != M:
        rows_errors += 1
    covered = sum(group_list[g] - (group_list[g - 1] if g else 0) for g in range(E))
    if covered != M:
        rows_errors += 1

    # 3) int8 range with no sign-reversing wrap-around
    range_errors = int(((y < -128) | (y > 127)).sum().item())
    if y.numel() == golden_y.numel() and y.numel():
        wrap = ((golden_y > 1) & (y < 0)) | ((golden_y < -1) & (y > 0))
        range_errors += int(wrap.sum().item())

    # 4) y_scale semantics against the frozen float32 threshold (0.001)
    scale_ratio = 0.0
    scale_error = 0.0
    atol = 0.0
    if y_scale.numel() == golden_scale.numel() and y_scale.numel():
        difference = (y_scale.float() - golden_scale.float()).abs()
        scale_error = float(difference.max().item())
        peak = float(golden_scale.abs().max().item()) if golden_scale.numel() else 1.0
        atol = 10.0 * 0.001 * max(1.0, peak)
        scale_ratio = scale_error / atol if atol > 0 else 0.0

    # 5) elementwise integer equivalence: |y - golden_y| <= 1
    numeric_errors = 0
    max_abs_diff = 0.0
    if y.numel() == golden_y.numel() and y.numel():
        difference = (y.to(torch.int32) - golden_y.to(torch.int32)).abs()
        numeric_errors = int((difference > 1).sum().item())
        max_abs_diff = float(difference.max().item())
    else:
        numeric_errors = abs(y.numel() - golden_y.numel())

    return {
        "case": cid, "M": M, "K": K, "N": N, "E": E, "group_list": group_list,
        "checks": {
            "shape": {"max_error": float(shape_errors), "tolerance": 0.0},
            "rows": {"max_error": float(rows_errors), "tolerance": 0.0},
            "range": {"max_error": float(range_errors), "tolerance": 0.0},
            "scale": {"max_error": float(scale_ratio), "tolerance": 1.0},
            "numeric": {"max_error": float(numeric_errors), "tolerance": 0.0},
        },
        "details": {"max_scale_abs_error": scale_error, "scale_atol": atol,
                    "max_abs_int_difference": max_abs_diff},
    }


def main():
    task_dir, reports_dir, names_path, source_dir = sys.argv[1:5]
    names = json.load(open(names_path, encoding="utf-8"))["names"]

    operator = operator_name(task_dir)
    if operator == "GroupedMatmulSwigluQuant":
        kinds = [gmsq_kind_of(item) for item in names]
        engine = GMSQ_KINDS
        measure = measure_case_gmsq
        golden_name = "grouped_matmul_swiglu_quant"
    else:
        kinds = [kind_of(item) for item in names]
        engine = KINDS
        measure = measure_case
        golden_name = "grouped_matmul"

    payload = {"schema": "grouped-matmul-invariants/v1", "operator": operator, "names": names,
               "kinds": kinds, "source_dir": source_dir, "cases": {}, "errors": {}}
    if any(kind is None for kind in kinds):
        payload["errors"]["unmapped"] = [name for name, kind in zip(names, kinds) if kind is None]
        _write(reports_dir, payload)
        return 1
    if any(kind not in engine for kind in kinds):
        payload["errors"]["engine"] = {"operator": operator, "expected": list(engine),
                                       "measured": kinds}
        _write(reports_dir, payload)
        return 1

    golden_fn = getattr(load_golden(task_dir), golden_name)
    device = os.environ.get("RSI_PROBE_DEVICE", "npu")
    cases = yaml.safe_load(open(os.path.join(task_dir, "cases.yaml"), encoding="utf-8"))["cases"]
    failures = 0
    for case in cases:
        cid = str(case["case_id"])
        try:
            payload["cases"][cid] = measure(case, golden_fn, device)
        except Exception as error:  # noqa: BLE001 - report every case, never abort the whole probe
            failures += 1
            payload["errors"][cid] = "".join(traceback.format_exception_only(type(error), error)).strip()
        finally:
            try:
                torch.npu.empty_cache()
            except Exception:  # noqa: BLE001
                pass
    _write(reports_dir, payload)
    return 1 if failures else 0


def _write(reports_dir, payload):
    os.makedirs(reports_dir, exist_ok=True)
    path = os.path.join(reports_dir, "invariants.json")
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=1)
    print(path)


if __name__ == "__main__":
    sys.exit(main())
