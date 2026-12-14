"""Run and inspect RSI operator experiments."""

import argparse
from pathlib import Path
import sys
from harness.runtime import (Blocked, execute, file_digest, json_text, nonempty_text,
                             positive_int, read_json, run_lock, snapshot, tree_digest, write_json)
from datetime import datetime, timezone
from uuid import uuid4


DONE = {"passed", "exhausted"}


class Harness:
    def __init__(self, root):
        self.root = root
        self.state_path = root / "state.json"
        self.state = read_json(self.state_path)
        config_path = root / "config.json"
        if file_digest(config_path) != self.state["config_sha256"]:
            raise Blocked("run configuration changed; use the original snapshot or start a new run")
        self.config = read_json(config_path)

    def record(self, event, **details):
        self.state["events"].append({"time": datetime.now(timezone.utc).isoformat(), **event})
        self.state.update(details)
        write_json(self.state_path, self.state)

    snapshot = staticmethod(snapshot)

    def call_role(self, phase, work, request, required):
        logs = work / "role"
        code = execute(self.config["roles"][phase], work, logs, self.config["timeout_seconds"], request)
        if code:
            raise Blocked(f"{phase} exited with code {code}; logs: {logs}")
        try:
            answer = read_json(logs / "stdout")
        except (ValueError, UnicodeError) as error:
            raise Blocked(f"{phase} stdout must be one UTF-8 JSON object: {logs}") from error
        if not isinstance(answer, dict) or not all(nonempty_text(answer.get(key)) for key in required):
            raise Blocked(f"{phase} must return nonempty fields {', '.join(required)}: {logs}")
        return answer

    def run_phase(self):
        state, config = self.state, self.config
        phase, attempt = state["phase"], state["attempt"]
        work = self.root / "attempts" / f"{attempt:03d}" / f"{phase}-{uuid4().hex[:12]}"
        work.mkdir(parents=True)
        event = {"phase": phase, "attempt": attempt, "work": work.relative_to(self.root).as_posix()}
        request = {"role": phase, "attempt": attempt, "goal": config["goal"],
                   "acceptance": config["acceptance"], "previous_evaluation": state["feedback"]}
        try:
            if phase == "explorer":
                request["source"] = self.snapshot(self.root / "source", work / "source", state["source_sha256"])
                plan = self.call_role(phase, work, request, ("plan",))["plan"]
                next_state = {"phase": "implementer", "plan": plan}
            elif phase == "implementer":
                request["plan"] = state["plan"]
                candidate = work / "candidate"
                request["candidate"] = self.snapshot(self.root / "source", candidate, state["source_sha256"])
                summary = self.call_role(phase, work, request, ("summary",))["summary"]
                if not any(candidate.iterdir()):
                    raise Blocked("implementer returned an empty candidate")
                next_state = {"phase": "tester", "implementation": summary,
                              "candidate": candidate.relative_to(self.root).as_posix(),
                              "candidate_sha256": tree_digest(candidate)}
            else:
                next_state = self.evaluate(work, request)
        except (Blocked, OSError) as error:
            self.record({**event, "outcome": "blocked", "reason": str(error)},
                        status="blocked", reason=str(error))
            return
        outcome = next_state.get("status", "rejected" if phase == "tester" else "completed")
        self.record({**event, "outcome": outcome},
                    **({"status": "active", "reason": None} | next_state))

    def evaluate(self, work, request):
        state, config = self.state, self.config
        candidate = self.root / state["candidate"]
        digest = state["candidate_sha256"]
        results = []
        for index, check in enumerate(config["checks"], 1):
            check_dir = work / f"check-{index:02d}"
            check_dir.mkdir()
            copy = self.snapshot(candidate, check_dir / "candidate", digest)
            logs = check_dir / "logs"
            code = execute(check["command"], copy, logs, config["timeout_seconds"])
            results.append({"name": check["name"], "exit_code": code,
                            "stdout": str(logs / "stdout"), "stderr": str(logs / "stderr")})
        request.update(plan=state["plan"], implementation=state["implementation"], checks=results,
                       candidate=self.snapshot(candidate, work / "candidate", digest), candidate_sha256=digest)
        decision = self.call_role("tester", work, request, ("verdict", "summary"))
        if decision["verdict"] not in {"pass", "fail"}:
            raise Blocked("tester verdict must be pass or fail")
        if tree_digest(candidate) != digest:
            raise Blocked("candidate changed during evaluation")
        accepted = decision["verdict"] == "pass" and all(item["exit_code"] == 0 for item in results)
        feedback = {"accepted": accepted, "candidate_sha256": digest, "checks": results,
                    "tester": {key: decision[key] for key in ("verdict", "summary")}}
        write_json(work / "evaluation.json", feedback)
        if accepted:
            return {"status": "passed", "feedback": feedback}
        if state["attempt"] >= config["max_attempts"]:
            return {"status": "exhausted", "feedback": feedback}
        return {"phase": "explorer", "attempt": state["attempt"] + 1, "feedback": feedback,
                "candidate": None, "candidate_sha256": None, "plan": None, "implementation": None}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    from harness import outer_cli
    outer_cli.add_commands(commands)
    from harness import meta_agent
    meta_agent.add_commands(commands)
    for command in ("start", "resume", "status"):
        sub = commands.add_parser(command)
        if command == "start":
            from harness.card_policy import POLICIES
            sub.add_argument("template", help="template name or cannbench/<template>")
            sub.add_argument("experiment", help="new experiment name")
            sub.add_argument("--card-policy", choices=(*POLICIES, "from-history"),
                             help="pin one card routing policy; from-history screens other operators first")
        else:
            sub.add_argument("run_dir", help="experiment name or path to an existing run")
        if command != "status":
            sub.add_argument("--steps", type=int, help="pause after this many phases")
        if command == "resume":
            sub.add_argument("--recover-handoff", action="store_true", help="recover a repair submitted before its deadline")
            budget = sub.add_mutually_exclusive_group()
            budget.add_argument("--more-rounds", type=int, help="extend an exhausted operator run")
            budget.add_argument("--unlimited-rounds", action="store_true", help="resume without a round budget")
    validate = commands.add_parser("validate-template", help="check a template without running it")
    validate.add_argument("template")
    sync = commands.add_parser("sync-knowledge", help="publish historical RSI cards to knowledge/ under the RSI root")
    sync.add_argument("runs", nargs="*", help="run directories or experiment names; defaults to this checkout's runs")
    index = commands.add_parser("index", help="rebuild operator lineage without running a phase")
    index.add_argument("run_dir", type=Path)
    index.add_argument("--import-experiences", metavar="FILE", type=Path,
                       help="publish a reviewed archive manifest against its original evidence")
    query = commands.add_parser("experience", help="search verified cards without executing a role")
    query.add_argument("run_dir", type=Path)
    query.add_argument("--stage", action="append", required=True)
    query.add_argument("--query", required=True)
    query.add_argument("--before-round", type=int, help="historical lookup in this run only")
    trace = commands.add_parser("trace", help="inspect the lineage visible before a round")
    trace.add_argument("run_dir", type=Path)
    trace.add_argument("--before-round", type=int, required=True)
    trace.add_argument("--candidate")
    args = parser.parse_args()
    root = None
    try:
        from harness import experiments

        if args.command == "meta":
            print(json_text(meta_agent.dispatch(args)), end="")
            return 0

        if args.command == "outer":
            print(json_text(outer_cli.dispatch(args)), end="")
            return 0

        if args.command == "sync-knowledge":
            from harness import experience
            roots = ([experiments.existing_run(item) for item in args.runs] if args.runs else
                     [p.parent for group in (".rsi/experiments", "cannbench/runs")
                      for p in sorted((experiments.PROJECT / group).glob("*/run/state.json"))])
            indexed = []
            for directory in roots:
                with run_lock(directory):
                    state = read_json(directory / "state.json")
                    if state.get("workflow") == "operator/v1":
                        experience.sync_run(directory, read_json(directory / "config.json"), state)
                        indexed.append(state["run_id"])
            print(json_text({"knowledge_dir": str(experience.shared_store()), "indexed_runs": indexed}), end="")
            return 0

        if args.command == "validate-template":
            directory, _ = experiments.validate_template(args.template)
            print(json_text({"template": args.template, "path": str(directory / "template.json"),
                             "status": "valid"}), end="")
            return 0
        if args.command != "start":
            root = experiments.existing_run(args.run_dir)
        if args.command == "trace":
            from harness.evolution import trace_at
            if args.before_round < 1:
                raise ValueError("--before-round must be positive")
            print(json_text(trace_at(read_json(root / "evolution.json"), args.before_round, args.candidate)), end="")
            return 0
        if args.command in ("index", "experience"):
            from harness import experience
            from harness.operator_loop import OperatorLoop
            state = read_json(root / "state.json")
            if state.get("workflow") != "operator/v1":
                raise ValueError("Expected an operator/v1 run")
            config = read_json(root / "config.json")
            if args.command == "experience":
                if any(s not in experience.STAGES for s in args.stage):
                    raise ValueError("Unknown CANNBot stage")
                if args.before_round is not None and args.before_round < 1:
                    raise ValueError("--before-round must be positive")
                cutoff = state["round"] + int(state["phase"] == "done")
                cards = experience.select(experience.store_for_run(root), config, args.stage, args.query,
                                          config["knowledge_top_k"], state["run_id"],
                                          args.before_round or cutoff, replay=args.before_round is not None)
                print(json_text(cards), end="")
                return 0
            with run_lock(root):
                loop = OperatorLoop(root)
                state = loop.state
                imported = []
                if args.import_experiences:
                    manifest = read_json(args.import_experiences)
                    if manifest["run_id"] != state["run_id"]:
                        raise ValueError("Archive manifest belongs to a different run")
                    for batch in manifest["batches"]:
                        number, available = batch["round"], batch["available_after_round"]
                        if not (type(number) is int and type(available) is int and 1 <= number <= available <= state["round"]):
                            raise ValueError("Invalid archive availability round")
                        cards, rejected = experience.prepare(root, loop.tree, config, number, batch["proposals"],
                                                             available_after=available, source="archive")
                        if rejected:
                            raise ValueError(f"Invalid archive proposals in round {number}: {rejected}")
                        imported.append((f"{state['run_id']}-r{number:03d}-archive", cards))
                    for key, cards in imported:
                        experience.publish(loop.store, key, cards)
                print(json_text({"tree": str(root / "evolution.json"), "nodes": len(loop.tree["nodes"]),
                                 "events": len(loop.tree["events"]), "archived_cards": sum(len(c) for _, c in imported)}), end="")
                return 0
        if args.command == "status":
            if (root / "setup.json").exists() and not (root / "state.json").exists():
                print(json_text({"status": "setup", "phase": "initialize", "run_dir": str(root)}), end="")
                return 0
            print(json_text(read_json(root / "state.json")), end="")
            return 0
        if args.steps is not None and not positive_int(args.steps):
            parser.error("--steps must be a positive integer")
        extra_rounds = getattr(args, "more_rounds", None)
        unlimited_rounds = getattr(args, "unlimited_rounds", False)
        if extra_rounds is not None and not positive_int(extra_rounds):
            parser.error("--more-rounds must be a positive integer")
        if args.command == "start":
            root = experiments.create(args.template, args.experiment, card_policy=args.card_policy)
        with run_lock(root):
            if (root / "setup.json").is_file() and not (root / "state.json").is_file():
                from harness.operator_loop import initialize as initialize_operator
                initialize_operator(read_json(root / "setup.json"), root)
            if read_json(root / "state.json").get("workflow") == "operator/v1":
                from harness.operator_loop import OperatorLoop
                harness = OperatorLoop(root)
                if getattr(args, "recover_handoff", False):
                    if extra_rounds is not None or unlimited_rounds:
                        raise ValueError("Recover the existing round separately from changing its round budget")
                    harness.recover_build_handoff()
                if unlimited_rounds:
                    harness.set_round_limit(None)
                elif extra_rounds is not None:
                    harness.extend_exhausted(extra_rounds)
            else:
                if extra_rounds is not None or unlimited_rounds:
                    raise ValueError("Round budget options require an operator/v1 run")
                harness = Harness(root)
            steps = 0
            while harness.state["status"] not in DONE and (args.steps is None or steps < args.steps):
                harness.run_phase()
                steps += 1
                if harness.state["status"] == "blocked":
                    break
            print(json_text(harness.state), end="")
            return {"passed": 0, "active": 0, "exhausted": 1, "blocked": 2}[harness.state["status"]]
    except (ValueError, OSError, Blocked) as error:
        print(error, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(f"Interrupted. Resume with: python rsi.py resume \"{root}\"" if root
              else "Interrupted before a run started.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
