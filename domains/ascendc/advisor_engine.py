"""Step the pinned upstream Advisor until it needs the implementer or reaches APPLY."""
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "vendor/cannbot-cake/skills/code-performance-advisor"
sys.path.insert(0, str(SKILL / "scripts/analysis_engine"))
sys.path.insert(1, str(ROOT))

from cli import update_index
from context_keys import CK
from workflow import Phase, WorkflowEngine, WorkflowPaused, _announce_subskill
from harness.runtime import read_json, write_json


def advance(folder, operator):
    # Match upstream bootstrap.sh, with an index private to this experiment.
    index = folder / "rule-index.json"
    if not index.exists():
        rules = sorted((SKILL / "assets/rules/special_rules").glob("R_*/R_*.md"))
        if not rules:
            raise ValueError("Advisor rules are missing")
        temporary = folder / "building-index.json"
        write_json(temporary, {"rules": []})
        for rule in rules:
            update_index(temporary, rule, False)
        temporary.replace(index)
    session = folder / "session-id.json"
    inputs = read_json(folder / "inputs.json")
    engine = WorkflowEngine(operator, profile_operator=inputs["profile"].get("kernel_name"), session_id=read_json(session) if session.exists() else None,
                            workspace=folder / "workspace", rule_index=index)
    write_json(session, engine.session_id)
    engine._init_or_resume_state()
    if engine.state.phase == Phase.INIT and inputs.get("evaluated_advisor_parent"):
        engine.state.context[CK.OPTIMIZATION_ROUNDS] = 1
    while engine.state.phase != Phase.APPLY:
        try:
            engine._execute_phase()
        except WorkflowPaused as pause:
            engine._record_pause(pause)
            break
    state = engine.state
    if inputs["profile"]["status"] == "completed" and not state.context.get(CK.PROFILING_DATA):
        raise ValueError("Upstream INIT did not extract the validated parent profile")
    data = {"phase": state.phase.value, "state": str(engine.state_file),
            "profile": state.context.get(CK.PROFILING_DATA), "session": engine.session_id}
    if state.phase == Phase.TAG:
        data.update(tag_file=str(engine.pm.get_tag_file(operator)), subskill="code_tag")
    elif state.phase == Phase.SUGGEST:
        from workflow import RouteDecision
        route = state.context[CK.ROUTE]
        dest = engine.session_dir / "suggestions"
        data.update(route=route, subskill=_announce_subskill(RouteDecision(**route), dest),
                    scored=str(engine.session_dir / "scored_results.json"), suggestion_file=str(dest / "rsi.md"))
    elif state.phase != Phase.APPLY:
        raise ValueError(f"Unexpected Advisor handoff {state.phase}")
    write_json(folder / "handoff.json", data)


if __name__ == "__main__":
    directory = Path(sys.argv[1]).resolve()
    if len(sys.argv) == 4:
        from profiling_extractor import ProfilingExtractor
        try:
            profile = ProfilingExtractor(Path(sys.argv[3]), target_op_name=sys.argv[2]).extract()
            if not math.isfinite(profile.task_duration_us) or profile.task_duration_us <= 0:
                raise ValueError("missing positive Task Duration(us)")
            validation = {"valid": True, "operator": profile.op_name}
        except (ValueError, KeyError, OSError, TypeError) as exc:
            validation = {"valid": False, "reason": str(exc)}
        write_json(directory / "profile-validation.json", validation)
    else:
        advance(directory, sys.argv[2])
