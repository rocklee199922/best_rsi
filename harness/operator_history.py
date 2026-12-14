"""Compare proposals and frozen candidate sources across registered runs of one operator."""

from collections import Counter
from contextlib import ExitStack, contextmanager
import hashlib
from pathlib import Path
import re
import time
import unicodedata

from harness.runtime import Blocked, file_digest, nonempty_text, read_json, run_lock


@contextmanager
def publication(store, operator):
    directory = store / "runs" / ".locks" / hashlib.sha256(operator.casefold().encode()).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        deadline = time.monotonic() + 30
        while True:
            try:
                stack.enter_context(run_lock(directory))
                break
            except ValueError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        yield


def runs(root, store, operator):
    """The current run is always visible, including before its first registration."""
    yield root
    seen = {root.resolve()}
    for entry in sorted((store / "runs").glob("*.json")):
        peer = (store / read_json(entry)["root"]).resolve()
        if peer in seen or not (peer / "config.json").is_file():
            continue
        seen.add(peer)
        if read_json(peer / "config.json")["operator"].casefold() == operator.casefold():
            yield peer


def submissions(root, state, operator):
    counts = Counter()
    name = re.sub(r"[^\w-]", "_", operator)
    for event in state["events"]:
        if event["action"] == "implement" and event["status"] == "active":
            work = Path(event["work"])
            number = int(work.parent.name)
            counts[number] += 1
            yield {"version": f"{name}_round{number}_v{counts[number]}", "round": number,
                   "source": root / event.get("source", str(work / "candidate")), "work": root / work,
                   "submitted_at_ns": event.get("submitted_at_ns")}


def design_history(root, store, config, round_number):
    history = {}
    for peer in runs(root, store, config["operator"]):
        state = read_json(peer / "state.json")
        versions = list(submissions(peer, state, read_json(peer / "config.json")["operator"]))
        for path in sorted((peer / "rounds").glob("*/design.json")):
            number = int(path.parent.name)
            if peer == root and (number > round_number or
                    (number == round_number and not any(item["round"] == number for item in versions))):
                continue
            plan = read_json(path)
            key = f"{state['run_id']}/R{number}"
            history[key] = {"design": str(path), "versions": [],
                            **{k: plan[k] for k in ("structure", "hypothesis", "expected_signal", "precision_repair") if k in plan}}
            for item in versions:
                if item["round"] != number:
                    continue
                request = item["work"] / "role/request.json"
                frozen = read_json(request) if request.is_file() else {}
                version_plan = dict(frozen.get("design") or plan)
                if frozen.get("precision_repair"):
                    version_plan["precision_repair"] = frozen["precision_repair"]
                if material_design(version_plan) != material_design(plan):
                    history[key + "/" + item["version"]] = {
                        "design": str(request), "versions": [item["version"]],
                        **{k: version_plan[k] for k in ("structure", "hypothesis", "expected_signal", "precision_repair")
                           if k in version_plan}}
                else:
                    history[key]["versions"].append(item["version"])
    return history


def material_design(plan):
    def normalize(value):
        text = unicodedata.normalize("NFKC", value).replace("**", "").replace("`", "")
        text = re.sub(r"^(?:第\s*\d+\s*轮|(?:round\s*|r)\d+(?:_v\d+)?\b)\s*[：:·-]?\s*", "", text, flags=re.I)
        return " ".join(text.split()).strip(" 。.：:")
    repair = plan.get("precision_repair") or {}
    return (normalize(plan["structure"]), normalize(repair.get("change", "")), tuple(sorted(repair.get("files", []))))


def check_design(plan, history):
    material = material_design(plan)
    matches = [key for key, old in history.items() if material_design(old) == material]
    if matches:
        return "方案中的实现结构和修复改动已在历史中出现。", matches
    if history:
        review = plan.get("history_check")
        if not isinstance(review, dict) or review.get("closest") not in history or type(review.get("duplicate")) is not bool:
            return "请核对全部历史方案，返回 history_check，引用最接近方案的 ID。", []
        if review["duplicate"]:
            return "设计者核对后确认与历史方案相同。", [review["closest"]]
        reviewed = review.get("reviewed")
        if (not isinstance(reviewed, list) or not all(isinstance(key, str) for key in reviewed)
                or set(reviewed) != history.keys()):
            return "history_check.reviewed 需要逐项列出本次已核对的全部历史 ID。", []
        if not nonempty_text(review.get("difference")):
            return "请说明与最接近历史方案之间可在源码或构建配置中验证的具体差异。", []
    return None


def source_contents(folder):
    if not folder.is_dir():
        raise Blocked(f"历史候选源码不可读取：{folder}")
    files = {}
    for path in folder.rglob("*"):
        relative = path.relative_to(folder)
        if (not path.is_file() or any(p.lower() in {"docs", "test", "tests", "benchmarks", "logs", ".git", "__pycache__"}
                                      for p in relative.parts[:-1])
                or path.suffix.lower() in {".md", ".rst", ".pyc", ".log"}
                or path.name.lower() in {"license", "readme", "license.txt", "readme.txt"}):
            continue
        files[relative.as_posix()] = file_digest(path)
    return files


def submission_time(item):
    if item["submitted_at_ns"] is not None:
        return item["submitted_at_ns"]
    # Legacy archives have an immutable implementer response for the submitted draft.
    for path in (item["work"] / "role/stdout", item["source"]):
        if path.exists():
            return path.stat().st_mtime_ns
    raise Blocked(f"历史提交不可读取：{item['work']}")


def check_source(root, store, config, state):
    operator = config["operator"]
    current_path = root / state["candidate"]
    local = list(submissions(root, state, operator))
    current = next((item for item in local if item["source"] == current_path), None)
    if not current:
        raise Blocked(f"无法定位已提交的候选：{current_path}")
    current_key = (submission_time(current), state["run_id"], current["version"])
    current_files = source_contents(current_path)
    matches, compared = [], 0
    for peer in runs(root, store, operator):
        peer_state = state if peer == root else read_json(peer / "state.json")
        peer_config = config if peer == root else read_json(peer / "config.json")
        prior = []
        seed = peer / "baseline"
        if "source" in peer_config and seed.is_dir() and (peer == root or
                (peer / "config.json").stat().st_mtime_ns <= current_key[0]):
            prior.append(("initial-baseline", seed))
        for item in local if peer == root else submissions(peer, peer_state, peer_config["operator"]):
            if peer == root and item["source"] == current_path:
                break
            if peer != root and (submission_time(item), peer_state["run_id"], item["version"]) >= current_key:
                continue
            prior.append((item["version"], item["source"]))
        for version, source in prior:
            compared += 1
            if source_contents(source) == current_files:
                matches.append({"run": peer_state["run_id"], "version": version, "source": str(source)})
    return {"kind": "source", "version": current["version"], "compared": compared, "matches": matches}
