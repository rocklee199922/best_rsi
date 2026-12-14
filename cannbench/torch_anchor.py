"""Measure the frozen native PyTorch callable with the same local accuracy/perf runner."""
import ast
import hashlib
import json
from pathlib import Path
import re


def prepare_reference(request,settings,directory):
    ref=Path(request["pytorch_reference"])
    source=ref.read_bytes()
    functions={node.name for node in ast.parse(source).body if isinstance(node,ast.FunctionDef)}
    entry=Path(settings["task_dir"]).name
    if not re.fullmatch(r"[A-Za-z_]\w*",entry):
        raise ValueError("Invalid task entry point for PyTorch benchmark")
    if "benchmark" in functions:
        symbol="benchmark"
    elif settings["operator"]=="Gcd":
        # The historical CPU specification and correctness oracle both use wrappers.
        # Benchmark the native public operation on unchanged input dtypes and shapes.
        source=b"import torch\n\ndef benchmark(x1, x2):\n    return torch.gcd(x1, x2)\n"
        ref="torch.gcd"
        symbol="benchmark"
    else:
        raise ValueError("Frozen PyTorch reference must export benchmark for this operator")
    package=directory/"cann_bench"
    package.mkdir(parents=True)
    (package/"reference.py").write_bytes(source)
    (package/"__init__.py").write_text(f"from .reference import {symbol} as {entry}\n",encoding="utf-8")
    (directory/"setup.py").write_text("from setuptools import setup\nsetup(name='cann_bench',version='0.0.1',packages=['cann_bench'])\n",encoding="utf-8")
    (directory/"build.sh").write_bytes(b"#!/bin/bash\nset -eu\ncd \"$(dirname \"$0\")\"\npython3 setup.py bdist_wheel\n")
    return {"source":str(ref),"source_sha256":hashlib.sha256(source).hexdigest(),"symbol":symbol,"entry":entry}


def measure_anchor(settings,request,work):
    from cannbench.adapter import run_side, MeasurementUnavailable
    folder=work/"torch-reference-source"
    provenance=prepare_reference(request,settings,folder)
    # The reference wheel is confined to a fresh venv and never submitted to a website.
    reference_settings=dict(settings,isolate_python=True)
    result,path=run_side(reference_settings,dict(request,pytorch=str(folder)),"pytorch",work/"torch-reference",
                         settings["timeout_seconds"])
    rows=result.get("cases",{})
    if set(rows)!=set(request["cases"]) or not all(v.get("passed") is True for v in rows.values()):
        failed={k:v.get("status") for k,v in rows.items() if v.get("passed") is not True}
        receipt={"kind":"invalid_native_pytorch","callable":provenance,"failed":failed,
                 "missing":sorted(set(request["cases"])-set(rows)),"report":path.relative_to(work).as_posix()}
        (work/"torch-reference"/"reference-rejection.json").write_text(json.dumps(receipt,indent=2),encoding="utf-8")
        raise MeasurementUnavailable(f"Native PyTorch reference failed the frozen cases: {list(failed)}; {path}")
    evidence="torch-reference/timing.json"
    anchor={"kind":"native_pytorch","operator":settings["operator"],"device":result["device"],
            "environment":result["environment"],"report":path.relative_to(work).as_posix(),"evidence":evidence,
            "runner_revision":settings.get("runner_revision"),"report_sha256":hashlib.sha256(path.read_bytes()).hexdigest(),
            "callable":provenance,
            "latencies_us":{k:v["elapsed_us"] for k,v in rows.items()}}
    (work/evidence).write_text(json.dumps(anchor,ensure_ascii=False,indent=2),encoding="utf-8")
    return anchor
