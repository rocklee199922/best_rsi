"""Speculative edits during a single CANNBench measurement. No selection authority."""
import base64
from concurrent.futures import ThreadPoolExecutor, wait
import gzip
import json
from pathlib import Path

from harness.runtime import Blocked, read_json, snapshot, tree_digest, write_json
from cannbench.precision_stream import verdict


def feedback(work, req):
    # A test work directory is unique per attempt, including transport retries.
    for folder in [work / "cannbench-candidate", *sorted(work.glob("pair-*"))]:
        directory = folder / "reports"
        if folder.name.startswith("pair-"):
            directory = directory / "candidate/reports"
        try:
            log = folder / "ssh.log"
            if log.exists():
                data = next((line.removeprefix(b"RSI_PRECISION ") for line in log.read_bytes().splitlines(keepends=True)
                             if line.startswith(b"RSI_PRECISION ") and line.endswith(b"\n")), None)
                if not data:
                    continue
                report = json.loads(gzip.decompress(base64.b64decode(data)))
            else:
                paths = list(directory.glob("cann_correctness_eval_*.json"))
                if len(paths) != 1:
                    continue
                report = read_json(paths[0])
            count = verdict(report, req["operator"], req["cases"])
            if count is None or count == len(req["cases"]):
                continue
            from cannbench.adapter import parse_report
            candidate = parse_report(report, req["operator"], req["cases"], 1,
                                     correctness_only=True, speedup_only=True)
        except (ValueError, OSError, EOFError, KeyError, TypeError, AttributeError):
            continue
        candidate["report"] = "early-correctness.json"
        write_json(work / candidate["report"], report)
        return dict(round=req["round"], version=req.get("version"), outcome="precision_failed",
                    provisional=True, candidate_sha256=req["candidate_sha256"],
                    artifact_dir=str(work), artifact_subdir=work.name,
                    precision={k:dict(passed=v["passed"], detail=v["status"]) for k,v in candidate["cases"].items()},
                    cannbench={"results":{"candidate":candidate}})


def prepare(loop, work, req, observation):
    folder = work / "early-repair"
    folder.mkdir()
    draft = folder / "candidate"
    digest = req["candidate_sha256"]
    snapshot(Path(req["candidate"]), draft, digest)
    task = {k:req[k] for k in ("operator","goal","cases","environment","tags","round","attempt",
                                "specification","reference","evidence_kind","bootstrap") if k in req}
    task.update(candidate=str(draft), feedback=observation, parent_version=req.get("version"),
                provisional=True, design=loop.state["plan"],
                role_instructions="精度先报，性能与不变量尚未收齐。只在 candidate 副本修复已证实的错误，"
                "记录失败用例、改动与待验证假设。此为预修复草稿，禁止构建、提交、排名或改动其他目录。")
    answer = loop.role("implementer", "repair", folder, task, ("summary",), ["repair"])
    changed = tree_digest(draft)
    return dict(source_digest=digest, draft=str(draft), draft_digest=changed, changed=changed != digest,
                summary=answer["summary"], failed_cases=[k for k,v in observation["precision"].items() if not v["passed"]])


def measure(loop, work, req, run):
    # Only the measurement subprocess runs in the worker. The controller owns all role calls.
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)
        while not future.done():
            try:
                partial = feedback(work, req)
                if partial and not future.done():
                    draft = prepare(loop, work, req, partial)
                    write_json(work / "early-repair.json", draft)
                    break
            except Exception as exc:
                # Speculation must never turn into a measurement failure.
                (work / "early-repair-error.log").write_text(str(exc), encoding="utf-8")
                break
            wait([future], timeout=1)
        return future.result()


def confirmed(work, report, digest):
    try:
        return _confirmed(work, report, digest)
    except (Blocked, KeyError, TypeError, ValueError, OSError):
        return None


def _confirmed(work, report, digest):
    path = work / "early-repair.json"
    if report["outcome"] != "precision_failed" or not path.is_file():
        return None
    draft = read_json(path)
    rows = report.get("cannbench", {}).get("results", {}).get("candidate", {}).get("cases", {})
    failed = {k for k,v in rows.items() if v.get("passed") is False}
    if (draft["source_digest"] == digest and failed and failed == set(draft["failed_cases"])
            and not report.get("potential_unavailable") and draft["changed"]
            and Path(draft["draft"]) == work / "early-repair" / "candidate"
            and tree_digest(Path(draft["draft"])) == draft["draft_digest"]):
        return draft

