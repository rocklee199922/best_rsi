"""Validate registered templates and create self-contained operator runs."""

from copy import deepcopy
import os
from pathlib import Path, PureWindowsPath
import re
import time

from harness.operator_loop import config_from
from harness.runtime import (nonempty_text, read_json, run_lock, snapshot, staging_directory,
                             tree_digest, write_json)


PROJECT = Path(__file__).resolve().parents[1]
FIELDS = {
    "template_version", "workflow", "operator", "goal", "bootstrap", "source", "tags", "cases",
    "evidence_kind", "environment", "environment_command", "roles", "build", "measure",
    "supplemental_tests", "measurement_protocol", "max_rounds", "max_invalid_attempts",
    "variants_per_round", "meta_command", "cannbench_listed", "min_samples", "min_gain_pct", "timeout_seconds", "build_window_seconds",
    "max_build_attempts", "knowledge_top_k", "performance_review", "experience_namespace",
}


def identifier(value, field):
    if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", value)
            or re.fullmatch(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", value, re.IGNORECASE)):
        raise ValueError(f"{field} must be a name of up to 64 letters, digits, underscores or hyphens")
    return value


def local_path(directory, value, field):
    if not nonempty_text(value):
        raise ValueError(f"{field} requires a relative path")
    path = Path(value)
    if ("\\" in value or path.is_absolute() or PureWindowsPath(value).anchor or ".." in path.parts
            or not path.parts):
        raise ValueError(f"{field} must refer to a path within {directory}")
    target = (directory / path).resolve()
    if not target.is_relative_to(directory) or not target.exists():
        raise ValueError(f"{field} path is missing or outside {directory}: {value}")
    return target


def validate_paths(directory, data):
    if "source" in data and not local_path(directory, data["source"], "source").is_dir():
        raise ValueError("source must name an existing directory inside the template")
    commands = {field: data[field] for field in ("environment_command", "build", "measure", "meta_command")
                if field in data}
    commands.update(data["roles"])
    commands.update({f"supplemental_tests.{name}": argv for name, argv in
                     data.get("supplemental_tests", {}).items()})
    for field, argv in commands.items():
        python = argv[0] == "{python}"
        if python and (len(argv) < 2 or not argv[1].startswith(("{config}/", "{project}/", "-"))):
            raise ValueError(f"{field} must specify a Python script using {{config}} or {{project}}")
        for index, arg in enumerate(argv):
            if arg.startswith("{config}/"):
                target = local_path(directory, arg.removeprefix("{config}/"), field)
            elif arg.startswith("{project}/"):
                value = arg.removeprefix("{project}/")
                if not value.startswith(("harness/", "domains/", "vendor/", "cannbench/")):
                    raise ValueError(f"{field} must use {{config}} for experiment files: {arg}")
                target = local_path(PROJECT, value, field)
            else:
                if arg != "{python}" and ("{" in arg or "}" in arg or "/" in arg or "\\" in arg
                                          or PureWindowsPath(arg).anchor or arg.startswith("..")):
                    raise ValueError(f"{field} must use {{config}} or {{project}} for file paths: {arg}")
                continue
            if (index == 0 or python and index == 1) and not target.is_file():
                raise ValueError(f"{field} executable or script must be a file: {arg}")


def validate_template(name):
    group, separator, leaf = name.partition("/")
    if separator and group != "cannbench":
        raise ValueError("Use a template name or cannbench/<template>")
    templates = PROJECT / "cannbench/templates" if separator else PROJECT / "templates"
    directory = templates / identifier(leaf if separator else group, "Template")
    if directory.resolve() != directory:
        raise ValueError(f"Template must be an ordinary directory: {directory}")
    digest = tree_digest(directory)
    path = directory / "template.json"
    data = read_json(path)
    if (not isinstance(data, dict) or type(data.get("template_version")) is not int
            or data["template_version"] != 1 or data.get("workflow") != "operator/v1"):
        raise ValueError("template.json requires template_version 1 and workflow operator/v1")
    unknown = data.keys() - FIELDS
    if unknown:
        raise ValueError(f"Unknown template fields: {', '.join(sorted(unknown))}")
    config_from(deepcopy(data), path)
    env = data.get("environment")
    if "environment" in data and (not isinstance(env, dict)
                                  or not all(nonempty_text(env.get(key)) for key in ("soc", "cann", "os"))):
        raise ValueError("environment requires nonempty soc, cann and os")
    validate_paths(directory, data)
    return directory, digest


def experiment_root(name):
    return PROJECT / ".rsi" / "experiments" / identifier(name, "Experiment")


def existing_run(value):
    path = Path(value)
    if len(path.parts) == 1 and not path.anchor:
        try:
            registered = experiment_root(path.name) / "run"
        except ValueError:
            pass
        else:
            if registered.is_dir():
                return registered
    path = path.resolve()
    if any((path / "run" / name).is_file() for name in ("setup.json", "state.json")):
        return path / "run"
    return path


def create(name, experiment, *, card_policy=None):
    from harness.card_policy import check
    if card_policy is not None and card_policy != "from-history":
        check(card_policy)
    directory, digest = validate_template(name)
    target = (PROJECT / "cannbench/runs" / identifier(experiment, "Experiment")
              if directory.parent == PROJECT / "cannbench/templates" else experiment_root(experiment))
    if target.parent.resolve() != target.parent:
        raise ValueError(f"Experiments must be stored under {target.parent}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with run_lock(target.parent):
        if target.exists() or target.is_symlink() or target.is_junction():
            raise ValueError(f"Experiment already exists: {target}. Use resume to continue it.")
        with staging_directory(target.parent, ".prepare-") as staging:
            snapshot(directory, staging / "template", digest)
            staged_config = staging / "template" / "template.json"
            config = config_from(read_json(staged_config), target / "template" / "template.json")
            run = staging / "run"
            run.mkdir()
            if card_policy == "from-history":
                from harness.card_audit import archived_runs, audit
                decision = audit(archived_runs(PROJECT), exclude_operator=config["operator"])
                write_json(run / "card-policy-selection.json", decision)
                config["card_policy"] = decision["trial_policy"]
            elif card_policy is not None:
                config["card_policy"] = card_policy
            from harness.outer import pin
            if config.get("experience_namespace"):
                from harness.outer import CONTROL
                config["outer_policy"] = CONTROL
            else:
                config["outer_policy"] = pin(target / "run")
            write_json(run / "setup.json", config)
            for delay in (0.05, 0.1, 0.2, 0.4, None):
                try:
                    staging.rename(target)
                    break
                except PermissionError as error:
                    # Windows can briefly deny directory renames while files are scanned.
                    if os.name != "nt" or error.winerror not in (5, 32) or delay is None:
                        raise
                    time.sleep(delay)
    return target / "run"
