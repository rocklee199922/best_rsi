"""Publish evidence-backed RSI observations and select them for CANNBot phases."""

import json
import os
from pathlib import Path
import sys

from harness.experience_search import GENERAL_CONCEPTS, Query
from harness.runtime import nonempty_text, read_json, staging_directory, write_json


STAGES = ("0.0", "0.1", "1", "2", "3", "4", "5", "6")
FIELDS = ("observation", "action", "limit")
RSI_ROOT = Path(__file__).resolve().parents[1]


def shared_store():
    """All experiments using this RSI installation share its top-level library."""
    return RSI_ROOT / "knowledge"


def store_for_run(root):
    # Held-out arms must not learn from their twin or publish into production.
    if root.resolve().is_relative_to(RSI_ROOT / ".rsi/harness-evolution/validations"):
        return root / "private-experience"
    for name in ("config.json", "setup.json"):
        config = root / name
        if config.is_file():
            namespace = read_json(config).get("experience_namespace")
            if namespace:
                return shared_store() / "campaigns" / namespace
            break
    return shared_store()


def archive_for(root, config):
    if config.get("round_archive_relative"):
        return (root / config["round_archive_relative"]).resolve()
    if config.get("knowledge_relative"):
        return (root / config["knowledge_relative"]).resolve()
    tree = root / "evolution.json"
    if tree.exists():
        relative = read_json(tree).get("knowledge_relative")
        if relative and (root / relative).is_dir():
            return (root / relative).resolve()
    return Path(config["knowledge_dir"])


def scope_for(config):
    env = config["environment"]
    return {"soc": env["soc"], "cann": env["cann"], "os": env["os"], "backend": "ascendc",
            "evidence_kind": config["evidence_kind"], "operator": config["operator"],
            "cases": sorted(config["cases"]), "protocol": config.get("measurement_protocol")}


def register_run(store, root, run_id):
    registry = store / "runs"
    registry.mkdir(parents=True, exist_ok=True)
    try:
        location = os.path.relpath(root, store)
    except ValueError:  # Archives on different Windows drives
        location = str(root)
    entry = registry / (run_id + ".json")
    if not entry.exists() or read_json(entry)["root"] != location:
        write_json(entry, {"root": location})


def evidence_file(root, relative):
    if not isinstance(relative, str) or Path(relative).is_absolute() or ".." in Path(relative).parts:
        raise ValueError(f"Invalid evidence path: {relative}")
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file() or not path.stat().st_size:
        raise ValueError(f"Unavailable evidence: {relative}")
    return path


def measured_files(root, event):
    files = set(event.get("evidence", []))
    files.update(event[k] for k in ("build_log", "report", "measurement") if event.get(k))
    if report := event.get("report"):
        for rel in read_json(root / report).get("evidence", []):
            files.add((Path(event["work"]) / rel).as_posix())
    return files


def evidence_files(root, tree, round_no):
    """Allow actual build, measurement, submitted source and round reports."""
    files = set()
    for event in tree["events"]:
        if event["round"] == round_no:
            files.update(measured_files(root, event))
    for node in tree["nodes"]:
        if node["round"] == round_no:
            files.update(p.relative_to(root).as_posix() for p in (root / node["source"]).rglob("*")
                         if p.is_file() and p.suffix.lower() in {".asc", ".cpp", ".h", ".hpp", ".cmake", ".txt", ".py"})
    report = f"rounds/{round_no:03d}/report.json"
    if (root / report).is_file():
        files.add(report)
    return sorted(files)


def strings(value, field):
    if not isinstance(value, list) or not value or not all(nonempty_text(i) for i in value):
        raise ValueError(f"Expected nonempty string list: {field}")
    return list(dict.fromkeys(item.strip() for item in value))


def prepare(root, tree, config, round_no, proposals, *, available_after=None, source="review"):
    if not isinstance(proposals, list):
        raise ValueError("experiences must be a list")
    allowed = set(evidence_files(root, tree, round_no))
    candidates = {n["id"] for n in tree["nodes"] if n["round"] == round_no}
    cards, rejected = [], []
    for i, item in enumerate(proposals, 1):
        try:
            if not isinstance(item, dict) or not all(nonempty_text(item.get(k)) for k in FIELDS):
                raise ValueError("Missing observation, action or limit")
            stages = strings(item.get("stages"), "stages")
            signals = strings(item.get("signals"), "signals")
            if any(s not in STAGES for s in stages):
                raise ValueError("Unknown CANNBot stage")
            if item.get("candidate") not in candidates:
                raise ValueError("Unknown candidate in this round")
            kind = item.get("kind")
            if kind not in ("build", "correctness", "performance"):
                raise ValueError("Unknown experience kind")
            evidence = strings(item.get("evidence"), "evidence")
            if not set(evidence) <= allowed:
                raise ValueError("Evidence must reference indexed files from this round")
            for rel in evidence:
                evidence_file(root, rel)
            actions = {"test", "supplement", "rescore"}
            if kind == "build":
                actions.add("build")
            if not any(event["candidate"] == item["candidate"] and event["action"] in actions
                       and measured_files(root, event).intersection(evidence) for event in tree["events"]):
                raise ValueError("A card requires a build or measurement record of the named candidate")
            cutoff = round_no if available_after is None else available_after
            for event in tree["events"]:
                if set(event.get("evidence", [])).intersection(evidence):
                    cutoff = max(cutoff, event.get("available_after_round", round_no))
            card_id = f"{tree['run_id']}-r{round_no:03d}-{source}-k{i:02d}"
            origin = {"run_id": tree["run_id"], "round": round_no, "candidate": item["candidate"],
                      "tree": "evolution.json", "evidence": evidence, "available_after_round": cutoff}
            card = {"id": card_id, "stages": stages, "signals": signals, "kind": kind,
                    "scope": scope_for(config), **{k: item[k] for k in FIELDS},
                    "evidence_status": "observed", "origin": origin, "source": source}
            if item.get("conflicts_with"):
                peers = strings(item["conflicts_with"], "conflicts_with")
                for peer in peers:
                    visible = select(store_for_run(root), config, stages, peer, 1,
                                     tree["run_id"], cutoff + 1, replay=source == "archive")
                    if not visible or visible[0]["id"] != peer or visible[0]["evidence_status"] == "transfer_reference":
                        raise ValueError(f"Unavailable conflicting card: {peer}")
                card["conflicts_with"] = peers
            cards.append(card)
        except (ValueError, OSError) as error:
            rejected.append({"proposal": i, "reason": str(error)})
    return cards, rejected


def publish(store, batch, cards):
    retired = store / "retired-cards.json"
    if retired.is_file():
        removed = read_json(retired)
        cards = [card for card in cards if card["id"] not in removed]
    # Only complete groups are visible. A retried committed review reuses its group.
    folder = store / "cards"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / batch
    def verify_existing():
        saved = [read_json(p) for p in sorted(target.glob("*.json"))
                 if not (store / "retired" / p.stem).exists()]
        for card in [*saved, *cards]:
            card["scope"].setdefault("protocol", None)
        active = [c for c in cards if not (store / "retired" / c["id"]).exists()]
        if saved != sorted(active, key=lambda c: c["id"]):
            raise ValueError(f"Existing experience batch differs: {batch}")
    if target.is_dir():
        verify_existing()
        return
    with staging_directory(store, ".batch-") as temp:
        staging = Path(temp) / batch
        staging.mkdir()
        for card in cards:
            write_json(staging / (card["id"] + ".json"), card)
        try:
            staging.rename(target)
        except OSError:
            if not target.is_dir():
                raise
            verify_existing()


def sync_run(root, config, state):
    """Index published archive batches and reconcile committed reviews after interruption."""
    store = store_for_run(root)
    archive = archive_for(root, config)
    rid = state["run_id"]
    register_run(store, root, rid)
    retired_file = archive / "retired-cards.json"
    retired = set(read_json(retired_file)) if retired_file.is_file() else set()
    for key in retired:
        if key.startswith(rid + "-") and Path(key).name == key:
            markers = store / "retired"
            markers.mkdir(exist_ok=True)
            (markers / key).touch(exist_ok=True)
    # Historical archive imports may not appear in state.experience_batches.
    sources = {p.name: p for p in (archive / "cards").glob(rid + "-*") if p.is_dir()}
    for entry in state.get("experience_batches", []):
        sources.setdefault(Path(entry).stem, root / entry)
    for batch, source in sources.items():
        if source.is_dir():
            cards = [read_json(p) for p in sorted(source.glob("*.json"))]
        else:
            cards = read_json(source)["cards"]
        if any(c["origin"]["run_id"] != rid for c in cards):
            raise ValueError(f"Card origin differs from source run: {batch}")
        publish(store, batch, [c for c in cards if c["id"] not in retired])
    return store


def query_text(request, root):
    feedback = request.get("feedback") or {}
    if feedback.get("outcome") == "compile_failed":
        path = (Path(feedback["artifact_dir"]) / "candidate-build.log").resolve()
        if path.is_relative_to(root) and path.is_file():
            with path.open(encoding="utf-8", errors="replace") as stream:
                errors = [line.strip() for line in stream if "error" in line.lower() or "undefined reference" in line.lower()]
            if errors:
                return "\n".join(errors[:40])
    keys = ("design", "question", "feedback", "measurement", "implementation", "report", "test_name")
    values = [request[k] for k in keys if request.get(k)]
    if not values:
        values = [request.get(k) for k in ("goal", "tags", "previous_report")]
    return json.dumps(values, ensure_ascii=False)


def select(store, config, stages, query, limit, run_id, before_round, *, replay=False, review_build_ids=None):
    if not limit:
        return []
    scope = scope_for(config)
    ranked = []
    roots = {}
    limit = min(3, limit)
    search = None
    annotations = store / "curation.json"
    curated = read_json(annotations) if annotations.is_file() else {}
    for path in sorted((store / "cards").glob("*/*.json")):
        if review_build_ids is not None and path.stem not in review_build_ids:
            continue
        if (store / "retired" / path.stem).exists():
            continue
        card = read_json(path)
        if not scope.get("soc") or str(scope["soc"]).lower() in {"unknown","未知"}:
            continue
        if str(card["scope"].get("soc", "")).casefold() != str(scope["soc"]).casefold():
            continue
        phases = sorted(set(stages).intersection(card["stages"]))
        if not phases:
            continue
        if annotation := curated.get(card["id"]):
            card = dict(card, kind=annotation["kind"], curation_note=annotation["note"])
        origin = card["origin"]
        local = origin["run_id"] == run_id
        if review_build_ids is not None and (not local or card["kind"] != "build" or card.get("source") != "review"):
            continue
        if (local and origin["available_after_round"] >= before_round) or (not local and replay):
            continue
        required = ["backend", "evidence_kind", "cann", "os"]
        source_operator = card["scope"].get("operator")
        transfer = bool(source_operator and source_operator != scope["operator"])
        if card["kind"] != "build":
            if not transfer:
                required += ["operator", "cases", "protocol"]
        if not phases or any(scope[k] != card["scope"].get(k) for k in required):
            continue
        if search is None:
            search = Query(query)
        exact = query.strip() == card["id"]
        matched, shared = search.match(card)
        specific = search.specific(matched)
        transferable = specific or (set(shared) - GENERAL_CONCEPTS) or len(shared) >= 2
        if not (exact or transferable or (not transfer and (matched or shared))):
            continue
        try:
            rid = origin["run_id"]
            if rid not in roots:
                registry = read_json(store / "runs" / (rid + ".json"))
                root = (store / registry["root"]).resolve()
                roots[rid] = root if read_json(root / "evolution.json")["run_id"] == rid else None
            root = roots[rid]
            if root is None:
                continue
            for rel in origin["evidence"]:
                evidence_file(root, rel)
        except (OSError, ValueError, KeyError):
            continue
        summary = {**card, "heading": f"这是第 {origin['round']} 轮的 RSI 经验",
                   "matched_stages": phases, "matched_signals": matched, "matched_concepts": shared, "entry": str(path),
                   "trace": str(root / origin["tree"]), "source_root": str(root)}
        if transfer:
            summary.update(evidence_status="transfer_reference", source_evidence_status=card["evidence_status"],
                           heading=f"跨算子参考：{source_operator} 第 {origin['round']} 轮的观察，仅供提出假设，须在当前算子复验")
        elif not local and card["kind"] == "performance" and not scope["protocol"]:
            summary["heading"] += "（历史观察，测量协议未标注；耗时与收益须在本次实验复验）"
        if replay:
            summary.pop("trace")
            summary["trace_command"] = [sys.executable, str(Path(__file__).resolve().parents[1] / "rsi.py"),
                                        "trace", str(root), "--before-round", str(before_round),
                                        "--candidate", origin["candidate"]]
        build_error = card["kind"] == "build" and any(s in search.text for s in ("error:", "undefined reference"))
        rank = (exact, build_error, bool(transferable), not transfer, len(specific),
                len(shared), len(matched), max(map(len, matched), default=0), local, origin["round"])
        ranked.append((rank, summary))
    # Only mark conflicting observations that are visible at this stage and cutoff.
    visible = {card["id"]: card for _, card in ranked}
    for _, card in ranked:
        for peer in card.get("conflicts_with", []):
            if peer in visible:
                visible[peer].setdefault("conflicting_entries", []).append(card["entry"])
                card.setdefault("conflicting_entries", []).append(visible[peer]["entry"])
    selected = []
    seen = {}
    transfer_selected = False
    for _, card in sorted(ranked, key=lambda pair: pair[0], reverse=True):
        is_transfer = card["evidence_status"] == "transfer_reference"
        key = (card["scope"].get("operator"), card["observation"].strip(), card["action"].strip(), card["limit"].strip())
        if key in seen:
            seen[key].setdefault("corroborating_entries", []).append(card["entry"])
        elif len(selected) < limit and not (is_transfer and transfer_selected):
            selected.append(card)
            seen[key] = card
            transfer_selected |= is_transfer
    return selected
