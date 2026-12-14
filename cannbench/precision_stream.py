"""Run next to the official runner. Transmit only complete candidate correctness reports."""
import base64
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def verdict(report, operator, cases):
    if report.get("result_stage") != "correctness" or report.get("summary", {}).get("reference_invalid_cases"):
        return None
    ops = [op for op in report["operators"] if op["operator"] == operator]
    if len(ops) != 1 or ops[0]["total_cases"] != len(cases):
        return None
    op = ops[0]
    prefix = op["rel_path"] + "_" if op.get("rel_path") else ""
    rows = op["cases"]
    if len(rows) != len(cases) or {str(r["case_id"]).removeprefix(prefix) for r in rows} != set(cases):
        return None
    for row in rows:
        if row.get("status") == "success" and not row.get("failure_type"):
            continue
        if row.get("status") != "failed" or row.get("failure_type") != "precision_mismatch":
            return None
    return sum(row["status"] == "success" for row in rows)


def main():
    directory, operator, encoded, *command = sys.argv[1:]
    cases = json.loads(encoded)
    # The command starts with GNU timeout, which forwards TERM to its own child group.
    with subprocess.Popen(command) as child:
        while child.poll() is None:
            files = list(Path(directory).glob("cann_correctness_eval_*.json"))
            if len(files) == 1:
                try:
                    data = files[0].read_bytes()
                    count = verdict(json.loads(data), operator, cases)
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    time.sleep(0.3)
                    continue
                if count is not None and count < len(cases):
                    try:
                        with os.fdopen(os.dup(3), "wb") as out:
                            out.write(b"RSI_PRECISION " + base64.b64encode(gzip.compress(data)) + b"\n")
                    except OSError:
                        pass  # Local runs can read the same file directly.
                    if 2 * count < len(cases) and child.poll() is None:
                        child.terminate()
                        child.wait()
                        return 42
                break
            time.sleep(0.5)
        return child.wait()


if __name__ == "__main__":
    sys.exit(main())

