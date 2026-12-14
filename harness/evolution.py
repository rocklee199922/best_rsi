"""Materialize a run-local lineage index from committed phases and their artifacts."""

from collections import Counter
from pathlib import Path
import re

from harness.runtime import file_digest, read_json, write_json
from harness.experience import evidence_file


OWNERS = {"specify": "implementer", "design": "implementer", "review": "implementer",
          "reference": "acceptor", "test": "acceptor", "supplement": "acceptor", "assess": "acceptor",
          "build": "implementer", "implement": "implementer"}


def trace_at(tree, before_round, candidate=None):
    events = [e for e in tree["events"] if e.get("available_after_round", e["round"]) < before_round]
    visible_ids = {e["id"] for e in events}
    nodes = [dict(n, events=[i for i in n["events"] if i in visible_ids])
             for n in tree["nodes"] if n["round"] < before_round]
    if candidate:
        nodes = [n for n in nodes if n["id"] == candidate]
        if not nodes:
            raise ValueError("Candidate unavailable at this round")
        events = [e for e in events if e["candidate"] == candidate]
    return {"run_id": tree["run_id"], "before_round": before_round, "nodes": nodes, "events": events}


def write_tree_markdown(root, tree):
    children = {}
    for node in tree["nodes"]:
        children.setdefault(node["parent"], []).append(node)
    events = {e["id"]: e for e in tree["events"]}
    outcomes = {"compile_failed": "构建失败", "precision_failed": "精度未通过", "timing_failed": "候选计时违规",
                "baseline_ready": "首代基线", "duplicate_source": "源码重复，已退回实现者",
                "improved": "性能提升", "regressed": "性能退化", "no_gain": "未达到提升门槛", "submitted": "已提交"}
    lines = [f"# {tree['operator']} 候选进化树", "", f"当前基线：{tree['best'] or '尚未选定'}。",
             "缩进表示实际使用的父版本。每个版本都可打开源码及该次构建或测试的证据。", "",
             "[完整事件索引](evolution.json)", ""]
    node_ids = {n["id"] for n in tree["nodes"]}
    stack = [(n, 0) for n in reversed(tree["nodes"]) if n["parent"] not in node_ids]
    while stack:
        node, depth = stack.pop()
        notes = [outcomes.get(node["outcome"], node["outcome"])]
        if node.get("promoted"):
            notes.append("晋级")
        if node.get("same_binary_as"):
            notes.append("同一二进制 " + node["same_binary_as"])
        links = [f"[设计](<{node['design']}>)"]
        for event_id in node["events"]:
            event = events[event_id]
            if log := event.get("build_log"):
                links.append(f"[构建日志](<{log}>)")
            if report := event.get("report"):
                links.append(f"[测试报告](<{report}>)")
            if event.get("status") == "returned" and event.get("duplicate_check"):
                links.append(f"[历史版本比对](<{event['duplicate_check']}>)")
            if event["action"] == "supplement":
                for rel in event.get("evidence", []):
                    links.append(f"[补测 {Path(rel).name}](<{rel}>)")
        lines.append("    " * depth + f"- [{node['id']}](<{node['source']}>)（{'，'.join(notes)}） " + " · ".join(links))
        stack.extend((child, depth + 1) for child in reversed(children.get(node["id"], [])))
    path = root / "evolution.md"
    temp = path.with_suffix(".md.tmp")
    temp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temp.replace(path)


def index_run(root, state, config, store):
    path = root / "evolution.json"
    previous = read_json(path) if path.is_file() else {}
    # A build directory is unique to an invocation. Its delivered binary is immutable.
    digest_cache = previous.get("build_digests", {})
    nodes, events, artifacts, by_source = {}, [], {}, {}
    versions = Counter()
    baseline = "initial-baseline" if "source" in config else None
    current = None
    committed = set()
    for event in state["events"]:
        stage = root / event["work"]
        committed.add(stage)
        action = event["action"]
        round_no = int(stage.parent.name)
        ok = event["status"] != "blocked"
        candidate = current
        if action in ("design", "specify", "reference", "implement"):
            candidate = None
        if action == "implement" and event["status"] == "active":
            versions[round_no] += 1
            operator = re.sub(r"[^\w-]", "_", config["operator"])
            candidate = f"{operator}_round{round_no}_v{versions[round_no]}"
            request_file = stage / "role/request.json"
            req = read_json(request_file) if request_file.exists() else {}
            # Older runs recorded the role action, but did not explicitly declare
            # an alternative parent. This describes the harness's starting copy.
            parent = req.get("parent_version", current if req.get("action") == "repair" or not baseline else baseline)
            if not req:
                parent = None
            if parent == "初始基线":
                parent = "initial-baseline"
            source = event.get("source", event["work"] + "/candidate")
            nodes[candidate] = {"id":candidate, "round":round_no, "parent":parent,
                                "parent_source":("declared" if "parent_version" in req else
                                                 "harness_starting_copy" if req else "unknown"),
                                "compared_against":baseline, "source":source,
                                "design":stage.parent.relative_to(root).as_posix()+"/design.json",
                                "events":[], "outcome":"submitted"}
            if parent is None and req and config.get("bootstrap"):
                nodes[candidate]["specification"] = state.get("specification")
            if origin := event.get("history_parent"):
                nodes[candidate].update(parent=origin["run_id"] + "/" + origin["version"],
                                        parent_source="historical_replay", history_parent=origin)
            if event.get("source_digest"):
                nodes[candidate]["source_digest"] = event["source_digest"]
            by_source[source] = current = candidate
        entry = {**event, "id": event["work"], "round": round_no, "candidate": candidate,
                 "role": OWNERS[action]}
        for key, rel in (("request","role/request.json"),("response","role/stdout"),
                         ("commands","role/stderr"),("measurement","measure/stdout"),
                         ("report","report.json"),("build_log","candidate-build.log"),
                         ("build_request","build/request.json"),("build_result","build/stdout"),
                         ("measurement_request","measure/request.json"),("experience","role/experience.json"),
                         ("timing_observation","timing-observation.json"),("timing_diagnosis","timing-diagnosis.json"),
                         ("skill_references","role/skill-references.json"), ("duplicate_check","duplicate-check.json")):
            if (stage / rel).is_file():
                entry[key] = event["work"] + "/" + rel
        if event.get("variant") and action=="implement" and candidate in nodes:
            design=stage.parent/f"design-{event['variant']}.json"
            if design.is_file():
                nodes[candidate]["design"]=design.relative_to(root).as_posix()
            nodes[candidate]["variant"]=event["variant"]
        if action == "implement" and "request" in entry:
            # repair uses the same state-machine phase as a fresh implementation
            entry["role_action"] = read_json(root / entry["request"]).get("action")
        if candidate in nodes:
            node = nodes[candidate]
            node["events"].append(entry["id"])
            if action == "supplement" and ok and entry.get("measurement"):
                result = read_json(root / entry["measurement"])
                entry["evidence"] = [(stage / rel).relative_to(root).as_posix() for rel in result.get("evidence", [])]
            if action == "build" and (stage / "build/stdout").is_file():
                try:
                    verdict = read_json(stage / "build/stdout")
                except ValueError:
                    verdict = {}
                if verdict.get("passed") is False:
                    node["outcome"] = "compile_failed"
                if verdict.get("passed") is True:
                    build_req = read_json(stage / "build/request.json")
                    binary = stage / Path(build_req["artifact"]).name
                    if binary.is_file():
                        rel = binary.relative_to(root).as_posix()
                        if rel not in digest_cache:
                            digest_cache[rel] = file_digest(binary)
                        digest = digest_cache[rel]
                        if digest in artifacts and artifacts[digest] != candidate:
                            node["same_binary_as"] = artifacts[digest]
                        artifacts.setdefault(digest,candidate)
                        node["executable"] = rel
            if action == "test" and entry["status"] == "returned" and entry.get("duplicate_check"):
                receipt = read_json(root / entry["duplicate_check"])
                if receipt.get("kind") == "source" and receipt.get("matches"):
                    node["outcome"] = "duplicate_source"
                    node["duplicate_of"] = receipt["matches"]
            if action == "test" and "report" in entry:
                report = read_json(root / entry["report"])
                node["outcome"] = report["outcome"]
                if report.get("candidate_sha256"):
                    node.setdefault("source_digest", report["candidate_sha256"])
                node["report"] = entry["report"]
            if action == "review" and ok and (stage.parent / "report.json").exists():
                round_report=read_json(stage.parent/"report.json")
                if selection:=round_report.get("selection"):
                    baseline=selection["after"][0]["version"] if selection["after"] else None
                    for variant in round_report["attempts"]:
                        if item:=nodes.get(variant["version"]):
                            item.update(outcome=variant["outcome"],promoted=variant["version"] in selection["admitted"])
                            if measured:=variant.get("speedup_result"):
                                item["speedup"]=measured["speedup"]
                            if measured := variant.get("potential_result"):
                                item["subset_speedup"] = measured["subset_speedup"]
                                item["passed_cases"] = measured["passed_cases"]
                    for parent in selection.get("parent_pool", []):
                        if parent.get("slot_kind") == "potential" and parent["version"] in nodes:
                            nodes[parent["version"]].setdefault("potential_selected_in", []).append(round_no)
                    final={}
                else:
                    final = round_report["attempts"][-1]
                ranking = final.get("weighted_rank")
                if ranking:
                    baseline = ranking["pool"][0]["version"]
                    node["promoted"] = ranking["admitted"]
                    node["score"] = ranking["candidate"]["score"]
        events.append(entry)
    manifest = root / "external-events.json"
    if manifest.is_file():
        for event in read_json(manifest):
            candidate = event["candidate"]
            if (candidate is not None and candidate not in nodes) or type(event["available_after_round"]) is not int:
                raise ValueError("External evidence requires a known candidate and availability round")
            number = nodes[candidate]["round"] if candidate is not None else event["round"]
            if event["available_after_round"] < number:
                raise ValueError("External evidence predates its candidate")
            for rel in event["evidence"]:
                evidence_file(root, rel)
            if not event["evidence"] or any(e["id"] == event["id"] for e in events):
                raise ValueError("Expected unique external event with evidence")
            entry = {**event, "round": number, "status": "archived"}
            events.append(entry)
            if candidate:
                nodes[candidate]["events"].append(entry["id"])
            committed.add(root / event["work"])
        events.sort(key=lambda e: (e.get("available_after_round", e["round"]), "available_after_round" in e))
    extra = []
    for directory in sorted((root/"rounds").glob("*/*")):
        if directory.is_dir() and directory not in committed:
            extra.append(directory.relative_to(root).as_posix())
    usage = {}
    for event in events:
        if "experience" not in event:
            continue
        audit = read_json(root / event["experience"])
        for card_id in {c["id"] for c in audit["injected"]} | set(audit["adopted"]):
            record = usage.setdefault(card_id, {"injected": [], "adopted": [], "candidate_outcomes": {}})
            if any(c["id"] == card_id for c in audit["injected"]):
                record["injected"].append(event["id"])
            if card_id in audit["adopted"]:
                record["adopted"].append(event["id"])
                for node in nodes.values():
                    if ((event["action"] == "design" and event["round"] == node["round"] and (not event.get("variant") or event["variant"]==node.get("variant")))
                            or (event["action"] == "implement" and node["id"] == event["candidate"])):
                        record["candidate_outcomes"][node["id"]] = node["outcome"]
    tree = {"schema":"operator-evolution/v1", "run_id":state["run_id"], "operator":config["operator"],
            "specification":state.get("specification"), "reference":state.get("reference"),
            "selection_policy":state.get("selection_policy","weighted-legacy"),
            "best":by_source.get(state.get("baseline"),baseline), "nodes":list(nodes.values()),
            "events":events, "other_stage_directories":extra, "build_digests":digest_cache,
            "experience_use": usage, "top3": state.get("top3", []),
            "parent_pool": state.get("parent_pool", state.get("top3", [])),
            "trace_lanes":state.get("trace_lanes", {}), "score_reference":state.get("score_reference")}
    if store == root / "knowledge":
        tree["knowledge_relative"] = "knowledge"
    elif store == root.parent / "knowledge":
        tree["knowledge_relative"] = "../knowledge"
    write_json(path,tree)
    write_tree_markdown(root, tree)
    return tree
