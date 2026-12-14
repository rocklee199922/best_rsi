"""Run beside build/libprobe.so on a free 9382 die. Device IDs follow npu-smi info -m."""
import argparse
import ctypes
import json
import os
import re
import socket
import subprocess
from pathlib import Path

import torch
import torch_npu


def smi(*args):
    return subprocess.check_output(["npu-smi", "info", *map(str, args)], text=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if any(os.getenv(k) for k in ("ASCEND_RT_VISIBLE_DEVICES", "ASCEND_VISIBLE_DEVICES")):
        raise RuntimeError("Use host logical IDs without device remapping")
    mapping = [r.split() for r in smi("-m").splitlines()]
    board, chip = next(r[:2] for r in mapping if len(r) >= 5 and r[2] == str(args.device))
    identity = smi("-t", "board", "-i", board, "-c", chip)
    cann = Path(os.environ["ASCEND_HOME_PATH"]).resolve()
    if not re.search(r"NPU Name\s*:\s*9382\s*$", identity, re.M) or "cann-9.1.0" not in str(cann):
        raise RuntimeError(f"Unexpected device or CANN: {identity} {cann}")
    idle = smi()
    if f"No running processes found in NPU {board} " not in idle:
        raise RuntimeError(f"Board {board} is in use")
    torch.set_num_threads(2)
    torch.npu.set_device(args.device)
    stream = torch.npu.current_stream()
    probe = ctypes.CDLL(str(Path("build/libprobe.so").resolve())).probe
    probe.argtypes = [ctypes.c_void_p] * 4 + [ctypes.c_int] * 2
    probe.restype = ctypes.c_int
    generator = torch.Generator().manual_seed(9382)
    x_cpu = (torch.rand(48 * 4096, generator=generator) * 6 - 3).half()
    u_cpu = (torch.rand(x_cpu.shape, generator=generator) * 2 + 0.25).half()
    x, u = x_cpu.npu(), u_cpu.npu()
    out = torch.empty_like(x)
    a, b = x_cpu.float(), u_cpu.float()
    goldens = [a.exp().half(), (a / b).half(), (torch.nn.functional.silu(a) * b).half()]
    result = dict(schema=1, sku="Atlas-800T-A3-9382", arch="dav-2201", cann=str(cann),
                  hostname=socket.gethostname(), device=args.device, board=board, chip=chip,
                  identity=identity, inventory_before=idle, torch=str(torch.__version__),
                  torch_npu=str(torch_npu.__version__), blocks=48, tile=4096, warmups=10,
                  clock_control="system managed", trials=[])
    for session in range(3):
        for idx in range(3):
            mode = (idx + session) % 3
            for j in range(3):
                reps = (1024, 3072, 5120)[(j + session + idx) % 3]
                out.fill_(float("nan"))
                stream.synchronize()
                samples = []
                for i in range(60):
                    start, end = [torch.npu.Event(enable_timing=True) for _ in range(2)]
                    start.record(stream)
                    if probe(x.data_ptr(), u.data_ptr(), out.data_ptr(), stream.npu_stream, mode, reps):
                        raise RuntimeError("Expected 48 AIV cores")
                    end.record(stream)
                    end.synchronize()
                    if i >= 10:
                        samples.append(start.elapsed_time(end) * 1000)
                actual = out.cpu()
                torch.testing.assert_close(actual, goldens[mode], atol=2e-5, rtol=0.001)
                result["trials"].append(dict(session=session, op=("exp","div","swiglu")[mode],
                    repetitions=reps, samples_us=samples, golden_passed=True,
                    max_abs_error=(actual.float()-goldens[mode].float()).abs().max().item()))
        print(f"Session {session+1} passed", flush=True)
    result["inventory_after"] = smi()
    processes = re.findall(r"^\|\s*(\d+)\s+(\d+)\s*\|\s*(\d+)\s*\|",
                           result["inventory_after"], re.M)
    if any(b == board and pid != str(os.getpid()) for b, _, pid in processes):
        raise RuntimeError("Another process appeared on the calibration board")
    args.output.write_text(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
