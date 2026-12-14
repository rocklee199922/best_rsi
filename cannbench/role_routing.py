"""Confirm the DeepSeek session model before making a role request visible."""

from datetime import datetime, timezone
from pathlib import Path
import time

from cannbench.campaign import Bridge, active_handoff, session_log
from harness.model_policy import record_assessment, role_tier
from harness.runtime import read_json, run_lock, write_json


def confirm_model(bridge, session, allowed, desired, provider=None):
    def get():
        remote = bridge.call("dsh_get_session", sessionId=session)
        return remote.get("session", remote)

    remote = get()
    route = remote["model"]
    destination = provider or route["provider"]
    if route["provider"] not in allowed or destination not in allowed:
        raise ValueError("Unexpected provider at role handoff")
    if (route["provider"], route["model"]) != (destination, desired):
        if remote["state"].get("running") or remote["state"].get("queue") or remote.get("pendingInteractions"):
            return None
        bridge.call("dsh_configure_session", sessionId=session, model={"provider": destination, "model": desired})
        checked = get()["model"]
        if (checked["provider"], checked["model"]) != (destination, desired):
            raise ValueError("DeepSeek did not confirm the role model")
    return {"provider": destination, "model": desired}


def release_answered_poll(bridge, handoff, config, desired):
    """Release a finished turn only if its latest tool is polling an empty inbox."""
    session = config["session"]
    remote = bridge.call("dsh_get_session", sessionId=session)
    remote = remote.get("session", remote)
    provider = remote["model"]["provider"]
    matching = remote["model"]["model"] == desired and provider == config.get("target_provider", provider)
    if (matching or remote["model"]["provider"] not in config["providers"]
            or not remote["state"].get("running") or remote["state"].get("queue") or remote.get("pendingInteractions")
            or active_handoff(handoff.parent)):
        return False
    latest = max((handoff / "inbox").glob("*.json"), key=lambda p: p.stat().st_mtime, default=None)
    if not latest or not (handoff / "answers" / latest.name).is_file():
        return False
    if not session_log(session, 0).get("pollingInbox"):
        return False
    bridge.call("dsh_send_message", sessionId=session, mode="steer", wait=False,
                text="上一条 RSI 角色答案已归档。请结束本会话当前轮次，下一条请求会由控制器按角色模型派发。")
    return True


def prepare(handoff, request, request_id, deadline):
    run = handoff.parent / "run"
    state = read_json(run / "state.json")
    memory_path = handoff / "role-policy-state.json"
    memory = read_json(memory_path) if memory_path.exists() else {}
    bridge = Bridge()
    next_poll_check = time.monotonic() + 15
    released = False
    config = None
    while time.time() < deadline:
        try:
            with run_lock(handoff):
                latest = read_json(handoff / "model-routing.json")
                if latest != config:
                    config = latest
                    tier, reason, evidence = role_tier(run, state, request, config, memory)
                    desired = config[tier + "_model"]
                route = confirm_model(bridge, config["session"], config["providers"], desired, config.get("target_provider"))
                if not route and not released and time.monotonic() >= next_poll_check:
                    next_poll_check = time.monotonic() + 30
                    released = release_answered_poll(bridge, handoff, config, desired)
        except ValueError as exc:
            if "cannot acquire run lock" not in str(exc):
                raise
            route = None
        if route:
            break
        time.sleep(2)
    else:
        raise ValueError("Previous DeepSeek turn has not released the session for the requested model")
    receipt = {"request": request_id, "round": request["round"], "action": request["action"], "role": request["role"],
               "session": config["session"], **route, "tier": tier, "reason": reason, "evidence": evidence,
               "confirmed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    write_json(Path.cwd() / "role-model.json", receipt)
    request["model_routing"] = receipt
    request["role_instructions"] = request.get("role_instructions", "") + (
        " 写入本请求的答案后请结束当前会话轮次，下一角色由控制器根据模型分配并重新唤起。")
    if tier == "high" and request["role"] == "designer":
        if request["action"] == "design":
            memory.update(designer_round=request["round"], design_evidence=evidence)
        request["role_instructions"] = request.get("role_instructions", "") + (
            " 基于触发记录核对精度失败用例或逐例耗时，指出要验证的原因、具体改动和成功信号。")
    elif tier == "high" and request["role"] == "implementer":
        request["role_instructions"] = request.get("role_instructions", "") + (
            " 优先修复 model_routing.evidence 中已核实的设计要求与提交源码差异。")
    if request["action"] == "assess" and request["measurement"]["outcome"] == "precision_failed":
        request["role_instructions"] = request.get("role_instructions", "") + (
            " 若有具体证据表明实现偏离设计，可另返回 implementation_mismatch 对象："
            "case 为失败用例编号字符串、requirement 为 design 中明确要求的逐字引用、file 为冻结候选内的相对路径、"
            "code 为该文件中违背要求的源码原文。同一缺陷沿用同一条要求及用例。"
            "若已按设计实现仍失败，可返回 implementation_follows_design=true。无充分证据则省略。")
    return run, state, memory_path, memory, config["implementation_failures"]


def finish(context, request, answer):
    run, state, memory_path, memory, limit = context
    if request["action"] == "assess":
        record_assessment(run, state, request, answer, memory, limit)
    write_json(memory_path, memory)
