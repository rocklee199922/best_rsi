"""CAKE files used by RSI for individual operator-engineering steps."""

from pathlib import Path

ADVISOR = "code-performance-advisor"
SKILLS = frozenset({ADVISOR})
ADVISOR_PAGE = "references/standards/csv_systematic_analysis_framework.md"
ADVISOR_DESCRIPTION = "根据 msprof 的 op_summary CSV 核对指标、区分访存和计算瓶颈。"
ADVISOR_FILE = f"vendor/cannbot-cake/skills/{ADVISOR}/{ADVISOR_PAGE}"
ROLE_SCOPE = "只提取本角色所需的算子技术资料。轮次、候选、派发、验收和经验写入由 RSI 管理。"


def from_cake(entry):
    path = str(entry.get("file") or entry.get("path", "")).replace("\\", "/")
    return entry.get("source") == "cannbot-cake" or "vendor/cannbot-cake/" in path


def restrict_request(request):
    """Old drivers can still send their previous catalog to a fresh role process."""
    context = request.get("skill_context", {})
    entries = context.get("available_skills", {})
    excluded = {name for name, entry in entries.items() if from_cake(entry) and name not in SKILLS}
    for name in excluded:
        del entries[name]
    for phase in context.get("phases", []):
        phase["skills"] = [name for name in phase.get("skills", []) if name not in excluded]
    if ADVISOR in entries and request.get("action") not in {"advisor_tag", "advisor_suggest"}:
        entry = entries[ADVISOR]
        entry.update(path=str(Path(__file__).resolve().parents[2] / ADVISOR_FILE),
                     description=ADVISOR_DESCRIPTION, disable_model_invocation=True)
        entry.pop("reference_path", None)
    if context and ROLE_SCOPE not in context.get("instructions", ""):
        context["instructions"] = context.get("instructions", "") + " " + ROLE_SCOPE
