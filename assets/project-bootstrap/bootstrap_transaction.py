"""Plan and recover a bootstrap update without discarding project edits."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time
from typing import Callable

from project_toolchain import LEGACY_TOOLCHAIN, TOOLCHAIN
from project_workflows import is_workflow_target

JOURNAL = ".infra/bootstrap-transaction.json"


@dataclass(frozen=True)
class File:
    data: bytes
    mode: int


def portable_mode(mode: int) -> int:
    if os.name == "nt":
        return 0o644 if mode & stat.S_IWUSR else 0o444
    return mode


def read_file(path: Path) -> File | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"expected regular file: {path}")
    return File(path.read_bytes(), portable_mode(stat.S_IMODE(info.st_mode)))


def replace_file(path: Path, file: File) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".infra-update-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(file.data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, file.mode)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


@contextmanager
def project_lock(project: Path):
    identity = hashlib.sha256(os.fsencode(os.path.normcase(project))).hexdigest()
    # Keep the lock outside the checkout so read-only modes do not edit it.
    user = hashlib.sha256(os.fsencode(Path.home())).hexdigest()[:16]
    directory = Path(tempfile.gettempdir()) / f"rs-infra-locks-{user}"
    directory.mkdir(mode=0o700, exist_ok=True)
    with (directory / identity).open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                        raise
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def encode(file: File | None) -> list | None:
    if file is None:
        return None
    return [base64.b64encode(file.data).decode("ascii"), file.mode]


def decode(record: list | None) -> File | None:
    if record is None:
        return None
    if (
        not isinstance(record, list)
        or len(record) != 2
        or not isinstance(record[0], str)
        or type(record[1]) is not int
        or not 0 <= record[1] <= 0o7777
    ):
        raise ValueError("invalid file in bootstrap recovery record")
    return File(base64.b64decode(record[0], validate=True), portable_mode(record[1]))


class Plan:
    def __init__(self, project: Path, safe_path: Callable[[Path, str], Path]):
        self.project = project
        self.safe_path = safe_path
        self.original: dict[str, File | None] = {}
        self.changes: dict[str, File | None] = {}

    def read(self, target: str) -> File | None:
        if target not in self.original:
            self.original[target] = read_file(self.safe_path(self.project, target))
        return self.changes.get(target, self.original[target])

    def write(self, target: str, file: File | None) -> None:
        self.read(target)
        if file is not None:
            file = File(file.data, portable_mode(file.mode))
        if file == self.original[target]:
            self.changes.pop(target, None)
        else:
            self.changes[target] = file

    def apply(self) -> None:
        if not self.changes:
            return
        for target, before in self.original.items():
            if read_file(self.safe_path(self.project, target)) != before:
                raise ValueError(f"{target} changed while planning; retry the update")
        # Dict order is deliberate. Snapshot and migration checkpoint are last.
        order = [*self.changes, *(target for target in self.original if target not in self.changes)]
        records = [
            [target, encode(self.original[target]), encode(self.changes.get(target, self.original[target]))]
            for target in order
        ]
        path = self.safe_path(self.project, JOURNAL)
        document = {"schema": 1, "files": records}
        replace_file(path, File(json.dumps(document).encode("utf-8"), 0o600))
        recover(self.project, self.safe_path)


def recover(project: Path, safe_path: Callable[[Path, str], Path]) -> bool:
    path = safe_path(project, JOURNAL)
    journal = read_file(path)
    if journal is None:
        return False
    document = json.loads(journal.data)
    if not isinstance(document, dict) or document.get("schema") != 1 or not isinstance(document.get("files"), list):
        raise ValueError("invalid bootstrap recovery record")
    pending = []
    seen = {path}
    for record in document["files"]:
        if not isinstance(record, list) or len(record) != 3 or not isinstance(record[0], str):
            raise ValueError("invalid path in bootstrap recovery record")
        target, original, intended = record
        destination = safe_path(project, target)
        read_only_root_hook = target == "project-ci-check.sh" and original == intended
        version_file = target in (TOOLCHAIN, LEGACY_TOOLCHAIN, "Cargo.toml") or (
            target.endswith(".md") and ("/" not in target or target.startswith(("doc/", "docs/")))
        )
        version_write_or_read = version_file and (intended is not None or original is None)
        workflow_write_or_read = is_workflow_target(target) and (intended is not None or original is None)
        if destination in seen or not (
            target.startswith(".infra/") or target == "update-infra.sh"
            or read_only_root_hook or version_write_or_read or workflow_write_or_read
        ):
            raise ValueError(f"invalid recovery target: {target}")
        seen.add(destination)
        before, after = decode(original), decode(intended)
        current = read_file(destination)
        if current not in (before, after):
            raise ValueError(f"{target} changed since the interrupted update; review {JOURNAL}")
        if current != after:
            pending.append((destination, before, after))
    for destination, before, after in pending:
        if read_file(destination) != before:
            raise ValueError(f"{destination} changed during update; review {JOURNAL}")
        if after is None:
            destination.unlink()
        else:
            replace_file(destination, after)
    path.unlink()
    return True
