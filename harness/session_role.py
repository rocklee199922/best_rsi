# -*- coding: utf-8 -*-
"""Session role adapter: hands each RSI role request to THIS DeepSeek Harness
session (zhipu/glm-5.3) and waits for its real answer.

Protocol (file-based handoff, no external LLM shim):
  1. Harness operator_loop.role() spawns this script with the stage request
     on stdin.
  2. This adapter exchanges inbox and answer files in the experiment's handoff/
     directory. Legacy runs use RSI_HANDOFF_DIR.
  3. The lead session of THIS DSH conversation watches the inbox, performs the
     real stage work (specification / golden / candidate source / analysis)
     according to the actual request content and the loaded skills, writes the
     produced artifacts to the paths named in the request, and answers with a
     JSON object in answers/<id>.json.
  4. This adapter streams that answer to stdout; the state machine then
     verifies the outputs itself (frozen contracts, digests, gates).

No answer is ever synthesized here. On timeout the phase exits non-zero and
the state machine records a blocked phase that can be resumed.
"""

import json
import os
import sys
import time
import uuid
from pathlib import Path

REQUIRED_FIELDS = {
    "advisor_tag": ("summary", "tags"),
    "advisor_suggest": ("recommendation", "expected_signal"),
    "specify": ("summary",),
    "reference": ("summary",),
    "design": ("structure", "hypothesis", "expected_signal"),
    "implement": ("summary",),
    "repair": ("summary",),
    "test": ("observation", "limitations"),
    "review": ("lesson", "applicability", "next_experiment"),
    "assess": ("decision", "reason"),
    "supplement": ("observation", "limitations"),
}


def publish_request(handoff, request, request_id, deadline):
    inbox, answers = handoff / "inbox", handoff / "answers"
    inbox.mkdir(parents=True, exist_ok=True)
    answers.mkdir(parents=True, exist_ok=True)
    # The RSI run lock serializes role calls for this run. An unanswered older
    # request for the same run can only belong to an interrupted invocation.
    run = request.get("experience_context", {}).get("run_directory")
    if run:
        for path in inbox.glob("*.json"):
            if (answers / path.name).exists():
                continue
            try:
                old = json.loads(path.read_text(encoding="utf-8-sig"))
            except (FileNotFoundError, json.JSONDecodeError):
                continue
            if old.get("request", {}).get("experience_context", {}).get("run_directory") == run:
                retired = handoff / "superseded"
                retired.mkdir(exist_ok=True)
                path.rename(retired / path.name)
    record = {"id": request_id, "action": request["action"], "role": request.get("role"),
              "created_at": time.time(), "expires_at": deadline}
    if "role_instructions" in request:
        record["role_instructions"] = request["role_instructions"]
        record["available_skills"] = request["skill_context"]["available_skills"]
    record["request"] = request
    temporary = inbox / f"{request_id}.tmp"
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(inbox / f"{request_id}.json")


def main():
    request = json.load(sys.stdin.buffer)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from domains.ascendc.skills import prepare_role_request
    prepare_role_request(request)
    action = request["action"]
    # A running pre-upgrade driver has the old scorer in memory. At a role
    # boundary its raw measurement is durable and can be reused on resume.
    measurement = request.get("measurement") or {}
    if (action in ("test", "assess") and measurement.get("cannbench", {}).get("pairs")
            and measurement.get("outcome") in ("improved", "no_gain", "regressed")
            and "cannbench_score_delta" not in measurement):
        sys.stderr.write("Paired measurement saved. Resume this run with the updated CANNBench score and speed rule.\n")
        return 2
    experiment = request.get("experiment_directory")
    handoff = Path(experiment) / "handoff" if experiment else Path(os.environ["RSI_HANDOFF_DIR"])
    if action == "assess" and not request.get("performance_review_protocol"):
        # Assessment starts after the physical measurement is committed to state.json.
        # Yield this boundary to the existing supervisor; a resume reuses that measurement.
        from harness.performance_review import enabled
        run = handoff.parent / "run"
        if (run / "config.json").is_file() and enabled(run, json.loads((run / "config.json").read_bytes())):
            sys.stderr.write("Performance review enabled. Resume the saved assessment with the updated RSI controller.\n")
            return 2
    request_id = f"{action}-{uuid.uuid4().hex[:12]}"
    deadline = time.time() + float(os.environ.get("RSI_HANDOFF_TIMEOUT", "840"))
    # Long-lived campaigns may still have the previous operator loop in memory.
    legacy_request = action in {"design", "assess", "implement", "repair"} and not request.get("precision_repair_protocol")
    missing_precision = request.get("role") == "designer" and "cannbench_precision" not in request
    if legacy_request or missing_precision:
        run = handoff.parent / "run"
        if (run / "config.json").is_file():
            repo = Path(__file__).resolve().parents[1]
            measure = json.loads((run / "config.json").read_bytes()).get("measure", [])
            if len(measure) == 3 and Path(measure[1]).resolve() == repo / "cannbench/adapter.py":
                sys.path.insert(0, str(repo))
                from cannbench.precision import attach, repair_targets
                if legacy_request:
                    state = json.loads((run / "state.json").read_bytes())
                    attempts = state.get("history", [])
                    if not attempts and state.get("previous_report"):
                        attempts = json.loads((run / state["previous_report"]).read_bytes()).get("attempts", [])
                    if attempts and repair_targets(attempts[-1], run, request["operator"]):
                        sys.stderr.write("Precision failure archived. Resume this phase with the updated RSI repair policy.\n")
                        return 2
                if missing_precision:
                    attach(request, run, Path(measure[2]))
    routed = None
    if (handoff / "model-routing.json").is_file():
        # This adapter is invoked by absolute filename from the candidate's work directory.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from cannbench import role_routing
        routed = role_routing.prepare(handoff, request, request_id, deadline)
    if request.get("precision_recovery"):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from cannbench.precision import highlight_repair
        highlight_repair(request)
    publish_request(handoff, request, request_id, deadline)
    answer_path = handoff / "answers" / f"{request_id}.json"
    while not answer_path.is_file():
        if time.time() >= deadline:
            sys.stderr.write(
                f"session_role: no answer for {request_id} within "
                f"{os.environ.get('RSI_HANDOFF_TIMEOUT', '840')}s\n")
            return 2
        time.sleep(2)

    answer = json.loads(answer_path.read_text(encoding="utf-8"))
    if not isinstance(answer, dict):
        sys.stderr.write(f"session_role: answer for {request_id} is not an object\n")
        return 2
    missing = [k for k in REQUIRED_FIELDS.get(action, ()) if not answer.get(k)]
    if missing:
        sys.stderr.write(f"session_role: answer misses required fields {missing}\n")
        return 2
    if not isinstance(answer.get("used_experience_ids", []), list):
        sys.stderr.write("session_role: used_experience_ids must be a list\n")
        return 2
    if routed is not None:
        role_routing.finish(routed, request, answer)
    (Path.cwd() / "role-answer.json").write_text(
        json.dumps(answer, ensure_ascii=False, indent=2), encoding="utf-8")
    sys.stdout.buffer.write(json.dumps(answer, ensure_ascii=False).encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
