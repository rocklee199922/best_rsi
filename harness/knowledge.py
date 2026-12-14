"""A searchable card and a self-contained evidence directory for each design round."""

import os
from pathlib import Path
import shutil
import time

from harness.runtime import read_json, staging_directory, write_json


def retrieve(store, scope, tags, limit):
    if not limit:
        return []
    matches = []
    for path in store.glob("*/card.json"):
        card = read_json(path)
        if card["scope"] != scope:
            continue
        overlap = len(set(tags) & set(card["tags"]))
        if overlap:
            matches.append((overlap, card["created"], str(path), card))
    return [dict(card, entry=entry, trajectory=str(Path(entry).parent / card["trajectory"]))
            for _, _, entry, card in sorted(matches, reverse=True)[:limit]]


_LONG_PATH_PREFIX = "\\\\?\\"


def _extended(path):
    """Windows refuses paths of 260+ characters unless they carry the extended-length prefix.

    The per-round archive copies the whole round directory, and a deep operator checkout
    (…/csrc/ops/<op>/op_kernel/<file>) under a long experiment name crosses that limit even
    though the copy itself is legal.  A directory that is still short can still hold children
    that are too long, so every absolute Windows path in the copy carries the prefix; it is
    accepted for short paths as well and only skips the redundant normalisation.
    """
    text = os.path.abspath(str(path))
    if os.name == "nt" and not text.startswith(_LONG_PATH_PREFIX):
        return _LONG_PATH_PREFIX + text
    return str(path)


def _copy_tree(source, target):
    """Copy a directory tree without tripping the Windows MAX_PATH limit."""
    source_text, target_text = _extended(source), _extended(target)
    os.makedirs(target_text, exist_ok=True)
    with os.scandir(source_text) as entries:
        for entry in entries:
            child_source = os.path.join(source_text, entry.name)
            child_target = os.path.join(target_text, entry.name)
            if entry.is_dir(follow_symlinks=False):
                _copy_tree(child_source, child_target)
            else:
                shutil.copyfile(child_source, child_target)
                try:
                    shutil.copystat(child_source, child_target)
                except OSError:
                    pass


def publish(store, key, round_dir, card, trace):
    store.mkdir(exist_ok=True, parents=True)
    entry = store / key
    if not entry.exists():
        with staging_directory(store, ".publish-") as staging:
            _copy_tree(round_dir, staging / "trajectory")
            write_json(staging / "trajectory" / "index.json", trace)
            write_json(staging / "card.json", dict(card, trajectory="trajectory/index.json"))
            lines = [f"# {card['id']}", "", card["lesson"], "", "## 适用条件", "",
                     card["applicability"], "", "## 下一个实验", "", card["next_experiment"], "",
                     "[整轮测试报告](trajectory/report.md) · [完整轨迹索引](trajectory/index.json)", ""]
            (staging / "ENTRY.md").write_text("\n".join(lines), encoding="utf-8")
            for attempt in range(5):
                try:
                    os.rename(_extended(staging), _extended(entry))
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 4:
                        raise
                    time.sleep(0.2 * (attempt + 1))
    return read_json(entry / "card.json")
