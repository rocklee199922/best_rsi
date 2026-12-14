"""Shared file, process and snapshot operations."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from uuid import uuid4


class Blocked(Exception):
    """The current phase has no usable result and may be resumed."""


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    payload = json_text(value)
    # Windows readers (antivirus, indexers, an editor) can hold the destination
    # for a moment; a transient sharing violation must not kill a long campaign.
    for attempt in range(8):
        temporary.write_text(payload, encoding="utf-8")
        try:
            temporary.replace(path)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.2 * (attempt + 1))


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def positive_int(value):
    return type(value) is int and value > 0


@contextmanager
def run_lock(root):
    # OS locks are released even if the harness process is terminated.
    with (root / ".lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError(f"cannot acquire run lock for {root}: {error}") from error
        yield


@contextmanager
def staging_directory(parent, prefix):
    """A throwaway directory that keeps the permissions inherited from its parent.

    tempfile.mkdtemp creates the directory with mode 0700, which on Windows also
    installs a protected DACL. Under a restricted (sandboxed) token the owner's
    implicit rights do not apply, so moving anything out of such a directory
    fails with WinError 5. Plain os.mkdir keeps the inherited grants, so staged
    promotions and publications work in both confined and unconfined sessions.
    """
    for _ in range(100):
        path = Path(parent) / f"{prefix}{uuid4().hex[:12]}"
        try:
            path.mkdir()
        except FileExistsError:
            continue
        break
    else:
        raise Blocked(f"cannot create a staging directory under {parent}")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def tree_digest(root):
    if not root.is_dir() or root.is_symlink() or root.is_junction():
        raise Blocked(f"expected an ordinary directory: {root}")
    entries = []

    def visit(directory):
        for path in sorted(directory.iterdir()):
            if path.is_symlink() or path.is_junction():
                raise Blocked(f"links are unsupported in snapshots: {path}")
            relative = path.relative_to(root).as_posix()
            if path.is_dir():
                entries.append([relative, None])
                visit(path)
            elif path.is_file():
                entries.append([relative, file_digest(path)])
            else:
                raise Blocked(f"unsupported snapshot entry: {path}")

    visit(root)
    return hashlib.sha256(json_text(entries).encode("utf-8")).hexdigest()


def execute(command, cwd, logs, timeout, request=None):
    logs.mkdir()
    if request is not None:
        write_json(logs / "request.json", request)
    try:
        with (logs / "stdout").open("wb") as stdout, (logs / "stderr").open("wb") as stderr:
            result = subprocess.run(
                command,
                cwd=cwd,
                input=json_text(request).encode("utf-8") if request is not None else b"",
                stdout=stdout,
                stderr=stderr,
                timeout=timeout,
                check=False,
            )
    except subprocess.TimeoutExpired as error:
        raise Blocked(f"command timed out after {timeout}s; logs: {logs}") from error
    except OSError as error:
        raise Blocked(f"command could not run: {error}; logs: {logs}") from error
    return result.returncode



def snapshot(source, destination, expected):
    if tree_digest(source) != expected:
        raise Blocked(f"snapshot digest changed: {source}")
    shutil.copytree(source, destination)
    if tree_digest(destination) != expected:
        raise Blocked(f"snapshot changed while copying: {source}")
    return str(destination)

