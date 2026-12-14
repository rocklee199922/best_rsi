"""Counterfactual delivery of the exact cards present in archived role requests."""

from collections import Counter
from pathlib import Path

from harness import card_policy, experience
from harness.runtime import read_json


def archived_runs(project):
    return [p.parent for group in ("cannbench/runs", ".rsi/experiments")
            for p in (project / group).glob("*/run/state.json")]


def audit(roots, *, exclude_operator=None):
    coverage = Counter()
    stats = {}
    examples = {}
    operators = {}
    for profile in card_policy.POLICIES[1:]:
        stats[profile], examples[profile], operators[profile] = Counter(), {}, set()
    for root in sorted(set(p.resolve() for p in roots)):
        state = read_json(root / "state.json")
        if state.get("workflow") != "operator/v1" or not state.get("previous_report"):
            continue
        config = read_json(root / "config.json")
        if exclude_operator and config["operator"].casefold() == exclude_operator.casefold():
            continue
        last = int(Path(state["previous_report"]).parent.name)
        seen = set()
        committed = {p.parent.name for p in (root / "rounds").glob("*/report.json")
                     if p.parent.name.isdecimal() and int(p.parent.name) <= last}
        coverage["runs"] += 1
        coverage["rounds"] += len(committed)
        for event in state.get("events", []):
            work = Path(event["work"])
            if (event["action"] not in {"test", "assess", "implement", "repair"} or work in seen or len(work.parts) != 3
                    or work.parts[0] != "rounds" or work.parts[1] not in committed):
                continue
            seen.add(work)
            logs = root / work / "role"
            if not (logs / "experience.json").is_file() or not (logs / "request.json").is_file():
                coverage["missing_role_record"] += 1
                continue
            credit = read_json(logs / "experience.json")
            if credit.get("card_policy", card_policy.ORIGINAL) != card_policy.ORIGINAL:
                coverage["already_treated"] += 1
                continue
            req = read_json(logs / "request.json")
            # Earlier archives record the loop phase "implement" even when the
            # request sent to its role was a repair.
            if event["action"] == "implement" and req.get("action") != "repair":
                continue
            context = req.get("experience_context") or {}
            cards = context.get("cards")
            if (not isinstance(cards, list) or not isinstance(credit.get("adopted"), list)
                    or [c["id"] for c in cards] != [c["id"] for c in credit.get("injected", [])]
                    or context.get("stages") != credit.get("stages") or
                    not (req.get("action") == event["action"] or
                         (event["action"] == "implement" and req.get("action") == "repair"))):
                coverage["unmatched_audit"] += 1
                continue
            coverage["matched_requests"] += 1
            coverage[req["action"] + "_requests"] += 1
            before = [c["id"] for c in cards]
            adopted = set(credit["adopted"]).intersection(before)
            for profile, counters in stats.items():
                if profile == card_policy.BUILD_BRIDGE:
                    if not card_policy.needs_build_card(req, context["stages"], cards, config.get("knowledge_top_k", 3)):
                        continue
                    counters["repair_requests_with_spare_slot"] += 1
                proposed = card_policy.apply(profile, req, context["stages"], cards,
                    bridge=lambda: card_policy.build_bridge(root, state, config, req, context["stages"],
                                                           cards, experience.store_for_run(root)))
                after = [c["id"] for c in proposed]
                if after == before:
                    continue
                op = req["operator"]
                operators[profile].add(op)
                counters["changed_requests"] += 1
                removed = set(before) - set(after)
                counters["delivery_slots_added"] += len(set(after) - set(before))
                counters["delivery_slots_removed"] += len(removed)
                lost = adopted & removed
                up = {i for i in adopted - lost if after.index(i) < before.index(i)}
                down = {i for i in adopted - lost if after.index(i) > before.index(i)}
                counters["cited_cards_removed"] += len(lost)
                counters["cited_cards_moved_up"] += len(up)
                counters["cited_cards_moved_down"] += len(down)
                category = "counterexample" if lost or down else "cited_card_earlier" if up else "changed"
                sample = examples[profile].setdefault(category, [])
                if len(sample) < 3 and not any(s["operator"] == op for s in sample):
                    sample.append(dict(operator=op, request=str(logs / "request.json"),
                                       audit=str(logs / "experience.json"), delivered=before,
                                       proposed=after, cited=sorted(adopted)))
    result = {}
    for profile, counts in stats.items():
        # New bridge cards have never been seen at this historical handoff. A
        # retrospective exposure cannot demonstrate their use or fix a build.
        eligible = (profile != card_policy.BUILD_BRIDGE and len(operators[profile]) >= 2 and not counts["cited_cards_removed"]
                    and not counts["cited_cards_moved_down"] and
                    (counts["delivery_slots_removed"] if profile == card_policy.PERFORMANCE
                     else counts["cited_cards_moved_up"]) > 0)
        result[profile] = dict(counts=counts, operators=sorted(operators[profile]),
                               historical_screen="eligible_for_trial" if eligible else "insufficient_or_regression",
                               examples=examples[profile])
    # The menu has a fixed priority. Select at most one change per new trial.
    selected = next((p for p in card_policy.POLICIES[1:]
                     if result[p]["historical_screen"] == "eligible_for_trial"), card_policy.ORIGINAL)
    return {"coverage": coverage, "excluded_operator": exclude_operator, "trial_policy": selected, "policies": result}
