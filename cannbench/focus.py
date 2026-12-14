"""Optional scope for local CANNBench campaigns and automatic website submissions."""

from pathlib import Path

from harness.runtime import nonempty_text, read_json


def active_focus(runs):
    path = runs / "active-focus.json"
    if not path.exists():
        return None
    focus = read_json(path)
    run = focus.get("run")
    if (not nonempty_text(run) or Path(run).name != run or run in {".", ".."}
            or not nonempty_text(focus.get("model")) or not nonempty_text(focus.get("operator"))
            or read_json(runs / run / "run/config.json").get("operator") != focus["operator"]):
        raise ValueError("Invalid active CANNBench experiment scope")
    return focus
