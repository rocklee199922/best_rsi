"""Resumable design, implementation, measurement and reflection for native operators."""

from datetime import datetime, timezone
from itertools import islice
import json
from pathlib import Path
import re
import shutil
import sys
import time
from uuid import uuid4

from domains.ascendc import advisor, skills
from cannbench import diagnostics
from harness import batch_selection as batch
from harness import dual_role, meta_agent
from harness import evolution, experience, knowledge, operator_history, outer, performance_review
from harness.evaluation import compare, number, required_invariants, summarize, write_round_markdown
from harness.runtime import (Blocked, execute, file_digest, nonempty_text, positive_int,
                             read_json, snapshot, staging_directory, tree_digest, write_json)

CANNBENCH_PROMOTION = dual_role.PROMOTION


def config_from(data, path):
    def resolve(value):
        return str((path.parent / value.replace("{project}", str(skills.ROOT))).resolve())

    def command(argv):
        if not isinstance(argv, list) or not argv or not all(map(nonempty_text, argv)):
            raise ValueError("Expected a nonempty command array")
        return [v.replace("{python}", sys.executable).replace("{config}", str(path.parent))
                .replace("{project}", str(skills.ROOT)) for v in argv]

    namespace = data.get("experience_namespace")
    if "experience_namespace" in data and (not isinstance(namespace, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", namespace)):
        raise ValueError("Invalid experiment knowledge namespace")
    bootstrap = data.get("bootstrap", False)
    if type(bootstrap) is not bool or (bootstrap and "source" in data):
        raise ValueError("Set bootstrap to true for a new operator, or supply an existing source directory")
    for field in (("goal", "operator") if bootstrap else ("goal", "operator", "source")):
        if not nonempty_text(data.get(field)):
            raise ValueError(f"Missing {field}")
    for field in ("tags", "cases"):
        items = data.get(field)
        if not isinstance(items, list) or not items or not all(map(nonempty_text, items)) or len(items) != len(set(items)):
            raise ValueError(f"Expected distinct {field}")
    if data.get("evidence_kind") not in ("fixture", "device"):
        raise ValueError("Specify evidence_kind fixture or device")
    if not isinstance(data.get("roles"), dict) or set(data["roles"]) != {"implementer", "acceptor"}:
        raise ValueError("Configure implementer and acceptor commands")
    data["roles"] = {k: command(v) for k, v in data["roles"].items()}
    width=data.setdefault("variants_per_round",batch.WIDTH)
    if type(width) is not int or not 1 <= width <= batch.WIDTH:
        raise ValueError("variants_per_round must be 1, 2 or 3")
    if "meta_command" in data:
        data["meta_command"] = command(data["meta_command"])
    data["measure"] = command(data.get("measure"))
    adapter = Path(data["measure"][1]) if len(data["measure"]) > 1 else None
    listed = ("cannbench" in {t.lower() for t in data["tags"]} or
              adapter == skills.ROOT / "cannbench/adapter.py")
    if type(data.setdefault("cannbench_listed", listed)) is not bool or listed and not data["cannbench_listed"]:
        raise ValueError("CANNBench enrollment conflicts with task metadata")
    if "performance_review" in data and type(data["performance_review"]) is not bool:
        raise ValueError("performance_review must be a boolean")
    if "supplemental_tests" in data:
        tests=data["supplemental_tests"]
        if not isinstance(tests,dict) or any(not nonempty_text(k) or k in ("accept","repair") for k in tests):
            raise ValueError("Expected named supplemental test commands; accept and repair are reserved")
        data["supplemental_tests"] = {name:command(argv) for name,argv in data["supplemental_tests"].items()}
    if data["evidence_kind"] == "device" and "build" not in data:
        raise ValueError("Device workflows require a target build command for the implementer")
    if "build" in data:
        data["build"] = command(data["build"])
        for key, default in (("build_window_seconds", 1200), ("max_build_attempts", 4)):
            if not positive_int(data.setdefault(key, default)):
                raise ValueError(f"{key} must be a positive integer")
    if "environment_command" in data:
        data["environment_command"] = command(data["environment_command"])
    elif not isinstance(data.get("environment"), dict):
        raise ValueError("Supply an environment or an environment_command")
    if "source" in data:
        data["source"] = resolve(data["source"])
    if "knowledge_dir" in data:
        data["knowledge_dir"] = resolve(data["knowledge_dir"])
    for key, default in {"max_rounds": 3, "max_invalid_attempts": 2, "min_samples": 3,
                         "timeout_seconds": 900}.items():
        if not positive_int(data.setdefault(key, default)):
            raise ValueError(f"{key} must be a positive integer")
    if type(data.setdefault("knowledge_top_k", 3)) is not int or data["knowledge_top_k"] < 0:
        raise ValueError("knowledge_top_k must be nonnegative")
    if not number(data.setdefault("min_gain_pct", 0)) or not 0 <= data["min_gain_pct"] < 100:
        raise ValueError("min_gain_pct must be in [0, 100)")
    return data


def ask(argv, work, logs, timeout, req):
    if execute(argv, work, logs, timeout, req):
        raise Blocked(f"Command failed. See {logs / 'stderr'}")
    response = read_json(logs / "stdout")
    if not isinstance(response, dict):
        raise Blocked(f"Expected one JSON object in {logs / 'stdout'}")
    return response


def review_text_fields(answer):
    """Keep the model's content when it returns structured review fields."""
    normalized = dict(answer)
    for field in ("applicability", "next_experiment"):
        value = answer.get(field)
        if isinstance(value, (dict, list)) and value:
            normalized[field] = json.dumps(value, ensure_ascii=False)
    return normalized


def used_experience_sources(request, answer):
    ids = answer.get("used_experience_ids", [])
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        raise Blocked("Expected a list of used experience ids")
    lesson = request.get("previous_lesson") or {}
    lesson_id = lesson.get("id")
    return [item for item in ids if item != lesson_id], lesson_id if lesson_id in ids else None


def initialize(config, root):
    if "outer_policy" not in config and outer.location(root):
        # A pre-policy setup may belong to a batch that was already in flight.
        config["outer_policy"] = outer.CONTROL if (root / "setup.json").exists() else outer.pin(root)
    store = Path(config.get("knowledge_dir", root / "knowledge"))
    if (store.is_relative_to(root) and store != root / "knowledge") or root.is_relative_to(store):
        raise ValueError("Use separate run and knowledge directories")
    if "environment_command" in config:
        config["environment"] = ask(config["environment_command"], root, root / ("probe-" + uuid4().hex[:8]),
                                    config["timeout_seconds"], {})
    env = config["environment"]
    if not all(nonempty_text(env.get(k)) for k in ("soc", "cann", "os")):
        raise ValueError("Environment requires soc, cann, os")
    catalog, mapping = skills.bundled()
    bootstrap = config.get("bootstrap", False)
    stages = ["design", "implement", "repair", "test", "review"]
    if bootstrap:
        stages.extend(("specify", "reference"))
    for field in stages:
        skills.context(catalog, mapping, [field])
    write_json(root / "skills.json", {"catalog": catalog, "mapping": mapping})
    if store == root / "knowledge":
        config["round_archive_relative"] = "knowledge"
    baseline = digest = None
    if not bootstrap:
        baseline = "baseline"
        source = Path(config["source"])
        digest = tree_digest(source)
        if not (root / baseline).exists():
            staging = root / ("baseline-" + uuid4().hex[:8])
            snapshot(source, staging, digest)
            staging.rename(root / baseline)
        elif tree_digest(root / baseline) != digest:
            raise Blocked("Baseline changed during initialization")
    write_json(root / "config.json", config)
    measure = config["measure"]
    native_bench = len(measure) == 3 and Path(measure[1]).resolve() == skills.ROOT / "cannbench/adapter.py"
    write_json(root / "state.json", {"workflow": "operator/v1", "run_id": uuid4().hex,
               "selection_policy":batch.CANNBENCH_POLICY if native_bench else batch.POLICY, "variants_per_round":config.get("variants_per_round",batch.WIDTH), "finished_variants":[],
               "status": "active", "phase": "specify" if bootstrap else "design", "round": 1, "attempt": 1,
               "baseline": baseline, "baseline_sha256": digest, "candidate": None,
               "no_gains": 0, "invalid": 0, "history": [], "previous_report": None,
               "cards": [], "events": [], "config_sha256": file_digest(root / "config.json"),
               "skills_sha256": file_digest(root / "skills.json")})


class OperatorLoop:
    def __init__(self, root):
        self.root = root
        self.state = read_json(root / "state.json")
        for file, field in [("config.json", "config_sha256"), ("skills.json", "skills_sha256")]:
            if file_digest(root / file) != self.state[field]:
                raise Blocked(f"Frozen run input changed: {file}")
        self.config = read_json(root / "config.json")
        measure = self.config["measure"]
        self.uses_cannbench = len(measure) == 3 and Path(measure[1]).resolve() == skills.ROOT / "cannbench/adapter.py"
        self.library = read_json(root / "skills.json")
        self.archive = experience.archive_for(root, self.config)
        self.store = experience.sync_run(root, self.config, self.state)
        env = self.config["environment"]
        self.scope = {"soc": env["soc"], "cann": env["cann"], "os": env["os"],
                      "backend": "ascendc", "evidence_kind": self.config["evidence_kind"]}
        if self.uses_cannbench:
            from cannbench.official_only import adopt
            adopt(self)
        self.refresh_archive()
        if self.state.get("candidate") and self.state["events"] and self.state["events"][-1]["action"] == "implement" and self.state["events"][-1]["status"] == "active":
            dual_role.record_trace(self.state, self.tree)
        self.observe_outer()

    def observe_outer(self):
        if self.config.get("experience_namespace"):
            return
        # The inner commit is authoritative. A later resume or batch sync retries
        # an unavailable outer registry without rerunning an accepted candidate.
        try:
            meta_agent.dispatch_pending(self.root, self.state)
            outer.observe(self.root, self.state, self.config)
        except (ValueError, OSError, KeyError) as error:
            print(f"Harness review indexing pending for {self.root}: {error}", file=sys.stderr)

    def refresh_archive(self):
        self.tree = evolution.index_run(self.root, self.state, self.config, self.archive)
        experience.register_run(self.store, self.root, self.state["run_id"])
        # Reconcile from committed review records if interrupted immediately after state.json.
        for record in self.state.get("experience_batches", []):
            path = self.root / record
            if not (self.store / "cards" / path.stem).is_dir():
                cards = read_json(path)["cards"]
                experience.publish(self.store, path.stem, cards)

    def recover_review_reply(self, work, request, required):
        events = self.state["events"]
        if not events:
            return None
        prior = events[-1]
        reason = prior.get("reason") or ""
        archive_publish_blocked = "[WinError 5]" in reason and ".publish-" in reason
        experience_format_blocked = reason == "experiences must be a list"
        if (prior["action"] != "review" or prior["status"] != "blocked"
                or not (reason == f"implementer/review requires {required}"
                        or archive_publish_blocked or experience_format_blocked)):
            return None
        previous = self.root / prior["work"]
        if previous.parent != work.parent:
            return None
        try:
            old = read_json(previous / "role/request.json")
            fields = ("report", "trajectory", "round", "attempt", "role", "action",
                      "selection_policy", "meta_prompt_version")
            if any(old.get(k) != request.get(k) for k in fields):
                return None
            if experience_format_blocked and old.get("experience_sources") != request.get("experience_sources"):
                return None
            source = previous / "role/stdout"
            answer = review_text_fields(read_json(source))
            if not all(nonempty_text(answer.get(k)) for k in required):
                return None
        except (ValueError, TypeError, OSError):
            return None
        logs = work / "role"
        logs.mkdir()
        write_json(logs / "request.json", request)
        write_json(logs / "stdout", answer)
        write_json(logs / "reused-handoff.json",
                   {"source":source.relative_to(self.root).as_posix(),"sha256":file_digest(source)})
        return answer

    def recover_design_reply(self, work, request, required):
        """Reuse a completed design blocked solely by a known round-review reference."""
        events = self.state["events"]
        if not events:
            return None
        prior = events[-1]
        if (prior["action"] != "design" or prior["status"] != "blocked"
                or prior.get("reason") != "A used experience is unavailable for this stage"):
            return None
        previous = self.root / prior["work"]
        if previous.parent != work.parent:
            return None
        source = previous / "role/stdout"
        try:
            old = read_json(previous / "role/request.json")
            fields = ("operator", "cases", "environment", "selection_policy", "round", "attempt",
                      "role", "action", "specification", "previous_report", "previous_lesson",
                      "trace_parent", "candidate_versions", "completed_variants", "parent_measurement",
                      "precision_recovery", "operator_skills", "meta_prompt_version")
            if any(old.get(key) != request.get(key) for key in fields):
                return None
            if old["design_history"]["ids"] != request["design_history"]["ids"]:
                return None
            if tree_digest(Path(old["reference"])) != tree_digest(Path(request["reference"])):
                return None
            if old.get("baseline") and tree_digest(Path(old["baseline"])) != tree_digest(Path(request["baseline"])):
                return None
            answer = read_json(source)
            cards, lesson = used_experience_sources(request, answer)
            if cards or not lesson or not all(nonempty_text(answer.get(key)) for key in required):
                return None
        except (Blocked, KeyError, ValueError, TypeError, OSError):
            return None
        logs = work / "role"
        logs.mkdir()
        write_json(logs / "request.json", request)
        write_json(logs / "stdout", answer)
        write_json(logs / "reused-handoff.json", {"source":source.relative_to(self.root).as_posix(),
                   "sha256":file_digest(source),"previous_lesson_id":lesson})
        if (previous / "role-model.json").is_file():
            shutil.copyfile(previous / "role-model.json", work / "role-model.json")
        return answer

    def role(self, role, action, work, request, required, stages, timeout=None):
        if self.config.get("template_version") == 1:
            request["experiment_directory"] = str(self.root.parent)
        request.update(role=role, action=action, trace_lane=dual_role.lane_number(self.state))
        if self.uses_cannbench:
            request["cannbench_only"] = True
        if role == "implementer":
            request["inherited_trace"] = self.state.get("trace_lanes", {}).get(str(request["trace_lane"]), [])
        if batch.active(self.state):
            request.update(variant=batch.slot(self.state), variants_per_round=self.config.get("variants_per_round",batch.WIDTH),
                           candidate_parents=batch.eligible_parents(self.state), promotion_policy=batch.prompt(self.state))
            if role == "implementer":
                choice = request.get("parent_version") or (request.get("design") or {}).get("base_version")
                parent = next((v for v in batch.parents(self.state) if v["version"]==choice),dual_role.parent_for(self.state))
                request["inherited_trace"] = [parent] if parent else []
        request["operator_skills"] = dual_role.lookup_skill(self.store, self.config["operator"])
        outer.apply_policy(self.config.get("outer_policy", outer.CONTROL), request)
        meta_agent.overlay(self.root, request, self.config)
        if self.config.get("experience_namespace"):
            request["role_instructions"] = request.get("role_instructions", "") + (
                " 本批次从零开发。只使用冻结的官方契约、通用工程骨架、公共技能，"
                "以及本实验的证据和请求提供的本批次经验。不要查阅其他批次的源码、旧候选、旧报告或旧知识卡。")
        if self.uses_cannbench:
            request["precision_repair_protocol"] = 1
        if self.uses_cannbench and (action in {"specify","design","assess","review","reference","repair"}
                                    or (action == "implement" and request.get("feedback"))):
            from cannbench.precision import attach
            attach(request, self.root, Path(self.config["measure"][2]))
        failure = request.get("cannbench_precision", {}).get("last_attempt")
        if action in {"design","review"}:
            report = diagnostics.latest(request)
            if report.get("outcome") in {"compile_failed","precision_failed","runtime_failed","runtime_error","crash","timeout"}:
                stages = ["diagnose"]
            elif self.state.get("baseline") or action == "review":
                stages = ["review"]
            else:
                stages = ["design"]
        if any(stage not in self.library["mapping"]["actors"][role] for stage in stages):
            raise Blocked(f"Stage ownership mismatch: {role}/{stages}")
        request["skill_context"] = skills.context(
            self.library["catalog"], self.library["mapping"], stages,
            [str(t).lower() for t in [*self.config["tags"], self.config["operator"], self.scope["soc"]]],
            cannbench=self.uses_cannbench, precision_diagnosis=bool(failure), request=request)
        advisor.project_context(request)
        if role == "implementer" and action in {"implement","repair","design","review"}:
            required_debug = [n for n in ("ascendc-crash-debug","ascendc-precision-debug")
                              if n in request["skill_context"]["available_skills"]]
            if required_debug:
                request["required_diagnostics"] = required_debug
                request["role_instructions"] = (request.get("role_instructions", "") +
                    " 按 required_diagnostics 读取调试 Skill，逐项在 skill_references 记录 skill、reference 和 effect。"
                    "独立预检仅供定位，不能代替正式全量复验。")
        if request.get("precision_recovery"):
            from cannbench.precision import highlight_repair
            highlight_repair(request)
        phases = [p["node"] for p in request["skill_context"]["phases"]]
        query = experience.query_text(request, self.root)
        if failure:
            query = json.dumps(failure["cases"], ensure_ascii=False) + "\n" + query
        if role == "implementer":
            feedback = request.get("feedback") or {}
            if feedback.get("outcome") == "compile_failed" and feedback.get("artifact_dir"):
                log = (Path(feedback["artifact_dir"]) / "candidate-build.log").resolve()
                if log.is_relative_to(self.root) and log.is_file():
                    request["compiler_log"] = str(log)
                    with log.open(encoding="utf-8", errors="replace") as stream:
                        for line in stream:
                            if re.search(r"\berror\b|undefined reference", line, re.IGNORECASE):
                                request["first_compiler_error"] = (line + "".join(islice(stream, 6)))[:2400]
                                break
        retrieved = experience.select(self.store, self.config, phases, query,
                                      self.config["knowledge_top_k"], self.state["run_id"], self.state["round"])
        # No cross-stage bridge or alternate policy may inject cards after the hard gates.
        profile = "hardware-stage-rag"
        cards = retrieved
        request["experience_context"] = {"stages": phases, "cards": cards,
                                         "run_directory": str(self.root), "tree": str(self.root / "evolution.json"),
                                         "lookup": [sys.executable, str(skills.ROOT / "rsi.py"), "experience",
                                                    str(self.root), *[v for p in phases for v in ("--stage", p)],
                                                    "--query", "<错误词、问题或卡号>"],
                                         "guidance": "跨算子参考只用于提出假设。采用时引用卡号和来源，"
                                                     "在当前算子上验证精度及相关性能，沿用本轮正式验收。"}
        request["role_instructions"] = request.get("role_instructions", "") + (
            " used_experience_ids 仅填写 experience_context.cards 或当前阶段查询返回的共享知识卡 ID。"
            " 未采用共享知识卡时填 []。previous_lesson 是上一轮复盘，可参考并在方案中说明。")
        if action == "design":
            # Older custom designers read the round-card field names.
            request["knowledge"] = [dict(id=c["id"], round=c["origin"].get("round"), scope=c["scope"],
                                         evidence_status=c["evidence_status"], heading=c["heading"],
                                         tags=c["signals"], lesson=c["observation"], applicability=c["limit"],
                                         next_experiment=c["action"], entry=c["entry"], trajectory=c["trace"])
                                    for c in cards]
        pending = self.state.get("pending_repair") if action == "repair" else None
        if pending:
            saved = self.root / pending["work"] / "role-answer.json"
            if file_digest(saved) != pending["answer_digest"]:
                raise Blocked("The completed repair receipt changed")
            answer = read_json(saved)
            logs = work / "role"
            logs.mkdir()
            write_json(logs / "request.json", request)
            write_json(logs / "reused-handoff.json", pending)
            shutil.copyfile(saved, logs / "stdout")
        else:
            answer = None
            if action == "review":
                answer = self.recover_review_reply(work, request, required)
            elif action == "design":
                answer = self.recover_design_reply(work, request, required)
            if answer is None:
                answer = ask(self.config["roles"][role], work, work / "role", timeout or self.config["timeout_seconds"], request)
        if action == "review":
            answer = review_text_fields(answer)
        if self.uses_cannbench and (answer.get("skill_references") or request.get("required_diagnostics")):
            refs = answer.get("skill_references") or []
            cited = {v["skill"] for v in refs if isinstance(v, dict) and nonempty_text(v.get("skill"))
                     and nonempty_text(v.get("reference")) and nonempty_text(v.get("effect"))}
            required_debug = request.get("required_diagnostics", [])
            write_json(work / "role/skill-references.json", {"role_reported": refs,
                       "required_diagnostics": required_debug,
                       "missing_references": [n for n in required_debug if n not in cited]})
        if not all(nonempty_text(answer.get(k)) for k in required):
            raise Blocked(f"{role}/{action} requires {required}")
        injected = {card["id"] for card in cards}
        claimed, previous_lesson_id = used_experience_sources(request, answer)
        looked_up = set()
        rejected_claims = []
        for card_id in sorted(set(claimed) - injected):
            found = experience.select(self.store, self.config, phases, card_id, 1, self.state["run_id"], self.state["round"])
            if not found or found[0]["id"] != card_id:
                rejected_claims.append({"id": card_id, "reason": "Unavailable for the current stage"})
            else:
                looked_up.add(card_id)
        adopted = [card_id for card_id in dict.fromkeys(claimed) if card_id in injected or card_id in looked_up]
        write_json(work / "role/experience.json", {"stages": phases, "card_policy": profile,
            "retrieved": [c["id"] for c in retrieved], "injected": [
            {"id": card["id"], "stages": card["matched_stages"], "signals": card["matched_signals"],
             "concepts": card["matched_concepts"], "evidence_status": card["evidence_status"],
             **({"routed_to_stage": card["routed_to_stage"]} if "routed_to_stage" in card else {})}
            for card in cards], "adopted": adopted, "looked_up_and_used": sorted(looked_up),
            **({"rejected_claims": rejected_claims} if rejected_claims else {}),
            **({"used_previous_lesson_id": previous_lesson_id} if previous_lesson_id else {})})
        result = {k: answer[k] for k in required}
        if action == "design" and request.get("advisor_by_parent"):
            if not nonempty_text(answer.get("advisor_application")):
                raise Blocked("Design must explain how the selected parent's Advisor recommendation informed this variant (advisor_application)")
            result["advisor_application"] = answer["advisor_application"]
        if action == "advisor_tag":
            result["tags"] = answer.get("tags")
        if action == "supplement" and "result" not in request:
            result["evidence"] = answer.get("evidence", [])
            if request.get("advisor_profile_probe") and nonempty_text(answer.get("profile_kernel_name")):
                result["profile_kernel_name"] = answer["profile_kernel_name"]
        if action == "review":
            result["experiences"] = answer.get("experiences", [])
        if action == "design" and answer.get("base_version"):
            result["base_version"] = answer["base_version"]
        if action in ("design", "assess") and "history_check" in answer:
            result["history_check"] = answer["history_check"]
        if action == "assess" and request.get("performance_diagnosis") and "architecture_review" in answer:
            result["architecture_review"] = answer["architecture_review"]
        if request.get("precision_recovery"):
            for field in ("precision_repair", "precision_probe_cases", "precision_probe_plan"):
                if field in answer:
                    result[field] = answer[field]
        return result

    def copy(self, field, dest):
        return snapshot(self.root / self.state[field], dest, self.state[field + "_sha256"])

    def separate_legacy_sources(self):
        """Preserve previous submissions before a persistent session edits another draft."""
        submissions = {n["source"]: n for n in self.tree["nodes"] if n.get("source_digest")}
        moved = {}
        for event in self.state["events"]:
            if event["action"] != "implement" or event["status"] != "active" or "source" in event:
                continue
            old = event["work"] + "/candidate"
            node = submissions.get(old)
            if not node:
                continue
            directory = self.root / event["work"]
            archived = directory / "submitted"
            digest = node["source_digest"]
            if not archived.exists():
                source = self.root / old
                if not source.is_dir() or tree_digest(source) != digest:
                    backups = [self.root / e["work"] / "candidate" for e in self.tree["events"]
                               if e["action"] == "build" and e["candidate"] == node["id"]]
                    source = next((p for p in backups if p.is_dir() and tree_digest(p) == digest), None)
                    if source is None:
                        raise Blocked(f"No verified source copy for {node['id']}")
                with staging_directory(directory, ".legacy-") as tmp:
                    staging = Path(tmp) / "submitted"
                    snapshot(source, staging, digest)
                    staging.rename(archived)
            elif tree_digest(archived) != digest:
                raise Blocked(f"Archived source changed: {archived}")
            moved[old] = archived.relative_to(self.root).as_posix()
        if moved:
            for event in self.state["events"]:
                old = event["work"] + "/candidate"
                if old in moved:
                    event["source"] = moved[old]
            for field in ("candidate", "baseline"):
                if self.state[field] in moved:
                    self.state[field] = moved[self.state[field]]
            write_json(self.root / "state.json", self.state)
            self.refresh_archive()

    def version_of(self, candidate):
        if candidate in (None, "baseline"):
            return "初始基线" if candidate else None
        submission = Path(candidate).parent
        version = 0
        for event in self.state["events"]:
            stage = Path(event["work"])
            if event["action"] == "implement" and event["status"] == "active" and stage.parent == submission.parent:
                version += 1
                if stage == submission:
                    operator = re.sub(r"[^\w-]", "_", self.config["operator"])
                    return f"{operator}_round{int(stage.parent.name)}_v{version}"
        raise Blocked(f"Cannot identify implementation submission: {candidate}")

    def next_round(self, baseline):
        s = self.state
        return {**({"selection_policy":s["selection_policy"]} if batch.active(s) else {}),
                "phase": "design", "round": s["round"] + 1, "attempt": 1,
                "candidate": None, "candidate_sha256": None, "finished_variants":[], "history_replay_source":None,
                "executable":None, "build_feedback": None, "build_deadline": None, "build_count": 0,
                "history": [], "no_gains": 0, "invalid": 0}

    def extend_exhausted(self, extra_rounds):
        s = self.state
        if s["status"] not in ("passed", "exhausted"):
            raise ValueError("Only completed operator runs can be extended")
        limit = s.get("round_limit", self.config["max_rounds"])
        self.set_round_limit((s["round"] if limit is None else limit) + extra_rounds)

    def set_round_limit(self, limit):
        s = self.state
        s["round_limit"] = limit
        if s["status"] in ("passed", "exhausted"):
            if not s.get("selection_policy") and not s.get("top3") and not s.get("baseline"):
                s.update(selection_policy=batch.POLICY, finished_variants=[])
            s.update(self.next_round(s["baseline"]), status="active", reason=None)
            if self.uses_cannbench:
                from cannbench.official_only import adopt
                adopt(self)
        write_json(self.root / "state.json", s)

    def run_phase(self):
        s, c = self.state, self.config
        action = s["phase"]
        folder = self.root / "rounds" / f"{s['round']:03d}"
        work = folder / f"{s['attempt']:02d}-{action}-{uuid4().hex[:8]}"
        work.mkdir(parents=True)
        req = {k: c[k] for k in ("goal", "operator", "environment", "tags", "cases", "evidence_kind")}
        req["timing_policy"] = {
            "aggregation": "Arithmetic mean after Tukey 1.5 IQR filtering within each trial",
            "sol": "3 cold-cache trials of 50 timed launches after 10 warmups, on both sides",
            "sol_evidence": "supply raw trials.candidate and trials.torch, sku, reference, "
                            "cold_cache, protocol_id, bound_source, bound_kind, memory_lower_bound_us, "
                            "compute_lower_bound_us (for roofline) and t_sol_us",
            "bound_kind": "roofline needs independent compute and memory evidence. With memory_only, "
                          "record measured times and missing inputs; leave SOL unscored.",
            "precision": "Respect the frozen intermediate dtype as well as the output tolerance",
        }
        if batch.active(s):
            req["selection_policy"]=s["selection_policy"]
            req["timing_policy"]["promotion"]={"rule":batch.prompt(s),"on_first_rankable":"Supply pytorch_timing with kind=native_pytorch and evidence=<relative JSON path>, also in evidence. The JSON contains kind=native_pytorch, operator, and measured latencies_us keyed by every frozen case. Use the same device timing protocol as the candidate."}
        req["variant_at_start"]=batch.slot(s) if batch.active(s) else None
        req.update(round=s["round"], attempt=s["attempt"], baseline_sha256=s["baseline_sha256"],
                   min_gain_pct=0 if self.uses_cannbench else c["min_gain_pct"],
                   promotion_policy=batch.prompt(s) if batch.active(s) else dual_role.PROMOTION)
        try:
            if c.get("bootstrap"):
                req["bootstrap"] = s["baseline"] is None
                if "specification" in s:
                    spec = self.root / s["specification"]
                    if file_digest(spec) != s["specification_sha256"]:
                        raise Blocked("Frozen operator specification changed")
                    req["specification"] = str(spec)
                    if s.get("pytorch_reference"):
                        torch_reference = self.root / s["pytorch_reference"]
                        if file_digest(torch_reference) != s["pytorch_reference_sha256"]:
                            raise Blocked("Frozen PyTorch reference changed")
                        req["pytorch_reference"] = str(torch_reference)
                if "reference" in s:
                    req["reference"] = self.copy("reference", work / "reference")
            changes = getattr(self, action)(folder, work, req)
        except (Blocked, ValueError, OSError, KeyError, TypeError) as exc:
            changes = {"status": "blocked", "reason": str(exc)}
        handback = changes.pop("_handback", False)
        s.update({"status": "active", "reason": None}, **changes)
        if action == "implement" and s["status"] == "active":
            s.pop("pending_repair", None)
        if not handback and s["status"] != "blocked" and action in ("design", "implement", "assess"):
            s.pop("duplicate_return", None)
        if not changes.get("precision_hold"):
            s.pop("precision_hold", None)
        if not handback and s["status"] != "blocked":
            s.pop("precision_rejection", None)
        event = {"action": action, "work": work.relative_to(self.root).as_posix(),
                 "status": "returned" if handback and s["status"] == "active" else s["status"],
                 "reason": changes.get("architecture_review_return") or
                           (changes.get("duplicate_return") or changes.get("precision_rejection") or {}).get("reason")
                           if handback else s["reason"]}
        if batch.active(s):
            event["variant"]=req.get("variant_at_start", int(work.name.split("-")[0]))
        if action == "implement" and event["status"] == "active":
            event["source_digest"] = s["candidate_sha256"]
            event["source"] = s["candidate"]
            if s.get("history_replay_source") == s["candidate"]:
                event["history_parent"] = s["plan"]["history_seed"]
            with operator_history.publication(self.store, c["operator"]):
                event["submitted_at_ns"] = time.time_ns()
                s["events"].append(event)
                write_json(self.root / "state.json", s)
        else:
            s["events"].append(event)
            write_json(self.root / "state.json", s)
        self.refresh_archive()

        if action == "implement" and event["status"] == "active":
            dual_role.record_trace(s, self.tree)
            write_json(self.root / "state.json", s)
            self.tree = evolution.index_run(self.root, s, self.config, self.archive)
        if (action == "review" and s["status"] != "blocked") or s["status"] in ("passed", "exhausted"):
            self.observe_outer()

    def recovery(self, req, report):
        if not self.uses_cannbench:
            return {}
        from cannbench.precision import repair_targets, REPAIR_FORMAT
        targets = repair_targets(report, self.root, self.config["operator"])
        if targets:
            req["precision_recovery"] = {"version": report.get("version"), "targets": targets,
                                         "instructions": REPAIR_FORMAT}
            if rejection := self.state.get("precision_rejection"):
                req["precision_recovery"]["previous_return"] = rejection["reason"]
        return targets

    def return_precision(self, phase, reason, *, legacy_plan=False):
        previous = self.state.get("precision_rejection") or {}
        count = previous.get("count", 0) + 1 if previous.get("phase") == phase else 1
        if legacy_plan:
            count = 0
        result = {"phase": phase, "_handback": True,
                  "precision_rejection": {"phase": phase, "reason": reason, "count": count}}
        if count >= 2:
            result.update(status="blocked", precision_hold=True, reason="精度修复交回两次仍未解决：" + reason)
        return result

    def specify(self, folder, work, req):
        path = work / "spec.json"
        req["specification_output"] = str(path)
        if self.uses_cannbench:
            req["role_instructions"] = "从 CANNBench 冻结的算子资料提取输入、输出及数学公式。CANNBench 提供精度与性能参照。"
        elif batch.active(self.state):
            req["role_instructions"]="pytorch_reference.py 必须导出 benchmark。用最直接的原生 PyTorch 操作或等价组合，定义 def benchmark 并支持原输入 dtype、参数和 NPU。它将作为唯一的计时参照；不要用 Python 自写低效循环代替已有原生操作。"
        migrated = self.root.parent / "template/migration"
        receipt = migrated / "receipt.json"
        imported = read_json(receipt).get("specification_sha256") if self.uses_cannbench and receipt.is_file() else None
        if imported:
            frozen_spec = migrated / "spec.json"
            if file_digest(frozen_spec) != imported:
                raise Blocked("Imported operator specification changed")
            shutil.copyfile(frozen_spec, path)
        else:
            self.role("implementer", "specify", work, req, ("summary",), ["specify"])
        spec = read_json(path)
        if (not isinstance(spec, dict) or not spec.get("inputs") or not spec.get("outputs")
                or not isinstance(spec.get("math_semantics"), dict)
                or not nonempty_text(spec["math_semantics"].get("formula"))):
            raise Blocked("Specification requires inputs, outputs and a mathematical formula")
        if self.uses_cannbench:
            return {"phase":"reference","specification":path.relative_to(self.root).as_posix(),
                    "specification_sha256":file_digest(path)}
        torch_reference = work / "pytorch_reference.py"
        if not torch_reference.is_file() or not torch_reference.stat().st_size:
            raise Blocked("Specification must include an executable PyTorch representation")
        try:
            compile(torch_reference.read_bytes(), str(torch_reference), "exec")
        except SyntaxError as exc:
            raise Blocked(f"Invalid PyTorch reference: {exc}") from exc
        return {"phase": "reference", "pytorch_reference": torch_reference.relative_to(self.root).as_posix(),
                "pytorch_reference_sha256": file_digest(torch_reference), "specification": path.relative_to(self.root).as_posix(),
                "specification_sha256": file_digest(path)}

    def reference(self, folder, work, req):
        path = work / "reference"
        path.mkdir()
        req["reference_output"] = str(path)
        official = self.root.parent / "template" / "official" / "golden.py"
        if self.uses_cannbench:
            shutil.copyfile(official, path / "golden.py")
            req["official_golden_source"] = str(official)
        self.role("acceptor", "reference", work, req, ("summary",), ["reference"])
        if not (path / "golden.py").is_file():
            raise Blocked("The reference stage must supply golden.py")
        if self.uses_cannbench and (not official.is_file() or file_digest(path / "golden.py") != file_digest(official)):
            raise Blocked("CANNBench Golden must match the frozen official Golden")
        if file_digest(Path(req["specification"])) != self.state["specification_sha256"]:
            raise Blocked("The operator specification changed during reference generation")
        return {"phase": "design", "reference": path.relative_to(self.root).as_posix(),
                "reference_sha256": tree_digest(path)}

    def design(self, folder, work, req):
        s, c = self.state, self.config
        if self.uses_cannbench and s["round"] == 1 and s["attempt"] == 1 and not s["baseline"]:
            migrated = self.root.parent / "template/migration"
            receipt = migrated / "receipt.json"
            seed = read_json(receipt).get("candidate") if receipt.is_file() else None
            if seed:
                source = migrated / "submitted"
                plan = {
                    "history_seed": {**seed, "source": str(source)},
                    "structure": "复测从旧实验导入的原样候选。",
                    "hypothesis": "旧源码在本次冻结契约下仍能复现已通过的用例。",
                    "expected_signal": "重新构建并逐用例记录正确性与耗时，由双角色验收后决定是否进入候选池。",
                }
                write_json(folder / "design.json", plan)
                return {"phase": "implement", "plan": plan}
        if self.uses_cannbench and c.get("bootstrap") and not s["baseline"] and not s.get("history_replay_source") and not batch.active(s):
            from cannbench.history_seed import best_partial
            seed = best_partial(self.root, self.store, c)
            if seed:
                plan = {"history_seed": seed, "structure": "原样复测历史部分通过的源码 " + seed["version"],
                        "hypothesis": "在本次冻结契约下验证历史精度结果。",
                        "expected_signal": "本次真机逐用例的精度、运行状态及失败输出。"}
                write_json(folder / "design.json", plan)
                return {"phase": "implement", "plan": plan}
        inherited = dual_role.parent_for(s)
        if batch.active(s):
            req["completed_variants"]=[{"variant":v["variant"],"version":v["version"],"outcome":v["outcome"],
                                        "design":v["design"],"evidence":v["artifact_dir"]} for v in s.get("finished_variants",[])]
            req["role_instructions"]="请选择轮初前三里的 base_version，默认取 trace_parent。另拟不同于同轮已有变体的方案。空池时从需求开始。"
        req["trace_parent"] = inherited
        last_path = self.root / "rounds" / f"{inherited['round']:03d}" / "report.json" if inherited else None
        if batch.active(s) and not last_path and s.get("previous_report"):
            last_path=self.root/s["previous_report"]
        last = read_json(last_path) if last_path and last_path.is_file() else None
        parent = (snapshot(self.root / inherited["source"], work / "baseline", inherited["digest"])
                  if inherited else self.copy("baseline", work / "baseline") if s["baseline"] else None)
        lesson_path = next((self.archive / Path(entry).parent.name / "card.json"
                            for entry in reversed(s["cards"]) if inherited and
                            Path(entry).parent.name.endswith(f"-r{inherited['round']:03d}")), None)
        req.update(baseline=parent, previous_report=last,
                   previous_lesson=read_json(lesson_path) if lesson_path and lesson_path.is_file() else None,
                   baseline_version=inherited["version"] if inherited else self.version_of(s["baseline"]),
                   candidate_versions=([p["version"] for p in batch.eligible_parents(s)] if batch.active(s) else
                                       [n["id"] for n in self.tree["nodes"] if n.get("source_digest")]))
        if s["baseline"] is None and s["candidate"]:
            req["previous_candidate"] = self.copy("candidate", work / "previous-candidate")
        stages = ["design", "review"] if last else ["design"]
        previous = last["attempts"][-1] if last and last.get("attempts") else None
        if batch.active(s) and last and inherited:
            previous=next((v for v in last["attempts"] if v.get("version")==inherited["version"]),None)
            req["parent_measurement"]=previous
        if self.uses_cannbench and not inherited and batch.active(s) and s.get("finished_variants"):
            previous = s["finished_variants"][-1]
            req["feedback"] = previous
        if previous and previous.get("early_repair"):
            req["early_repair"] = previous["early_repair"]
            req["role_instructions"] += " 核对 early_repair 草稿与正式报告，只采用与本次父版和失败用例相符的改动。"
        if previous and previous.get("architecture_review"):
            req["prior_architecture_review"] = dict(previous["architecture_review"],
                                                   round_report=s["previous_report"])
            req["role_instructions"] = ("读取上一候选的性能诊断、补测和架构决定。围绕 next_action 设计本轮；"
                                        "说明采用的机制及预期逐例信号。若本轮父版本不同，核对证据适用范围。")
        if inherited and inherited.get("slot_kind") in {"potential", "accuracy_repair"}:
            req["role_instructions"] += ("本名额专修 trace_parent。修复 failed_cases 并保持 passed_cases 的速度优势，"
                                         "子代必须重新验收所有冻结用例。")
        elif batch.active(s) and any(row.get("slot_kind") == "potential" for row in batch.parents(s)):
            req["role_instructions"] += "本名额从指定的 trace_parent 派生。"
        advice = advisor.for_design(self, folder, req, inherited, last)
        if advice:
            req["advisor_by_parent"] = {version:advisor.runtime_advice(self.root, row)
                                        for version, row in advice.items()}
            req["role_instructions"] = req.get("role_instructions", "") + (
                " 按所选 base_version 对应的 advisor_by_parent 建议设计变体。引用该建议和证据，"
                "在 advisor_application 字符串中说明本变体如何检验该建议；潜力位先修精度。")
        targets = self.recovery(req, previous)
        historical = self.design_context(work, req)
        plan = self.role("implementer", "design", work, req, ("structure", "hypothesis", "expected_signal"), stages)
        if batch.active(s) and plan.get("base_version"):
            if plan["base_version"] not in [p["version"] for p in batch.eligible_parents(s)]:
                if not s.get("top3") and plan["base_version"] in ("初始基线","bootstrap"):
                    plan.pop("base_version")
                else:
                    raise Blocked("Variant parent must belong to the frozen starting Top 3")
        elif inherited:
            plan["base_version"] = inherited["version"]
        elif s.get("baseline") and s["baseline"] != "baseline":
            plan["base_version"] = self.version_of(s["baseline"])
        else:
            plan.pop("base_version", None)
        if inherited and inherited.get("slot_kind") in {"potential", "accuracy_repair"}:
            plan["base_version"] = inherited["version"]
            if inherited["slot_kind"] == "potential":
                plan["repair_potential_digest"] = inherited["digest"]
            plan["repair_failed_cases"] = inherited["failed_cases"]
        if advice:
            used = advice.get(plan.get("base_version", req["baseline_version"]))
            if used:
                plan["advisor"] = used
        if "prior_architecture_review" in req:
            plan["prior_architecture_review"] = req["prior_architecture_review"]
        if targets:
            from cannbench.precision import plan_error
            error = plan_error(plan.get("precision_repair"), targets)
            if error:
                return self.return_precision("design", error)
        if "base_version" in plan and plan["base_version"] not in req["candidate_versions"]:
            raise Blocked("base_version must be one of candidate_versions")
        with operator_history.publication(self.store, c["operator"]):
            if returned := self.check_proposal("design", work, plan, historical):
                return returned
            if batch.active(s):
                write_json(folder/f"design-{batch.slot(s)}.json",plan)
            if not batch.active(s) or batch.slot(s)==1:
                write_json(folder / "design.json", plan)
        return {"phase": "implement", "plan": plan}

    def design_context(self, work, req):
        historical = operator_history.design_history(self.root, self.store, self.config, self.state["round"])
        if historical:
            archive = work / "design-history.json"
            write_json(archive, historical)
            req["design_history"] = {"file": str(archive), "ids": list(historical)}
            req["role_instructions"] = req.get("role_instructions", "") + (
                " 提交新设计或 precision_repair 前，打开 design_history.file，逐项核对全部历史方案，"
                "包括历史分支和修复版本。base_version 只能取 candidate_versions 里的版本；列表为空就省略该字段。"
                "历史失败记录可用于分析原因，把本次新改动写进 structure 或 precision_repair.change。"
                "换措辞、换版本名、重复测量或只改预期指标均算重复。"
                "返回 history_check 对象：reviewed 逐项列出已核对的全部历史 ID，closest 为最接近的历史 ID，"
                "duplicate 为布尔值，difference 写出可在源码中核对的"
                "机制、参数或数据流差异。已出现的方案应重设计。")
        if self.state.get("duplicate_return"):
            req["duplicate_return"] = self.state["duplicate_return"]
        return historical

    def check_proposal(self, phase, work, plan, historical):
        latest = operator_history.design_history(self.root, self.store, self.config, self.state["round"])
        check = operator_history.check_design(plan, latest)
        if not check and latest != historical:
            check = ("核对期间历史方案发生变化，请重新比对。", [])
        receipt = {"kind": "design", "compared": len(latest), "matches": [], "designer_review": plan.get("history_check")}
        if check:
            reason, ids = check
            receipt.update(reason=reason, matches=[{"id": key, "design": latest[key]["design"],
                                                    "versions": latest[key]["versions"]} for key in ids])
        write_json(work / "duplicate-check.json", receipt)
        if check:
            return {"phase": phase, "_handback": True, "duplicate_return": receipt}

    def implement(self, folder, work, req):
        self.separate_legacy_sources()
        s = self.state
        seed = s["plan"].get("history_seed")
        if seed and not s.get("history_replay_source"):
            candidate = work / "submitted"
            snapshot(Path(seed["source"]), candidate, seed["source_digest"])
            source = candidate.relative_to(self.root).as_posix()
            return {"phase": "build" if "build" in self.config else "test",
                    "candidate": source, "candidate_sha256": seed["source_digest"],
                    "candidate_precision_repair": None, "history_replay_source": source,
                    "implementation": "RSI 从历史归档复制原样源码，交本次构建与验收。"}
        feedback = s.get("build_feedback") or (s["history"][-1] if s["history"] else None)
        repair_plan = measured = None
        if self.uses_cannbench:
            measured = s["history"][-1] if s["history"] else None
            if not measured and batch.has_potential(s) and not seed:
                selected = next((p for p in batch.parents(s) if p["version"] == s["plan"].get("base_version")), None)
                if selected:
                    record = read_json(self.root / "rounds" / f"{selected['round']:03d}" / "report.json")
                    measured = next((a for a in record["attempts"] if a.get("version") == selected["version"]), None)
                elif not batch.parents(s) and s.get("finished_variants"):
                    measured = s["finished_variants"][-1]
            elif not measured and not seed and s.get("previous_report"):
                attempts = read_json(self.root / s["previous_report"]).get("attempts", [])
                measured = attempts[-1] if attempts else None
            targets = self.recovery(req, measured)
            if targets:
                from cannbench.precision import plan_error
                if s["history"]:
                    assessments = measured.get("assessments") or [{}]
                    repair_plan = assessments[-1].get("precision_repair")
                else:
                    repair_plan = s["plan"].get("precision_repair")
                if error := plan_error(repair_plan, targets):
                    return self.return_precision("assess" if s["history"] else "design", error, legacy_plan=True)
                req["precision_repair"] = repair_plan
        returned = s.get("duplicate_return")
        if returned and returned["kind"] == "source":
            req["duplicate_return"] = returned
            feedback = dict(feedback or {}, duplicate_source=returned)
        retry = bool(feedback)
        parent = "candidate" if retry or s["baseline"] is None else "baseline"
        # Only the draft is handed to the role. Its path may remain in a persistent
        # model session after submission, whereas the archived source must stay fixed.
        draft = work / "candidate"
        candidate = work / "submitted"
        version = self.version_of(s[parent])
        parent_source = parent_digest = None
        if not retry and s["plan"].get("base_version"):
            version = s["plan"]["base_version"]
            chosen = next(n for n in self.tree["nodes"] if n["id"] == version)
            parent_source, parent_digest = self.root / chosen["source"], chosen["source_digest"]
        elif s[parent]:
            parent_source, parent_digest = self.root / s[parent], s[parent + "_sha256"]
        pending = s.get("pending_repair")
        hint = None
        if self.uses_cannbench and not retry and not pending:
            hint = diagnostics.draft_feedback(self.root, s, self.config)
        if pending:
            snapshot(self.root / pending["work"] / "candidate", draft, pending["digest"])
        elif parent_source:
            snapshot(parent_source, draft, parent_digest)
        elif hint:
            snapshot(Path(hint["source"]), draft, hint["source_at_read"])
        else:
            draft.mkdir()
        previous_draft = parent_source.with_name("candidate") if parent_source and parent_source.name == "submitted" else None
        before = tree_digest(previous_draft) if previous_draft and previous_draft.is_dir() else None
        req.update(candidate=str(draft), design=s["plan"], parent_version=version,
                   feedback=feedback)
        req["role_instructions"] = (
            f"本次源码编辑目录是 {draft}。将本次算子和构建修改写入此目录，提交前复核实际改动路径。"
            "每次请求都有新的工作副本。父版本、日志、进化树和之前的请求目录仅供查阅。"
            "按 design 和目标环境执行 CANNBot 阶段说明，根据阶段和 description 选择 skill，按需读取正文及引用。"
            "改写示例时核对改动涉及的 API 参数类型和重载；遇到资料缺失、版本冲突或编译诊断时，再查目标机头文件。"
            "修复时先读本次 feedback 的原始证据。"
            "在 summary 中简述修改和实际引用的资料。")
        if measured and measured.get("early_repair") and not pending and not retry:
            proposed = measured["early_repair"]
            if proposed["source_digest"] == parent_digest or not parent_source and not batch.parents(s):
                req["early_repair"] = proposed
                req["role_instructions"] += " 查阅 early_repair.draft，复核后将符合本次设计的修改移入当前副本。旧草稿仅供参考。"
        if "build" in self.config:
            req["target_build"] = {"owner": "implementer", "max_attempts": 1 if batch.active(s) else self.config["max_build_attempts"],
                                   "window_seconds": self.config["build_window_seconds"]}
            req["role_instructions"] += "提交后 RSI 替实现者在目标机编译和链接，构建成功再交测试者。"
        timeout = self.config["timeout_seconds"]
        if s.get("build_feedback"):
            timeout = min(timeout, int(s["build_deadline"] - time.time()))
            if timeout <= 0:
                return self.stop_build()
        try:
            variant_feedback=(s.get("finished_variants") or [{}])[-1]
            repair=retry or batch.active(s) and variant_feedback.get("outcome") in {"compile_failed","precision_failed","timing_failed","runtime_failed","runtime_error","crash","timeout"}
            if s["plan"].get("repair_failed_cases"):
                repair = True
                req["feedback"] = dict(req.get("feedback") or measured or {}, version=s["plan"]["base_version"],
                                       failed_cases=s["plan"]["repair_failed_cases"],
                                       objective="修复所列失败用例，保留已通过用例的速度优势，全量复验。")
            elif repair and not retry:
                req["feedback"] = variant_feedback
            if not req.get("feedback") and measured and measured.get("outcome") == "precision_failed":
                req["feedback"] = measured
                repair = True
            if hint:
                req["preflight_feedback"] = hint
                req["feedback"] = req.get("feedback") or hint
                repair = True
                req["role_instructions"] += (" preflight_feedback 是上次未交付草稿的预检，核对 source 和 report_path。"
                                             "只修改新工作目录。work_id_only 表示历史记录没有源码摘要，先复核适用性。")
            response = self.role("implementer", "repair" if repair else "implement", work, req,
                                 ("summary",), ["repair" if repair else "implement"], timeout)
        except Blocked:
            if s.get("build_deadline") and s["build_deadline"] - time.time() < 1:
                return self.stop_build()
            raise
        if parent_source and tree_digest(parent_source) != parent_digest:
            raise Blocked(f"Implementation modified its frozen parent: {parent_source}; current draft: {draft}")
        if not any(draft.iterdir()):
            raise Blocked(f"Implementation returned an empty source directory: {draft}")
        digest = tree_digest(draft)
        if feedback and feedback.get("outcome") == "timing_failed" and parent_source:
            from cannbench.precision import runtime_signature
            if runtime_signature(draft) == runtime_signature(parent_source):
                receipt = {"kind": "source", "compared": 1,
                           "matches": [{"run": s["run_id"], "version": version, "source": str(parent_source)}],
                           "reason": "计时修复草稿与刚退回的版本使用相同的算子、绑定及构建源码，请修改后重交。"}
                write_json(work / "duplicate-check.json", receipt)
                return {"phase": "implement", "_handback": True, "duplicate_return": receipt}
        if digest == parent_digest and before and tree_digest(previous_draft) != before:
            raise Blocked(f"Previous draft changed but current draft is unchanged: {draft}. "
                          "On resume use the candidate path in the new request.")
        if repair_plan:
            from cannbench.precision import implementation_error
            if error := implementation_error(draft, parent_source, repair_plan["files"], self.root,
                                              self.tree["nodes"], build_repair_of=(
                                                  measured.get("version") if s.get("build_feedback") else None)):
                return self.return_precision("implement", error)
        snapshot(draft, candidate, digest)
        return {"phase": "build" if "build" in self.config else "test",
                "candidate": candidate.relative_to(self.root).as_posix(),
                "candidate_precision_repair": (dict(repair_plan, from_version=measured.get("version"),
                                                     source_digest=digest) if repair_plan else None),
                "candidate_sha256": digest, "implementation": response["summary"]}

    def recover_build_handoff(self):
        """Restore unused build time only for a repair handed in before the deadline."""
        s, c = self.state, self.config
        event = s["events"][-1] if s["events"] else {}
        if (s["status"] != "exhausted" or s.get("reason") != self.stop_build()["reason"]
                or event.get("action") != "implement" or event.get("status") != "exhausted"
                or not 0 < s.get("build_count", 0) < c["max_build_attempts"]):
            raise Blocked("No timed-out, unbuilt repair to recover")
        work = (self.root / event["work"]).resolve(strict=True)
        if work.parent != (self.root / "rounds" / f"{s['round']:03d}").resolve():
            raise Blocked("Repair does not belong to this round")
        req = read_json(work / "role/request.json")
        answer, draft = work / "role-answer.json", work / "candidate"
        if (req.get("role") != "implementer" or req.get("action") != "repair"
                or req.get("operator") != c["operator"] or req.get("round") != s["round"]
                or req.get("attempt") != s["attempt"] or Path(req["candidate"]).resolve() != draft
                or req.get("parent_version") != self.version_of(s["candidate"])
                or req.get("feedback") != s.get("build_feedback") or req.get("design") != s["plan"]
                or tree_digest(self.root / s["candidate"]) != s["candidate_sha256"]
                or not nonempty_text(read_json(answer).get("summary"))):
            raise Blocked("Repair handoff does not match the current candidate and feedback")
        files = [p for p in draft.rglob("*") if p.is_file()]
        digest = tree_digest(draft)
        if not files or digest == s["candidate_sha256"]:
            raise Blocked("Repair did not deliver changed source")
        submitted = max(p.stat().st_mtime for p in [answer, *files])
        remaining = min(c["build_window_seconds"], s["build_deadline"] - submitted)
        if remaining < 1:
            raise Blocked("Repair handoff missed the build deadline")
        s.update(pending_repair={"work": event["work"], "digest": digest, "answer_digest": file_digest(answer),
                                 "remaining_seconds": remaining}, phase="implement", status="active", reason=None,
                 build_deadline=time.time() + remaining)
        write_json(self.root / "state.json", s)

    def stop_build(self):
        return {"status": "exhausted", "phase": "done",
                "reason": "Implementation build budget exhausted; inspect build_feedback and archived logs."}

    def build(self, folder, work, req):
        s, c = self.state, self.config
        deadline = s.get("build_deadline") or time.time() + c["build_window_seconds"]
        remaining = int(deadline - time.time())
        if remaining <= 0:
            return self.stop_build()
        count = s.get("build_count", 0) + 1
        s.update(build_deadline=deadline, build_count=count)
        write_json(self.root / "state.json", s)
        version = self.version_of(s["candidate"])
        artifact = work / version
        req.update(candidate=self.copy("candidate", work / "candidate"), artifact=str(artifact),
                   version=version,
                   timeout_seconds=min(remaining, c["timeout_seconds"]))
        if count > c["max_build_attempts"]:
            return self.stop_build()
        try:
            result = ask(c["build"], work, work / "build", req["timeout_seconds"], req)
        except Blocked as exc:
            if batch.active(s):
                s["build_deadline"]=None
                s["build_count"]=count-1
                raise
            if count >= c["max_build_attempts"] or deadline - time.time() < 1:
                return dict(self.stop_build(), build_feedback={"artifact_dir": str(work), "detail": str(exc)})
            raise
        if type(result.get("passed")) is not bool or not (work / "candidate-build.log").is_file():
            raise Blocked("Build adapter must return a verdict and candidate-build.log")
        if result["passed"]:
            if not artifact.is_file() or not artifact.stat().st_size:
                raise Blocked("Successful build did not deliver an executable")
            return {"phase": "test", "executable": artifact.relative_to(self.root).as_posix(),
                    "build_feedback": None,
                    "build_count": 0, "build_deadline": None}
        feedback = {"outcome": "compile_failed", "build_attempt": count,
                    "artifact_dir": str(work), "evidence": result["evidence"]}
        if batch.active(s):
            return self.failed_variant(folder,work,"compile_failed",result["evidence"])
        changes = {"phase": "implement", "build_count": count, "build_deadline": deadline,
                   "build_feedback": feedback}
        if count >= c["max_build_attempts"] or time.time() >= deadline:
            changes.update(self.stop_build())
        return changes

    def failed_variant(self, folder, work, outcome, evidence):
        s=self.state
        result={"attempt":s["attempt"],"version":self.version_of(s["candidate"]), "candidate_sha256":s["candidate_sha256"],
                "outcome":outcome,"implementation":s["implementation"],"evidence_kind":self.config["evidence_kind"],
                "evidence":evidence,"precision":{},"performance":{},"artifact_dir":str(work),"artifact_subdir":work.name}
        return batch.finish(self,folder,result)

    def test(self, folder, work, req):
        s, c = self.state, self.config
        if tree_digest(self.root / s["candidate"]) != s["candidate_sha256"]:
            raise Blocked("Source snapshot changed before the tester's history check")
        checked = operator_history.check_source(self.root, self.store, c, s)
        if s.get("history_replay_source") == s["candidate"] and not s["baseline"]:
            seed = s["plan"]["history_seed"]
            if s["candidate_sha256"] != seed["source_digest"]:
                raise Blocked("Historical replay source differs from the selected archive")
            checked["history_replay"] = {"run_id": seed["run_id"], "version": seed["version"]}
        elif checked["matches"]:
            checked["reason"] = "候选源码与已有版本相同。请在本轮设计下修改实际实现，再提交测试。"
            write_json(work / "duplicate-check.json", checked)
            if batch.active(s):
                return self.failed_variant(folder,work,"duplicate_source",["duplicate-check.json"])
            return {"phase": "implement", "attempt": s["attempt"] + 1, "_handback": True,
                    "duplicate_return": checked}
        write_json(work / "duplicate-check.json", checked)
        req["source_history_check"] = checked
        if req.get("specification") and not self.uses_cannbench:
            req["required_invariants"] = required_invariants(read_json(Path(req["specification"])))
            req["invariant_protocol"] = (
                "For each passing precision case, measure every required invariant on the candidate. "
                "Return precision[case].invariant_checks keyed by the exact descriptions. Each entry "
                "contains max_error, tolerance and evidence (a file listed in raw.evidence). "
                "Use tolerances justified before measuring the candidate; use zero for exact checks."
            )
        if "build" in c:
            req.update(executable=str(self.root / s["executable"]), version=self.version_of(s["candidate"]),
                       baseline_version=self.version_of(s["baseline"]))
            if s.get("baseline_executable"):
                req.update(baseline_executable=str(self.root / s["baseline_executable"]))
        req.update(candidate=self.copy("candidate", work / "candidate"), candidate_sha256=s["candidate_sha256"],
                   baseline=self.copy("baseline", work / "baseline") if s["baseline"] else None,
                   min_samples=c["min_samples"])
        if batch.active(s) and not self.uses_cannbench:
            req["need_pytorch_timing"]=not (self.root/"pytorch-timing.json").exists()
        timeout = c["timeout_seconds"]
        raw = None
        from cannbench import adapter as cannbench
        command = c["measure"]
        if self.uses_cannbench:
            bootstrap = req.get("bootstrap", False)
            hint = diagnostics.preflight(self.root, c, self.root / s["candidate"], self.version_of(s["candidate"]))
            if hint:
                write_json(work / "preflight-feedback.json", hint)
                req["preflight_feedback"] = hint
            if not bootstrap:
                req["cannbench_pair_count"] = cannbench.PAIR_COUNT
            settings = read_json(Path(command[2]))
            timeout = max(timeout, cannbench.measurement_timeout(settings, bootstrap=bootstrap))
            if req.get("need_pytorch_timing"):
                timeout += cannbench.pair_timeout(settings)
            if s.get("selection_policy") == batch.CANNBENCH_POLICY:
                from cannbench.official_only import reuse
                raw = reuse(self, work, req, settings)
            else:
                raw = self.reuse_cannbench_measurement(work, req)
        diagnosis = None
        if self.uses_cannbench and raw is None:
            from cannbench.timing_diagnosis import repeated_violation
            diagnosis = repeated_violation(work, req, settings.get("runner_revision"))
        if raw is None and not diagnosis:
            try:
                if self.uses_cannbench and batch.has_potential(s):
                    from harness import early_repair
                    req["early_precision"] = True
                    raw = early_repair.measure(self, work, req,
                        lambda: ask(command, work, work / "measure", timeout, req))
                else:
                    raw = ask(command, work, work / "measure", timeout, req)
            except Blocked:
                if self.uses_cannbench:
                    diagnosis = repeated_violation(work, req, settings.get("runner_revision"))
                if not diagnosis:
                    raise
        if diagnosis:
            from cannbench.timing_diagnosis import rejection_report
            report = rejection_report(diagnosis, req)
        else:
            report = summarize(raw, req, c, work)
            from harness.sol_score import score_report
            report["sol"] = score_report(raw, report, req, c, self.root, work)
        if batch.active(s):
            report["version"] = self.version_of(s["candidate"])
        if req.get("preflight_feedback") and report["outcome"] == "precision_failed":
            report["preflight_feedback"] = req["preflight_feedback"]
        if "version" in req:
            report.update(version=req["version"], baseline_version=req["baseline_version"])
        repair = s.get("candidate_precision_repair")
        if repair and repair["source_digest"] == s["candidate_sha256"]:
            cases = report.get("cannbench", {}).get("results", {}).get("candidate", {}).get("cases", {})
            report["precision_repair_result"] = {
                "from_version": repair["from_version"], "check": repair["check"],
                "files": repair["files"], "change": repair["change"],
                "official_case_passed": {case: cases.get(case, {}).get("passed") for case in repair["cases"]}}
        if batch.active(s) and report["outcome"]=="qualified":
            report["speedup_result"]=batch.measure(self.root,work,s,c,raw,report,self.version_of(s["candidate"]))
        elif batch.has_potential(s) and report["outcome"] == "precision_failed" and report["performance"]:
            try:
                report["potential_result"] = batch.measure(self.root,work,s,c,raw,report,self.version_of(s["candidate"]), partial=True)
            except Blocked as error:
                if s.get("selection_policy") != batch.CANNBENCH_POLICY:
                    raise
                report["potential_unavailable"] = str(error)
        elif not batch.active(s) and report["outcome"] in {"baseline_ready","improved","no_gain","regressed"}:
            ranking = dual_role.rank(s, report, c, c["cannbench_listed"], self.version_of(s["candidate"]))
            report["weighted_rank"] = ranking
            report["outcome"] = ("baseline_ready" if not s.get("top3") else "improved") if ranking["admitted"] else "no_gain"
        if draft := req.get("archived_repair_draft"):
            report["early_repair"] = draft
        elif req.get("early_precision"):
            from harness import early_repair
            if draft := early_repair.confirmed(work, report, s["candidate_sha256"]):
                report["early_repair"] = draft
        req.update(design=s["plan"], implementation=s["implementation"], measurement=report)
        if "cannbench" in report:
            req["role_instructions"] = (
                "本次 CANNBench 测量已完成。读取 measurement 及其 evidence，在 observation 中汇报"
                "正确性、失败用例或同场总分与逐例耗时的变化，在 limitations 中写明测量局限。"
                "首代按单侧结果汇报，已有基线时按有效同卡配对汇报。核对冻结参考、加权综合分与前三入选情况。")
        if batch.active(s):
            ref = "CANNBench 官方基准" if self.uses_cannbench else "PyTorch"
            req["role_instructions"] = f"核对精度、逐例 {ref} 加速比、父版本差异及限制。本轮收齐变体后统一选拔。"
        if diagnosis:
            req["role_instructions"] = (
                "检查 measurement.timing_diagnosis 的两份独立官方报告。逐例说明正确性、有效计时数、"
                "未计时的用例及候选窗口拷贝次数和上限。把证据交给实现者修复，随后按原协议完整复验。")
        finding = self.role("acceptor", "test", work, req, ("observation", "limitations"), ["test"])
        for field in ("baseline", "candidate"):
            if s[field] and tree_digest(self.root / s[field]) != s[field + "_sha256"]:
                raise Blocked(f"Source snapshot changed during evaluation: {field}")
        outcome = report["outcome"]
        report.update(finding, implementation=s["implementation"],
                      artifact_dir=str(work), artifact_subdir=work.name)
        history = [*s["history"], report]
        if diagnosis and batch.active(s):
            return batch.finish(self,folder,report)
        if diagnosis:
            if any(item.get("outcome") == "timing_failed" for item in s["history"]):
                return self.route_test(folder, history, s["invalid"] + 1, s["no_gains"])
            report["route"] = "implementer"
            write_json(work / "report.json", report)
            return {"phase": "implement", "attempt": s["attempt"] + 1, "history": history,
                    "invalid": s["invalid"] + 1}
        invalid = s["invalid"] + int(outcome in {"compile_failed", "precision_failed"})
        no_gains = s["no_gains"] + int(outcome in {"no_gain", "regressed"})
        write_json(work / "report.json", report)
        return {"phase":"assess", "history":history, "invalid":invalid, "no_gains":no_gains}

    def reuse_cannbench_measurement(self, work, request):
        """Resume a tester handoff using its verified measurement of the same sources."""
        events = self.state["events"]
        if not events:
            return None
        event = events[-1]
        if event["action"] != "test" or event["status"] != "blocked":
            return None
        previous = (self.root / event["work"]).resolve()
        if previous.parent != work.parent:
            return None
        old_logs = previous / "measure"
        if not (old_logs / "request.json").is_file():
            return None
        old_request = read_json(old_logs / "request.json")
        keys = ("round", "attempt", "baseline_sha256", "candidate_sha256", "cases", "required_invariants",
                "specification", "evidence_kind", "bootstrap", "cannbench_pair_count", "selection_policy")
        if any(old_request.get(key) != request.get(key) for key in keys):
            return None
        from cannbench.adapter import recover_unrankable, needs_anchor
        try:
            if "role" in Path(event.get("reason") or "").parts:
                raw = read_json(old_logs / "stdout")
                origin = "measure/stdout"
            else:
                raw = recover_unrankable(read_json(Path(self.config["measure"][2])), request, previous)
                if not raw:
                    return None
                origin = raw["cannbench"]["results"]["candidate"]["report"]
            if not raw.get("cannbench") or (request.get("need_pytorch_timing") and
                    not raw.get("pytorch_timing") and needs_anchor(request,raw)):
                return None
            summarize(raw, request, self.config, previous)
        except (Blocked, ValueError, OSError, KeyError, TypeError):
            return None
        for relative in raw["evidence"]:
            dest = work / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(previous / relative, dest)
        logs = work / "measure"
        logs.mkdir(exist_ok=True)
        receipt = "measure/reused-from.json"
        write_json(work / receipt, {"measurement": f"{event['work']}/{origin}"})
        if receipt not in raw["evidence"]:
            raw["evidence"].append(receipt)
        write_json(logs / "request.json", request)
        write_json(logs / "stdout", raw)
        return raw

    def assess(self, folder, work, req):
        s = self.state
        report = dict(s["history"][-1])
        no_gains = s["no_gains"]
        # An unfinished assessment may have been checkpointed by the previous scorer.
        needs_comparison = ("mean_reduction_pct" not in report
                            or ("cannbench" in report and "cannbench_score_delta" not in report))
        if (not report.get("weighted_rank") and needs_comparison and report["outcome"] in {"regressed", "no_gain", "improved"}
                and report["performance"] and all("baseline_mean_us" in row and "candidate_mean_us" in row
                                                  for row in report["performance"].values())):
            previously_missed = report["outcome"] != "improved"
            compare(report, report, self.config)
            no_gains += int(report["outcome"] != "improved") - int(previously_missed)
        # A resumed run can reach assessment with a measurement from an older scorer.
        if "memory_only_estimate" in report.get("sol", {}):
            from harness.sol_score import score_report
            tested = Path(report["artifact_dir"])
            report["sol"] = score_report(read_json(tested / "measure/stdout"), report,
                                         read_json(tested / "measure/request.json"), self.config,
                                         self.root, tested)
        used = {item["name"] for item in report.get("supplements", [])}
        available = ([] if self.uses_cannbench else
                     sorted(set(self.config.get("supplemental_tests", {})).union({"tester_probe"}) - used))
        req.update(design=s["plan"], measurement=report, available_tests=available)
        if self.uses_cannbench:
            req["role_instructions"] = "只依据 CANNBench 正式报告评估本次精度与性能。选择 continue、repair 或 redesign，并在 reason 写明依据。"
        else:
            self.probe_context(req, report)
            req["role_instructions"] = ("评估本次证据；充分时 decision=continue，由 RSI 按原规则晋级或打回。"
                                        "需要补测时从 available_tests 选择，tester_probe 可提出本候选的具体测量问题。"
                                        "reason 描述问题及所需数据。也可按原约定选择 accept 或 repair。")
        if "cannbench" in report:
            req["role_instructions"] += "结合测试者的 observation、limitations 和逐例 CANNBench 数据评估设计假设。" + (batch.prompt(s) if batch.active(s) else CANNBENCH_PROMOTION)
        if report.get("early_repair"):
            req["role_instructions"] += " 复核 measurement.early_repair 的草稿和最终证据，明确仍需修改的部分。"
        req["performance_review_protocol"] = 1
        diagnosis = (performance_review.diagnose(self.root, [*s["history"][:-1], report])
                     if performance_review.enabled(self.root, self.config) else None)
        if diagnosis:
            diagnosis["probes"] = performance_review.probe_results(report)
            req["performance_diagnosis"] = report["performance_diagnosis"] = diagnosis
            req["role_instructions"] += performance_review.GUIDE
            if s.get("architecture_review_return"):
                req["role_instructions"] += " 上次退回原因：" + s["architecture_review_return"]
        targets = self.recovery(req, report)
        repeated = None
        if targets:
            from cannbench.precision import PROBE_NAME, PROBE_PLAN, repeated_failure
            if not self.uses_cannbench:
                repeated = repeated_failure(report, s["history"], self.root, self.config["operator"], targets)
            if repeated:
                probes = [p for p in report.get("supplements", []) if p["name"] == PROBE_NAME]
                resolved = any(p.get("status") == "completed" and
                               (p.get("precision_diagnostic") or {}).get("first_observed_difference") for p in probes)
                if resolved:
                    repeated = None
                else:
                    req["repeated_precision_failure"] = repeated
                    req["available_tests"] = available = [PROBE_NAME]
            req["role_instructions"] += (
                " 官方精度未通过。decision=repair 同时提交 precision_recovery 规定的 precision_repair。"
                "decision=redesign 交回下一轮设计。continue 或 accept 同样按精度失败归档。")
            historical = self.design_context(work, req)
            if repeated:
                req["role_instructions"] += " " + PROBE_PLAN
        verdict = self.role("acceptor","assess",work,req,("decision","reason"),["test"])
        decision = verdict["decision"]
        if repeated:
            from cannbench.precision import probe_plan_valid
            if decision != PROBE_NAME or not probe_plan_valid(verdict.get("precision_probe_plan"), repeated):
                return self.return_precision("assess", PROBE_PLAN)
            verdict["precision_probe_cases"] = [verdict["precision_probe_plan"]["case"]]
            report["repeated_precision_failure"] = repeated
        reopen = False
        if diagnosis and decision not in available:
            review = verdict.get("architecture_review")
            if error := performance_review.validate(review, diagnosis["probes"]):
                if not s.get("architecture_review_return"):
                    return {"phase": "assess", "architecture_review_return": error, "_handback": True}
                # An unverified architecture decision cannot open a new branch. The
                # independent evaluator's outcome still routes through the ordinary gate.
                report["architecture_review_unresolved"] = error
            else:
                report["architecture_review"] = dict(review, version=report.get("version"))
                reopen = review["disposition"] == "reopen"
        if targets:
            from cannbench.precision import plan_error
            if decision == "repair":
                if error := plan_error(verdict.get("precision_repair"), targets):
                    return self.return_precision("assess", error)
                proposal = dict(s["plan"], precision_repair=verdict["precision_repair"], history_check=verdict.get("history_check"))
                if returned := self.check_proposal("assess", work, proposal, historical):
                    return returned
            elif decision in available:
                cases = verdict.get("precision_probe_cases")
                if not isinstance(cases, list) or not cases or not all(isinstance(k, str) and k in targets for k in cases):
                    return self.return_precision("assess", "补测需关联至少一个本次官方失败用例，并说明补测问题。")
            elif decision not in ("continue", "accept", "redesign"):
                return self.return_precision("assess", "请选择 repair、redesign 或本候选尚可执行的补测。")
        report.setdefault("assessments", []).append(verdict)
        history = [*s["history"][:-1], report]
        if decision in available:
            write_json(Path(report["artifact_dir"]) / "report.json", report)
            return {"phase":"supplement", "history":history, "requested_test":decision, "no_gains":no_gains,
                    "architecture_review_return": None}
        if not targets and decision not in ("continue","accept","repair"):
            raise Blocked("Designer must select continue, accept, repair, or an available supplemental test")
        changes = self.route_test(folder,history,s["invalid"],no_gains,
                                  reopen or decision == "accept" or bool(targets and decision in ("redesign", "continue")))
        if s.get("architecture_review_return"):
            changes["architecture_review_return"] = None
        return changes

    def probe_context(self, req, report):
        """Give every role adapter the same evidence and measurement instructions."""
        req["comparison_policy"] = (
            "先核对候选与基线的源码是否相同。相同源码的耗时差只反映重复测量差异。"
            "源码有变化且收益接近分场波动时，可请求 tester_probe 在同一设备按 AB/BA 交替补测，"
            "保存每场原始计时、执行顺序和差值。晋级仍由配置的门槛决定。")
        score = report.get("sol", {})
        if self.config["evidence_kind"] != "device" or score.get("value") is not None:
            return
        req["sol_investigation"] = dict(
            detail=score.get("detail"), missing=score.get("missing_inputs", []),
            guide=str(skills.ROOT / "domains/ascendc/calibration/README.md"),
            configured_adapter=str(self.root / "config.json"),
            measurement=report["artifact_dir"], existing_probe=score.get("compute_probe"),
            instructions="根据缺项和已有证据决定是否补测。有适用方法时由设计者提出问题、测试者执行。"
                         "可复用已有标定，无法验证时记录原因。")

    def supplement(self, folder, work, req):
        s,c=self.state,self.config
        name=s["requested_test"]
        report=dict(s["history"][-1])
        req.update(measurement=report, question=report["assessments"][-1]["reason"],
                   test_name=name, version=report.get("version"), candidate=self.copy("candidate",work/"candidate"))
        if report.get("performance_diagnosis"):
            req.update(performance_diagnosis=report["performance_diagnosis"],
                       candidate_sha256=s["candidate_sha256"], architecture_probe_instructions=performance_review.PROBE_GUIDE)
        self.probe_context(req, report)
        if s.get("executable"):
            req["executable"]=str(self.root/s["executable"])
        commands = c.get("supplemental_tests", {})
        precision_plan = report["assessments"][-1].get("precision_probe_plan") if name == "precision_probe" else None
        if precision_plan or (name == "tester_probe" and name not in commands):
            req["role_instructions"] = (
                "根据设计者的 question 对已有候选执行针对性补测，使用已配置环境和冻结的参考。"
                "把新增测量证据写在本工作目录。返回 status(completed/unavailable)、detail、evidence"
                "（工作目录内的相对路径数组）、observation、limitations。无法取得数据时说明原因。")
            if "architecture_probe_instructions" in req:
                req["role_instructions"] += req["architecture_probe_instructions"]
            if precision_plan:
                from cannbench.precision import PROBE_TRACE
                req.update(precision_probe_plan=precision_plan, candidate_sha256=report["candidate_sha256"])
                req["role_instructions"] += " " + PROBE_TRACE
            finding = self.role("acceptor", "supplement", work, req,
                                ("observation","limitations","status","detail"), ["test"])
            result = {key: finding[key] for key in ("status","detail","evidence") if key in finding}
        else:
            result=ask(commands[name],work,work/"measure",c["timeout_seconds"],req)
            finding = None
        if result.get("status") not in ("completed","unavailable") or not nonempty_text(result.get("detail")):
            raise Blocked("Expected a supplemental test result and detail")
        files = result.get("evidence", [])
        if not isinstance(files, list) or (result["status"] == "completed" and not files):
            raise Blocked("Completed supplemental measurements require evidence files")
        for rel in files:
            experience.evidence_file(work, rel)
        if precision_plan and result["status"] == "completed":
            from cannbench.precision import read_probe
            try:
                diagnostic = read_probe(work, files, precision_plan, report)
                result["precision_diagnostic"] = diagnostic
                if not diagnostic["first_observed_difference"]:
                    result.update(status="unavailable", detail="已测中间值均吻合，首个观测差异仍未定位。")
            except (ValueError, OSError) as exc:
                result.update(status="unavailable", detail=f"中间值证据未通过校验：{exc}")
        if result["status"] == "completed" and "swiglu-ub-v1.json" in files and "sol_investigation" in req:
            from domains.ascendc.calibration.swiglu_9382.analysis import register
            from harness.sol_score import score_report
            original = Path(report["artifact_dir"])
            try:
                anchor = Path(report["sol"]["calibration_path"])
                register(work / "swiglu-ub-v1.json", anchor)
                report["sol"] = score_report(read_json(original/"measure/stdout"), report,
                                             read_json(original/"measure/request.json"), c, self.root, original)
            except (KeyError, OSError, TypeError, ValueError) as exc:
                result.update(status="unavailable", detail=f"未采纳片上吞吐标定：{exc}")
        if finding is not None:
            (work / "measure").mkdir(exist_ok=True)
            write_json(work / "measure" / "stdout", result)
        if finding is None:
            req["result"]=result
            finding=self.role("acceptor","supplement",work,req,("observation","limitations"),["test"])
        report.setdefault("supplements",[]).append(dict(finding,**result,name=name,question=req["question"],directory=work.name))
        write_json(Path(report["artifact_dir"])/"report.json",report)
        if precision_plan and result["status"] == "unavailable":
            failed = sum(p["name"] == name and p["status"] == "unavailable" for p in report["supplements"])
            if failed >= 2:
                return {"phase":"assess", "history":[*s["history"][:-1],report], "status":"blocked",
                        "precision_hold":True, "reason":"连续两次未取得可区分的精度证据：" + result["detail"]}
        return {"phase":"assess","history":[*s["history"][:-1],report]}

    def route_test(self,folder,history,invalid,no_gains,accepted=False):
        s,c=self.state,self.config
        report=history[-1]
        outcome=report["outcome"]
        if batch.active(s):
            return batch.finish(self,folder,report)
        close = outcome in {"improved", "baseline_ready"} or no_gains >= 2 or invalid >= c["max_invalid_attempts"]
        close = close or accepted
        report["route"] = "implementer_review" if close else "implementer"
        write_json(Path(report["artifact_dir"]) / "report.json", report)
        changes = {"history": history, "no_gains": no_gains, "invalid": invalid}
        if not close:
            return dict(changes, phase="implement", attempt=s["attempt"] + 1)
        round_report = {"schema": "operator-round/v1", "round": s["round"], "design": s["plan"],
                        "environment": c["environment"], "cases": c["cases"], "outcome": outcome,
                        "baseline_sha256": s["baseline_sha256"], "candidate_sha256": s["candidate_sha256"],
                        "no_gain_count": no_gains, "invalid_count": invalid, "attempts": history}
        write_json(folder / "report.json", round_report)
        write_round_markdown(folder, round_report)
        return dict(changes, phase="review")

    def review(self, folder, work, req):
        s, c = self.state, self.config
        report = read_json(folder / "report.json")
        if report.get("outcome") == "precision_failed" and self.uses_cannbench:
            req["precision_review"] = (
                "将仍失败的官方用例及诊断写入结论，独立探针的结果单独注明。"
                "相同源码的重复测量只用于已有候选的补测。下一轮应针对官方检查改动实现；"
                "把尚不能排除的解释明确记为假设。")
        key = f"{s['run_id']}-r{s['round']:03d}"
        req.update(report=report, trajectory=str(folder), experience_sources={
            "candidates": [n["id"] for n in self.tree["nodes"] if n["round"] == s["round"]],
            "evidence": experience.evidence_files(self.root, self.tree, s["round"])})
        req["role_instructions"] = req.get("role_instructions", "") + (
            " experiences 是要发布的新经验卡对象数组，每项引用本轮候选和证据。"
            " 没有可发布的新卡时填 []。现有卡号填 used_experience_ids。")
        batch = folder / (key + ".json")
        # Publishing is the commit point. Resume after an interruption reuses the existing card.
        retired = self.archive / "retired-cards.json"
        if not (self.archive / key / "card.json").is_file() and not (retired.is_file() and key in read_json(retired)):
            lesson = self.role("implementer", "review", work, req, ("lesson", "applicability", "next_experiment"), ["review"])
            proposals = lesson.pop("experiences")
            if isinstance(proposals, dict) and all(field in proposals for field in experience.FIELDS):
                proposals = [proposals]
            if isinstance(proposals, list):
                cards, rejected = experience.prepare(self.root, self.tree, c, s["round"], proposals)
            else:
                cards = []
                rejected = [{"proposal": None, "reason": "experiences must be a list",
                             "received_type": type(proposals).__name__}]
            write_json(batch, {"cards": cards, "rejected": rejected})
            card = {**lesson, "schema": "operator-knowledge/v1", "scope": self.scope, "outcome": report["outcome"],
                    "tags": sorted(set([c["operator"], *c["tags"], report["outcome"]])),
                    "created": datetime.now(timezone.utc).isoformat(), "round": s["round"], "id": key}
            steps = [Path(e["work"]).name for e in s["events"] if (self.root / e["work"]).parent == folder]
            trace = {"schema": "operator-trajectory/v1", "steps": [*steps, work.name], "report": "report.json",
                     "design": "design.json", "goal": c["goal"], "environment": c["environment"],
                     "upstream": self.library["catalog"]["pins"], "attempts": [
                         {"directory": a["artifact_subdir"], "report": a["artifact_subdir"] + "/report.json",
                          "evidence": [a["artifact_subdir"] + "/" + p for p in a["evidence"]]} for a in report["attempts"]]}
            knowledge.publish(self.archive, key, folder, card, trace)
        changes = {"cards": [*s["cards"], str(self.archive / key / "card.json")],
                   "previous_report": (folder / "report.json").relative_to(self.root).as_posix()}
        if batch.exists():
            changes["experience_batches"] = [*s.get("experience_batches", []), batch.relative_to(self.root).as_posix()]
        rank = report["attempts"][-1].get("weighted_rank")
        if selection:=report.get("selection"):
            pool=selection["after"]
            changes["top3"]=pool
            changes["parent_pool"]=selection.get("parent_pool",pool)
            if pool:
                winner=pool[0]
                changes.update(baseline=winner["source"],baseline_sha256=winner["digest"],baseline_executable=winner.get("executable"))
                if selection["best_changed"] and outer.location(self.root):
                    champion=meta_agent.new_champion(s,{"admitted":True,"pool":pool,"candidate":winner})
                    if champion:
                        changes["meta_events"]=[*s.get("meta_events",[]),champion]
        if rank:
            if outer.location(self.root):
                champion = meta_agent.new_champion(s, rank)
                if champion:
                    changes["meta_events"] = [*s.get("meta_events", []), champion]
            top = rank["pool"][0]
            changes.update(top3=rank["pool"], score_reference=rank["reference"],
                           baseline=top["source"], baseline_sha256=top["digest"])
            if top.get("executable"):
                changes["baseline_executable"] = top["executable"]
        archived = self.archive / key / "card.json"
        if archived.is_file():
            dual_role.publish_skill(self.store, c["operator"], self.root, s, report, read_json(archived))
        baseline = changes.get("baseline", s["baseline"])
        limit = s.get("round_limit", c["max_rounds"])
        if limit is not None and s["round"] >= limit:
            accepted = baseline not in (None, "baseline")
            return dict(changes, status="passed" if accepted else "exhausted", phase="done")
        return dict(changes, **self.next_round(baseline))
