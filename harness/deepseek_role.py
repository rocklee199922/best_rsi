"""Dispatch one RSI role request to a persistent, model-pinned native DeepSeek Harness chat."""
import argparse
import json
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cannbench.campaign import Bridge
from domains.ascendc.skills import restrict_target_skills
from harness.runtime import read_json, write_json
from harness.session_role import REQUIRED_FIELDS


def session_status(bridge, sid, **options):
    result = bridge.call("dsh_get_session", sessionId=sid, **options)
    session = result.get("session", result)
    # Newer desktop bridges expose the configured route in modelSelection.next.
    selection = (session.get("projections") or {}).get("modelSelection") or {}
    route = selection.get("next") or session.get("model")
    if isinstance(route, dict):
        session = dict(session, model=route)
    return session


def read_model_override(handoff):
    path = handoff / "deepseek-model.json"
    if not path.is_file():
        return None
    route = read_json(path)
    if (not isinstance(route, dict) or route.keys() != {"provider", "model"}
            or not all(isinstance(v, str) and v.strip() for v in route.values())):
        raise ValueError(f"Expected provider and model in {path}")
    return route


def ensure_session_model(bridge, sid, route, *, allow_switch=False):
    status = session_status(bridge, sid)
    active = status.get("model", {})
    if all(active.get(key) == value for key, value in route.items()):
        return
    state = status["state"]
    if not allow_switch or state.get("running") or state.get("queue") or status.get("pendingInteractions"):
        raise RuntimeError(f"Cannot switch model at this role handoff: {sid}")
    bridge.call("dsh_configure_session", sessionId=sid, model=route)
    active = session_status(bridge, sid).get("model", {})
    if not all(active.get(key) == value for key, value in route.items()):
        raise RuntimeError(f"DeepSeek did not confirm the requested route: {sid}")


def session_catalog(request, sid, delivered, path):
    """Offer descriptions once per persistent implementer session, while keeping paths discoverable."""
    if request["role"] != "implementer":
        return None
    ctx = request["skill_context"]
    previous = delivered.get("skills", {}) if delivered.get("session") == sid else {}
    entries = ctx["available_skills"]
    catalog = {"session": sid, "skills": {**previous, **entries}}
    # Preserve direct links to the diagnostics required by this particular failure.
    required = set(request.get("required_diagnostics", []))
    reused = sorted(name for name, entry in entries.items() if previous.get(name) == entry and name not in required)
    if reused:
        ctx["reused_skills"] = reused
        ctx["previous_skill_catalog"] = str(path)
        for name in reused:
            del entries[name]
    return catalog


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model", required=True)
    args = parser.parse_args()
    request = json.load(sys.stdin.buffer)
    experiment = Path(request["experiment_directory"]).resolve()
    work = Path.cwd().resolve()
    if not work.is_relative_to(experiment / "run" / "rounds"):
        raise ValueError("Unexpected work directory")
    if request["action"] == "implement" and request.get("bootstrap") and request.get("precision_repair_protocol"):
        draft = Path(request["candidate"]).resolve(strict=True)
        scaffold = experiment / "template" / "scaffold"
        if draft == work / "candidate" and scaffold.is_dir() and not any(draft.iterdir()):
            shutil.copytree(scaffold, draft, dirs_exist_ok=True)
    role = request["role"]
    if role not in ("implementer", "acceptor"):
        raise ValueError(role)
    actor = role if role == "acceptor" else f"implementer-{request['trace_lane']}"
    handoff = experiment / "handoff"
    handoff.mkdir(exist_ok=True)
    identity = handoff / (actor + ".json")
    override = read_model_override(handoff)
    route = override or {"provider": args.provider, "model": args.model}
    bridge = Bridge()
    if identity.is_file():
        sid = read_json(identity)["session"]
    else:
        new = bridge.call("dsh_create_session", cwd=str(experiment), title=f"{request['operator']} · {actor} · {experiment.name}",
                          model=route, permissionPreset="workspace-write")
        sid = new.get("sessionId") or new.get("session", {}).get("sessionId")
        if not sid:
            raise RuntimeError("Session creation returned no session id")
        write_json(identity, {"session":sid, "role":role, "actor":actor, **route})
    ensure_session_model(bridge, sid, route, allow_switch=override is not None)
    if override:
        write_json(work / "role-model.json", {"session": sid, "role": role, "action": request["action"], **route})
    inbox = work / "role" / "request.json"
    # A running controller can have frozen an earlier projection of the same upstream bindings.
    original = set(request["skill_context"]["available_skills"])
    restrict_target_skills(request["skill_context"], request["environment"], [*request["tags"], request["operator"]])
    catalog_file = handoff / (actor + "-skill-catalog.json")
    delivered = read_json(catalog_file) if role == "implementer" and catalog_file.is_file() else {}
    catalog = session_catalog(request, sid, delivered, catalog_file)
    if original != set(request["skill_context"]["available_skills"]) or catalog:
        inbox = work / "role" / "effective-request.json"
        write_json(inbox, request)
    answer = work / "role-answer.json"
    required = REQUIRED_FIELDS[request["action"]]
    prompt = (f"你是 RSI 的{'实现者' if role == 'implementer' else '验收者'}，本次动作为 {request['action']}。"
              f"读取完整请求 {inbox}，按该请求的路径、契约、可用 skill 与轨迹执行本次工作。"
              "按阶段及 description 选择，用原生 read 直接打开 skill_context.available_skills 中的 path 及引用文件。规格需含可机读 inputs、outputs、math_semantics.formula。"
              "reference 时优先原样使用官方 golden.py。"
              "使用本机工作区文件工具，真实写入指定产物；构建、真机测试、排名和官网操作由控制器负责。"
              f"将一个 UTF-8 JSON 对象写到 {answer}，必填字段 {list(required)}。"
              "design/assess 遵循请求中的 history_check、诊断等字段，review 的 experiences 按 experience_sources 证据填写。"
              "只完成当前请求并结束本轮；不要运行另一个 RSI 控制器。")
    prompt += (" 优先用原生 read / glob / write / edit 工具访问指定文件。"
               "若本机 shell 报 Windows ACL 错，直接用原生 read/write/edit 完成本轮，不需要修改或诊断系统权限。规格阶段只需核对本次冻结的官方文件。"
               "本机未安装 PyTorch 时记录验证环境，设备测试走既有适配器。RSI 负责输入解析、语法检查、冻结和真机编译；写完 role-answer.json 后直接结束。")
    if request["action"] == "specify" and not request.get("cannbench_only"):
        prompt += " 在 specification_output 同目录生成独立可读的 pytorch_reference.py。"
    if request["action"] == "specify" and request.get("precision_repair_protocol") and not request.get("cannbench_only"):
        prompt += (" 在 math_semantics.invariants 冻结可测性质，以字符串或带 description 的对象表示。"
                   "验收者会提供匹配的设备探针，所有 CANNBench 算子可走该接口。")
    if request["action"] == "implement" and request.get("bootstrap") and request.get("precision_repair_protocol"):
        prompt += " 首次空候选目录已由适配器准备官方工程骨架；请生成实际的 kernel、绑定与构建文件，并通过提交交给目标机构建。"
    if request["action"] == "test":
        prompt += " observation 和 limitations 都填写为非空字符串。多条限制写入同一个字符串。"
    if request["action"] == "review":
        prompt += " lesson、applicability、next_experiment 都填写为非空字符串。多条内容写入同一个字符串。"
    if request.get("required_diagnostics"):
        prompt += (" 本次必须按失败类型读取 " + "、".join(request["required_diagnostics"]) +
                   "。先核实失败证据。在同一份答复的 skill_references 逐项写明 skill、reference 和 effect。")
    if request.get("official_golden_source"):
        prompt += (" Harness 已逐字节复制冻结官方 golden.py，回复后由 Harness 校验文件哈希及冻结规格。"
                   " 用原生 read 核对参考实现的接口和语义，在 summary 简述；保留 golden.py 原样。")
        if request.get("cannbench_only"):
            prompt += " 数值验证由 CANNBench 真机测试阶段执行。本阶段核对官方参考文件的接口即可。"
        else:
            prompt += " 生成配套探针。"
    if request["action"] == "reference" and request.get("precision_repair_protocol") and not request.get("cannbench_only"):
        prompt += (" 若规格 math_semantics.invariants 非空，验收者同时在 reference_output 写 invariant_probe.py。"
                   "接口 python invariant_probe.py task_dir reports_dir names_json candidate_src；输入 names_json 是 {names:[精确描述]}。"
                   "在独立设备探针上针对官方每个 case 用安装的 cann_bench 原生候选实际计算并检查每项冻结不变量，独立 CPU Golden 对照。"
                   "每个 case 的测试张量尺寸可依所验证性质选取有代表性的边界，但须明确记录覆盖和形状。"
                   "写 reports_dir/invariants.json，含 names 原序、kinds(对应唯一键)、cases 字典；"
                   "每个用例含 checks 字典，每个 kind 含非负实测 max_error 和冻结 tolerance。异常记 errors，"
                   "绝不硬填零或使用 Golden 代替候选。可参照框架 cannbench/invariant_probe.py 的 ABI。")
    if request["skill_context"].get("reused_skills"):
        prompt += " 本会话已收过的条目在 reused_skills，沿用先前资料；需要原文时按名字查 previous_skill_catalog。"
    if request.get("advisor_step") or request.get("advisor_profile_probe"):
        prompt = (f"你是 RSI {role}。读取完整请求 {inbox}，执行 role_instructions。"
                  "分析步骤按 advisor_step.subskill_path 读取子技能，输出 JSON；补测步骤真实采集或报告 unavailable。"
                  f"将结果写入 {answer}，必填字段 {list(required)}。完成当前交接后结束。")
    # A transport failure can leave the prior turn running after its RSI worker exits.
    # Let that turn settle before the replacement worker sends another request.
    while True:
        state = session_status(bridge, sid)["state"]
        if not state.get("running") and not state.get("queue"):
            break
        bridge.call("dsh_wait_session", sessionId=sid, afterSeq=state["cursor"],
                    timeoutMs=12000, maxMessages=1)
        time.sleep(2)
    bridge.call("dsh_send_message", sessionId=sid, text=prompt, wait=True, timeoutMs=8000)
    while True:
        status = session_status(bridge, sid)
        state = status["state"]
        if request["action"] in {"implement", "repair"} and answer.is_file():
            try:
                submitted = read_json(answer)
            except (ValueError, OSError):
                submitted = None
            if (isinstance(submitted, dict) and isinstance(submitted.get("summary"), str)
                    and submitted["summary"].strip() and any((work / "candidate").iterdir())):
                # A valid receipt is the handoff; RSI snapshots the draft before building.
                if state.get("running") and not state.get("queue"):
                    bridge.call("dsh_cancel_session", sessionId=sid)
                break
        if status.get("turnSettled") and not state.get("running") and not state.get("queue"):
            if not answer.is_file():
                raise RuntimeError(f"{sid} settled without writing {answer}")
            break
        wait_started = time.monotonic()
        reply = bridge.call("dsh_wait_session", sessionId=sid, afterSeq=state["cursor"],
                            timeoutMs=12000, maxMessages=1)
        poll_interval = 4 if reply.get("reason") == "input-required" else 2
        # An idle session with queued input can return immediately.
        remaining = poll_interval - (time.monotonic() - wait_started)
        if remaining > 0:
            time.sleep(remaining)
    for attempt in range(6):
        try:
            value = read_json(answer)
            break
        except (ValueError, OSError):
            if attempt == 5:
                raise
            time.sleep(.3)
    if not isinstance(value,dict) or any(k not in value for k in required):
        raise ValueError(f"Invalid role answer at {answer}")
    if catalog:
        write_json(catalog_file, catalog)
    sys.stdout.buffer.write(json.dumps(value,ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()

