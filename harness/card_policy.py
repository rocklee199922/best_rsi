"""Fixed card-delivery policies for CANNBot stages, including one explicit 2-to-4 route."""


ORIGINAL = "original"
PERFORMANCE = "stage6-build-on-demand-v1"
PRECISION = "precision-card-first-v1"
BUILD_BRIDGE = "stage2-build-to-stage4-v1"
POLICIES = (ORIGINAL, PERFORMANCE, PRECISION, BUILD_BRIDGE)


def check(policy):
    if policy not in POLICIES:
        raise ValueError(f"Unknown card policy: {policy}")
    return policy


def needs_build_card(request, stages, cards, limit):
    return (set(stages) == {"4"} and request.get("action") in {"implement", "repair"}
            and (request.get("feedback") or {}).get("outcome") == "compile_failed"
            and bool(request.get("first_compiler_error")) and len(cards) < limit)


def build_bridge(root, state, config, request, stages, cards, store):
    """One spare slot, one evidenced stage-2 card from a previous review of this run."""
    from pathlib import Path
    from harness import experience
    from harness.experience_search import Query
    from harness.runtime import read_json

    if not needs_build_card(request, stages, cards, config["knowledge_top_k"]):
        return cards
    before = request["round"]
    query = Query(request["first_compiler_error"])
    seen = {(c.get("observation"), c.get("action"), c.get("limit")) for c in cards}
    visible_ids = {c["id"] for c in cards}
    eligible = set()
    for entry in state.get("experience_batches", []):
        path = Path(entry)
        if not path.parent.name.isdecimal() or int(path.parent.name) >= before:
            continue
        for c in read_json(experience.evidence_file(root, entry))["cards"]:
            origin = c["origin"]
            if (origin["run_id"] != state["run_id"] or origin["available_after_round"] >= before
                    or c.get("source") != "review" or c["kind"] != "build" or c["id"] in visible_ids
                    or "2" not in c["stages"] or "4" in c["stages"]
                    or (c["observation"], c["action"], c["limit"]) in seen):
                continue
            if query.specific(query.match(c)[0]):
                eligible.add(c["id"])
    if not eligible:
        return cards
    # Use normal retrieval to recheck current retirement, curation, scope and evidence.
    extra = experience.select(store, config, ["2"], request["first_compiler_error"], 1,
                              state["run_id"], before, review_build_ids=eligible)
    return cards + [dict(c, routed_to_stage="4") for c in extra]


def apply(policy, request, stages, cards, *, bridge=None):
    """Use only evidence available before the role answers."""
    check(policy)
    if policy == BUILD_BRIDGE:
        if bridge is None:
            raise ValueError("The build bridge requires the run's committed review archive")
        return bridge()
    if policy == ORIGINAL or not cards:
        return cards
    measurement = request.get("measurement") or {}
    if measurement.get("evidence_kind") != "device" or measurement.get("compile", {}).get("passed") is not True:
        return cards
    if policy == PERFORMANCE:
        precision = measurement.get("precision") or {}
        if (request.get("action") != "assess" or set(stages) != {"6"}
                or measurement.get("outcome") not in {"baseline_ready", "improved", "no_gain", "regressed"}
                or not measurement.get("performance") or not precision
                or set(precision) != set(request.get("cases", []))
                or not all(row.get("passed") is True for row in precision.values())):
            return cards
        # Keep the local observation and the manual lookup route. Older archives
        # do not always label cross-operator references explicitly.
        def other_operator_build(card):
            origin_op = card.get("scope", {}).get("operator")
            operator = request.get("operator")
            return (card.get("kind") == "build" and origin_op and operator
                    and origin_op.casefold() != operator.casefold())

        return [card for card in cards if not other_operator_build(card)]
    if request.get("action") not in {"test", "assess"} or measurement.get("outcome") != "precision_failed":
        return cards
    cases = (measurement.get("cannbench") or {}).get("results", {}).get("candidate", {}).get("cases", {})
    if not cases or set(cases) != set(request.get("cases", [])):
        return cards
    failed = {row.get("status") for row in cases.values() if row.get("passed") is not True}
    if not failed or not failed <= {"precision_mismatch", "precision_unstable"}:
        return cards
    return sorted(cards, key=lambda c: c.get("kind") != "correctness")
