"""Bridge upstream CAKE diagnosis to the existing RSI implementer and acceptor."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import gettempdir
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from harness import batch_selection as batch
from harness.experience import evidence_file
from harness.runtime import Blocked, file_digest, read_json, snapshot, staging_directory, tree_digest, write_json
from domains.ascendc import cake_materials

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "vendor/cannbot-cake/skills/code-performance-advisor"


def project_context(request):
    ctx = request["skill_context"]
    action = request["action"]
    if action not in ("advisor_tag", "advisor_suggest"):
        if request["role"] == "implementer":
            ctx["available_skills"].pop(cake_materials.ADVISOR, None)
        return
    name = cake_materials.ADVISOR
    ctx["available_skills"] = {name: {"path": str(SKILL / "SKILL.md"), "source": "cannbot-cake",
                                      "description": "结合父版本代码与真机证据，执行当前 Advisor 子步骤。",
                                      "requires": []}}
    ctx["phases"] = [dict(p, skills=[]) for p in ctx["phases"]]
    ctx["instructions"] = "读取 Advisor 入口和 advisor_step 中指定的子技能，完成当前步骤，返回 JSON。"
    ctx["conditional_routing"] = True


def invoke_engine(folder, operator, csv=None, *, log_folder=None):
    local = ROOT / ".rsi/advisor-python.txt"
    python = os.environ.get("RSI_ADVISOR_PYTHON") or (local.read_text(encoding="utf-8-sig").strip()
                                                      if local.is_file() else sys.executable)
    command = [python, "-B", "-X", "utf8", str(Path(__file__).with_name("advisor_engine.py")), str(folder), operator]
    if csv:
        command.append(str(csv))
    log_path = (log_folder or folder) / "engine.log"
    with log_path.open("ab") as log:
        try:
            proc = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, timeout=120)
        except subprocess.TimeoutExpired as error:
            raise Blocked(f"Advisor timed out; see {log_path}") from error
    if proc.returncode:
        raise Blocked(f"Advisor engine failed (exit {proc.returncode}); see {log_path}")
    return read_json(folder / ("profile-validation.json" if csv else "handoff.json"))


def role_call(loop, folder, req, role, action, fields, stage):
    # A failed or interrupted adapter call can be retried without overwriting its evidence.
    work = folder / (action + "-" + uuid4().hex[:8])
    work.mkdir()
    return work, loop.role(role, action, work, dict(req), fields, [stage])


def archived_path(run, value):
    """Resolve new relative evidence and recover the old run/rounds layout after a move."""
    root = run.resolve()
    path = Path(value)
    if path.is_absolute() and not path.is_relative_to(root):
        parts = path.parts
        start = next((i for i in range(len(parts) - 1, 0, -1)
                      if parts[i - 1].lower() == "run" and parts[i].lower() == "rounds"), None)
        if start is None:
            raise Blocked("Archived Advisor evidence has no path within this run")
        path = Path(*parts[start:])
    path = (root / path).resolve()
    if not path.is_relative_to(root):
        raise Blocked("Advisor evidence is outside this run")
    return path


def relative_data(value, *roots):
    if isinstance(value, dict):
        return {key: relative_data(item, *roots) for key, item in value.items()}
    if isinstance(value, list):
        return [relative_data(item, *roots) for item in value]
    if isinstance(value, str) and "\n" not in value:
        path = Path(value)
        for root in roots:
            if path.is_absolute() and path.is_relative_to(root):
                return path.relative_to(root).as_posix()
    return value


def runtime_advice(run, advice):
    fields = ("evidence", "workflow", "workspace", "scored")
    return dict(advice, **{field: str(archived_path(run, advice[field])) for field in fields if advice.get(field)})


def measured_csv(run, attempt):
    if not attempt.get("artifact_dir"):
        return None, None
    work = archived_path(run, attempt["artifact_dir"])
    # Only take a parent-specific, explicitly referenced profile. Paired archives may
    # carry profiles from both sides; in that case the acceptor must identify the candidate.
    for record in attempt.get("profiling", {}).values():
        if isinstance(record, dict) and record.get("op_summary_csv") in attempt.get("evidence", []):
            path = evidence_file(work, record["op_summary_csv"])
            if path.suffix.lower() == ".csv":
                return path, record.get("kernel_name")
    files = [name for name in attempt.get("evidence", []) if Path(name).name.lower().startswith("op_summary")
             and Path(name).suffix.lower() == ".csv"]
    if len(files) == 1 and (not attempt.get("baseline_sha256") or "candidate" in files[0].lower()):
        return evidence_file(work, files[0]), None
    return None, None


def collect_profile(loop, folder, req, source, row, measurement):
    receipt = folder / "profile.json"
    if receipt.exists():
        result = read_json(receipt)
        if result.get("path"):
            path = archived_path(loop.root, result["path"])
            if not path.is_file() or file_digest(path) != result["digest"]:
                raise Blocked(f"Archived Advisor profile has changed: {path}")
        return result
    question = ("核对本父版本已归档的真机证据；若无可用 CSV，在同一目标设备和冻结输入上采集该父版本的 msprof "
                "op_summary CSV。把候选自身的一份 op_summary*.csv 写入本次工作目录，evidence 列出相对路径；若 Op Name 是编译后的符号，在 profile_kernel_name 中给出 CSV 内的实际父版本内核名。"
                "不能采集时返回 unavailable 及原因。禁止把基线、其他算子或其他版本的 CSV 当作本候选。")
    request = dict(req, measurement=measurement, candidate=str(source), candidate_sha256=row["digest"],
                   version=row["version"], question=question, test_name="advisor_profile",
                   advisor_profile_probe=True, role_instructions=question)
    command = loop.config.get("supplemental_tests", {}).get("advisor_profile")
    if command:
        from harness.operator_loop import ask
        work = folder / ("measure-" + uuid4().hex[:8])
        work.mkdir()
        answer = ask(command, work, work / "measure", loop.config["timeout_seconds"], request)
    else:
        work, answer = role_call(loop, folder, request, "acceptor", "supplement",
                                 ("observation", "limitations", "status", "detail"), "test")
    status = answer["status"]
    result = {"status": status, "detail": answer["detail"], "work": work.relative_to(loop.root).as_posix()}
    if status == "completed":
        files = [evidence_file(work, name) for name in answer.get("evidence", [])]
        profiles = [p for p in files if p.name.lower().startswith("op_summary") and p.suffix.lower() == ".csv"]
        if len(profiles) != 1:
            raise Blocked("Advisor supplement requires exactly one identified candidate op_summary CSV")
        validation = invoke_engine(folder, answer.get("profile_kernel_name") or loop.config["operator"], profiles[0])
        if not validation["valid"]:
            raise Blocked("Recollect the candidate profile: " + validation["reason"])
        result.update(path=profiles[0].relative_to(loop.root).as_posix(), digest=file_digest(profiles[0]),
                      kernel_name=validation["operator"])
    elif status != "unavailable":
        raise Blocked("Expected completed or unavailable from the Advisor profiling supplement")
    write_json(receipt, result)
    return result


def analysis(loop, folder, req, row, attempt):
    root = loop.root.resolve()
    operator = loop.config["operator"]
    safe_name = operator if re.fullmatch(r"[\w-]+", operator) and not re.fullmatch(r"(?i:CON|PRN|AUX|NUL|(?:COM|LPT)[1-9])", operator) else (
        "op-" + hashlib.sha256(operator.encode()).hexdigest()[:12])
    src = (loop.root / row["source"]).resolve()
    digest = row["digest"]
    if not src.is_relative_to(loop.root.resolve()) or tree_digest(src) != digest:
        raise Blocked("Advisor parent source does not match the frozen version")
    csv, kernel = measured_csv(root, attempt)
    measurement = relative_data(attempt, root)
    if measurement.get("artifact_dir"):
        measurement["artifact_dir"] = archived_path(root, measurement["artifact_dir"]).relative_to(root).as_posix()
    fingerprint = hashlib.sha256(json.dumps([digest, measurement, file_digest(csv) if csv else None],
                                 ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    directory = folder / "advisor" / fingerprint[:20]
    directory.mkdir(parents=True, exist_ok=True)
    ready = directory / "advice.json"
    if ready.exists():
        archived = read_json(directory / "inputs.json")["profile"]
        if archived.get("path"):
            path = archived_path(root, archived["path"])
            if not path.is_file() or file_digest(path) != archived["digest"]:
                raise Blocked("Advisor cache refers to changed profile evidence")
        return read_json(ready)
    request = dict(req, parent_version=row["version"], baseline_version=row["version"], baseline_sha256=digest,
                   baseline=str(src), trace_parent=row, previous_report=attempt)
    if csv:
        validation = invoke_engine(directory, kernel or operator, csv)
        if not validation["valid"]:
            request["rejected_profile"] = dict(path=str(csv), reason=validation["reason"])
            csv = None
    profile = ({"status": "completed", "path": csv.relative_to(root).as_posix(), "digest": file_digest(csv),
                "kernel_name": validation["operator"]}
               if csv else {"status":"unavailable","detail":"Use archived CANNBench measurements"}
               if getattr(loop, "uses_cannbench", False) else collect_profile(loop, directory, request, src, row, attempt))
    profile = relative_data(profile, root)
    for field in ("path", "work"):
        if profile.get(field):
            profile[field] = archived_path(root, profile[field]).relative_to(root).as_posix()
    inputs = {"version": row["version"], "digest": digest, "measurement": measurement,
              "profile": profile, "source": src.relative_to(root).as_posix(),
              "evaluated_advisor_parent": bool(attempt.get("design", {}).get("advisor") and attempt.get("performance"))}
    write_json(directory / "inputs.json", inputs)
    # The upstream engine adds its own session and baseline snapshot directories.
    # Keep those on a short local path while keeping durable records inside the run.
    with staging_directory(Path(gettempdir()).resolve(), "ra-") as scratch:
        data = scratch / "workspace" / "inputs" / safe_name
        data.mkdir(parents=True)
        snapshot(src, data / "code", digest)
        return advance_analysis(loop, directory, scratch, safe_name, request, inputs)


def advance_analysis(loop, directory, scratch, operator, request, inputs):
    root = loop.root.resolve()
    profile = inputs["profile"]
    data = scratch / "workspace" / "inputs" / operator
    if profile.get("path"):
        target = data / "profiling" / "op_summary.csv"
        target.parent.mkdir()
        shutil.copyfile(archived_path(root, profile["path"]), target)
        if file_digest(target) != profile["digest"]:
            raise Blocked("Advisor profile changed during handoff")
    write_json(scratch / "inputs.json", inputs)
    suggestion = directory / "suggestion.json"
    tag_record = directory / "tags.json"
    while True:
        handoff = invoke_engine(scratch, operator, log_folder=directory)
        phase = handoff["phase"]
        if phase == "apply":
            workflow = directory / "workflow.json"
            write_json(workflow, relative_data(read_json(Path(handoff["state"])), scratch, root))
            archive = directory / "workspace.zip"
            temporary = archive.with_suffix(".tmp")
            with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as output:
                for path in sorted((scratch / "workspace").rglob("*")):
                    if not path.is_file():
                        continue
                    member = path.relative_to(scratch)
                    if (member.parts[:2] == ("workspace", "sessions") and len(member.parts) == 4
                            and member.name in {"workflow_state.json", "session.json", "scored_results.json"}):
                        content = relative_data(read_json(path), scratch, root, ROOT)
                        output.writestr(member.as_posix(), json.dumps(content, ensure_ascii=False, indent=2))
                    else:
                        output.write(path, member.as_posix())
            temporary.replace(archive)
            result = dict(read_json(suggestion), parent=inputs["version"], source_digest=inputs["digest"],
                          evidence=(directory / "inputs.json").relative_to(root).as_posix(),
                          workflow=workflow.relative_to(root).as_posix(), workspace=archive.relative_to(root).as_posix())
            write_json(directory / "advice.json", result)
            return result
        subskill = SKILL / "subskills" / (handoff["subskill"] + ".md")
        runtime_profile = (dict(profile, path=str(archived_path(root, profile["path"])))
                           if profile.get("path") else profile)
        role_request = dict(request, parent_measurement=request["previous_report"],
                            advisor_inputs=dict(inputs, source=request["baseline"], profile=runtime_profile),
                            advisor_step=dict(handoff, subskill_path=str(subskill)))
        if phase == "tag":
            role_request["role_instructions"] = (
                "执行 code_tag.md，依据 inputs 的父版本源码、报告和 CSV 返回 summary 与 tags 对象。"
                "对象包含 domain_tags、symptom_tags、context_tags 数组及逐标签 evidence 字典。"
                "缺少有效 profiling 时记录 missing_inputs，symptom_tags 留空，只做代码假设。")
            if tag_record.is_file():
                tags = read_json(tag_record)
            else:
                _, answer = role_call(loop, directory, role_request, "implementer", "advisor_tag", ("summary",), "review")
                tags = answer.get("tags")
            validate_tags(tags, bool(handoff.get("profile")))
            write_json(tag_record, tags)
            target = Path(handoff["tag_file"])
            target.parent.mkdir(parents=True, exist_ok=True)
            write_json(target, tags)
        elif phase == "suggest":
            role_request["role_instructions"] = (
                "按 advisor_step.route 和指定的子技能读取评分、父版本源码及证据，"
                "返回 actionable recommendation 和 expected_signal 两个字符串。请写明文件或代码段、"
                "改动及可验证指标，区分实测和假设。不要在分析阶段改写候选或另起构建。")
            if suggestion.is_file():
                answer = read_json(suggestion)
            else:
                _, answer = role_call(loop, directory, role_request, "implementer", "advisor_suggest",
                                      ("recommendation", "expected_signal"), "review")
                write_json(suggestion, dict(answer, route=handoff["route"], subskill=handoff["subskill"],
                                            profiling_status=profile["status"]))
            scored = directory / "scored.json"
            write_json(scored, relative_data(read_json(Path(handoff["scored"])), scratch, root))
            write_json(suggestion, dict(read_json(suggestion), scored=scored.relative_to(root).as_posix()))
            Path(handoff["suggestion_file"]).write_text(answer["recommendation"]+"\n"+answer["expected_signal"],
                                                        encoding="utf-8")
        else:
            raise Blocked(f"Unexpected Advisor phase {phase}")


def validate_tags(tags, measured):
    if not isinstance(tags, dict) or tags.get("auto_generated") or not isinstance(tags.get("evidence"), dict):
        raise Blocked("Advisor expects evidence-backed code_tag output")
    for field in ("domain_tags", "symptom_tags", "context_tags"):
        values = tags.get(field)
        if not isinstance(values, list) or any(not isinstance(v, str) or not tags["evidence"].get(v) for v in values):
            raise Blocked(f"Invalid Advisor tag evidence for {field}")
    if not tags["domain_tags"] or (not measured and tags["symptom_tags"]):
        raise Blocked("Advisor requires code domain tags; measured symptom tags require a valid profile")


def for_design(loop, folder, req, inherited, previous_report):
    state = loop.state
    policy = loop.library["mapping"].get("iteration_advisor", {"from_round": 2})
    if state["round"] < policy["from_round"]:
        return {}
    parents = batch.eligible_parents(state) if batch.active(state) else ([inherited] if inherited else [])
    if not parents and state.get("baseline"):
        parents = [dict(source=state["baseline"], digest=state["baseline_sha256"], version=req["baseline_version"])]
    advice = {}
    for row in parents:
        if row.get("slot_kind") in {"potential", "accuracy_repair"}:
            continue
        report = previous_report or {}
        if not report and state.get("previous_report"):
            report = read_json(loop.root / state["previous_report"])
        if row.get("round"):
            file = loop.root / "rounds" / f"{row['round']:03d}" / "report.json"
            report = read_json(file)
        attempts = report.get("attempts", [report])
        measurement = next((v for v in reversed(attempts) if v.get("candidate_sha256") == row["digest"]), {})
        advice[row["version"]] = analysis(loop, folder, req, row, measurement)
    return advice
