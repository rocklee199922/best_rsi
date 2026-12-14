"""Command line and campaign integration for the outer harness cycle."""

from pathlib import Path

from harness import outer
from harness.runtime import read_json


def add_commands(commands):
    sub = commands.add_parser("outer", help="inspect, reconcile and validate harness policy proposals")
    actions = sub.add_subparsers(dest="outer_action", required=True)
    actions.add_parser("status", help="show triggered reviews, evidence and the active policy")
    cards = actions.add_parser("audit-cards", help="replay fixed card policies on archived role requests")
    cards.add_argument("run_dirs", type=Path, nargs="*", help="optional operator run directories")
    sync = actions.add_parser("sync", help="index committed rounds of a campaign manifest")
    sync.add_argument("manifest", type=Path)
    work = actions.add_parser("validate", help="run a pending proposal's frozen replay and held-out experiment")
    work.add_argument("proposal")
    work.add_argument("plan", type=Path)


def sync_manifest(path):
    from harness.experiments import identifier

    path = path.resolve()
    manifest = read_json(path)
    members = {}
    for task in manifest["tasks"]:
        if "run_dir" in task:
            root = (path.parent / task["run_dir"]).resolve()
        else:
            root = outer.PROJECT / "cannbench/runs" / identifier(task["run"], "Experiment") / "run"
        if root in members:
            raise ValueError("Duplicate experiment in batch")
        members[root] = task.get("target", 0)
    name = manifest.get("outer_batch", path.parent.name)
    outer.register(name, members)
    for root in members:
        outer.sync(root)
    return outer.database()["batches"][name]


def dispatch(args):
    if args.outer_action == "audit-cards":
        from harness.card_audit import archived_runs, audit
        from harness.experiments import existing_run
        roots = ([existing_run(p) for p in args.run_dirs] if args.run_dirs else
                 archived_runs(outer.PROJECT))
        return audit(roots)
    if args.outer_action == "sync":
        return sync_manifest(args.manifest)
    if args.outer_action == "validate":
        from harness.outer_validation import validate
        return validate(args.proposal, args.plan)
    data = outer.database()
    return {k: data[k] for k in ("active", "batches", "proposals")}
