"""Apply ordered compatibility changes to project-owned infrastructure files."""

from __future__ import annotations

import difflib
import json
from pathlib import Path, PurePosixPath
import re
import sys

from bootstrap_transaction import File, JOURNAL, Plan

STATE = ".infra/bootstrap-migrations.json"
STOCK_HOOK = ".infra/bin/project-ci-check.sh"
STOCK_HOOK_HASH = "60643a95b295ec0c49b2bf74ea11bc8be55908adaee5d1655cd3124b325cd686"
LOCAL_HOOK = ".infra/project-ci-check.local.sh"
TOMLKIT = Path(__file__).resolve().parent / "vendor/tomlkit-0.13.3-py3-none-any.whl"


def parse_toml(file: File):
    if str(TOMLKIT) not in sys.path:
        sys.path.insert(0, str(TOMLKIT))
    import tomlkit

    return tomlkit.parse(file.data.decode("utf-8"))


def migration_sources(package, manifest, safe_path) -> list[Path]:
    sources = manifest.get("migrations", [])
    if not isinstance(sources, list):
        raise ValueError("migrations must be an ordered array")
    result = []
    for number, source in enumerate(sources, 1):
        if not isinstance(source, str) or not re.fullmatch(
            rf"migrations/{number:04d}-[a-z0-9]+(?:-[a-z0-9]+)*\.json", source
        ):
            raise ValueError(f"invalid migration number or path: {source!r}")
        result.append(safe_path(package, source))
    return result


def migration_target(target) -> str:
    if (
        not isinstance(target, str)
        or not target.startswith(".infra/")
        or PurePosixPath(target).as_posix() != target
        or target in {STATE, JOURNAL, ".infra/bootstrap-source.json", ".infra/bootstrap-update.toml"}
    ):
        raise ValueError(f"invalid migration target: {target!r}")
    return target


def remove_array_value(table, key, value) -> bool:
    from tomlkit.items import Array

    array = table.get(key)
    if array is None:
        return False
    if not isinstance(array, Array):
        raise ValueError(f"{key} must be an array")
    indices = [index for index, item in enumerate(array) if item == value]
    for index in reversed(indices):
        del array[index]
    return bool(indices)


def require_retired_hook_safe(plan, doc, digest) -> None:
    local = doc.get("local", {})
    if not isinstance(local, dict):
        raise ValueError("local must be a table")
    from tomlkit.items import Array

    tasks = doc.get("tasks")
    if tasks is not None and not isinstance(tasks, Array):
        raise ValueError("tasks must be an array")
    enabled = tasks is not None and "project-hook" in tasks
    if not enabled and "hook" not in local:
        return
    hook = local.get("hook")
    if hook is not None and hook not in (STOCK_HOOK, "project-ci-check.sh"):
        raise ValueError(f"review custom [local].hook {hook!r}; move its checks before removing the legacy hook")
    candidates = [hook] if hook is not None else ["project-ci-check.sh", STOCK_HOOK]
    for candidate in candidates:
        file = plan.read(candidate)
        if file is not None and (candidate != STOCK_HOOK or digest(file.data) != STOCK_HOOK_HASH):
            raise ValueError(f"review custom hook {candidate}; move its checks before retiring the hook")
    if STOCK_HOOK in candidates and plan.read(LOCAL_HOOK) is not None:
        raise ValueError(f"review custom hook {LOCAL_HOOK}; move its checks before retiring the hook")


def apply_operation(plan, operation, snapshot, managed, digest, dry_validation=False) -> None:
    if not isinstance(operation, dict):
        raise ValueError("migration operation must be an object")
    target = migration_target(operation.get("path"))
    kind = operation.get("kind")
    old = plan.read(target)
    if kind == "create-file":
        content = operation.get("content")
        if not isinstance(content, str) or type(operation.get("executable", False)) is not bool:
            raise ValueError("create-file needs string content and an optional executable flag")
        new = File(content.encode("utf-8"), 0o755 if operation.get("executable") else 0o644)
        if old is not None and (
            digest(old.data) != digest(new.data) or (sys.platform != "win32" and old.mode != new.mode)
        ):
            raise ValueError("file exists with different contents or permissions")
        if old is not None:
            new = old
    elif kind == "delete-file":
        previous = snapshot.get("files", {}).get(target, {})
        known_hash = operation.get("sha256", previous.get("sha256"))
        known_mode = operation.get("executable", previous.get("executable"))
        if old is not None and (
            digest(old.data) != known_hash
            or (sys.platform != "win32" and bool(old.mode & 0o100) != known_mode)
        ):
            raise ValueError("file differs from the expected legacy file; review before deleting")
        new = None
    elif kind in {"retire-project-hook", "toml-remove-array-value", "toml-remove-key"}:
        if old is None:
            return
        doc = parse_toml(old)
        if kind == "retire-project-hook":
            require_retired_hook_safe(plan, doc, digest)
            changed = remove_array_value(doc, "tasks", "project-hook")
            local = doc.get("local", {})
            if "hook" in local:
                del local["hook"]
                changed = True
        else:
            path = operation.get("key")
            if not isinstance(path, list) or not path or any(not isinstance(key, str) or not key for key in path):
                raise ValueError("expected a nonempty TOML key path")
            table = doc
            for key in path[:-1]:
                table = table.get(key, {})
                if not isinstance(table, dict):
                    raise ValueError(f"{key} must be a table")
            if kind == "toml-remove-key":
                changed = path[-1] in table
                if changed:
                    if "equals" not in operation or table[path[-1]] != operation["equals"]:
                        raise ValueError(f"unexpected value at {'.'.join(path)}")
                    del table[path[-1]]
            else:
                if not isinstance(operation.get("value"), str):
                    raise ValueError("expected a string array value")
                changed = remove_array_value(table, path[-1], operation["value"])
        if not changed:
            return
        new = File(doc.as_string().encode("utf-8"), old.mode)
        parse_toml(new)
    else:
        raise ValueError(f"unknown migration operation {kind!r}")
    if old == new:
        return
    if dry_validation:
        raise ValueError("legacy configuration was reintroduced after migration; remove the retired task and setting")
    if target in managed:
        desired = managed[target]
        if new is None or desired is None or digest(new.data) != digest(desired):
            raise ValueError("also selected for managed synchronization; review bootstrap-update.toml")
    plan.write(target, new)


def plan_migrations(plan: Plan, sources, snapshot, managed, digest, configs_only, fresh_install) -> list[str]:
    state = plan.read(STATE)
    applied = []
    if state is not None:
        document = json.loads(state.data)
        if not isinstance(document, dict) or document.get("schema") != 1 or not isinstance(document.get("applied"), list):
            raise ValueError(f"invalid migration checkpoint: {STATE}")
        applied = document["applied"]
    ids = [source.stem for source in sources]
    if applied != ids[:len(applied)]:
        raise ValueError("migration history does not match the upstream package; check the selected bootstrap revision")
    pending = ids[len(applied):]
    for source in sources:
        rule = json.loads(source.read_bytes())
        if not isinstance(rule, dict) or not isinstance(rule.get("operations"), list) or not rule["operations"]:
            raise ValueError(f"{source.stem} must declare operations")
        for operation in rule["operations"]:
            # Check the retired hook even after the checkpoint, to catch reintroduced settings.
            validate_only = source.stem in applied or fresh_install
            if validate_only and isinstance(operation, dict) and operation.get("kind") != "retire-project-hook":
                continue
            try:
                apply_operation(plan, operation, snapshot, managed, digest, validate_only)
            except (ValueError, OSError) as error:
                target = operation.get("path") if isinstance(operation, dict) else repr(operation)
                raise ValueError(f"{source.stem}: {target}: {error}") from error
    if configs_only and plan.changes:
        raise ValueError("project migrations are pending; run ./update-infra.sh before refreshing shared config")
    return [] if fresh_install else pending


def checkpoint(plan: Plan, sources) -> None:
    if sources:
        data = {"schema": 1, "applied": [source.stem for source in sources]}
        plan.write(STATE, File((json.dumps(data, indent=2) + "\n").encode("utf-8"), 0o644))


def describe(plan: Plan, pending: list[str], preview: bool, changes=None) -> None:
    for name in pending:
        print(f"  migration {name}")
    if not preview:
        return
    for target, new in (plan.changes if changes is None else changes).items():
        old = plan.original[target]
        if (old is not None and b"\0" in old.data) or (new is not None and b"\0" in new.data):
            continue
        before = old.data.decode("utf-8", errors="replace").splitlines(keepends=True) if old else []
        after = new.data.decode("utf-8", errors="replace").splitlines(keepends=True) if new else []
        print("".join(difflib.unified_diff(before, after, fromfile=f"a/{target}", tofile=f"b/{target}")), end="")
