#!/usr/bin/env python3
"""Install the centrally maintained bootstrap files into one project."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

import bootstrap_migrations as migrations
from bootstrap_transaction import File, JOURNAL, Plan, project_lock, recover
from project_toolchain import DEFAULTS, project_version_updates
from project_workflows import project_workflow_updates


PACKAGE_ROOT = Path(__file__).resolve().parent
SNAPSHOT = Path(".infra/bootstrap-source.json")
TEMP_MARKER = ".rs-infra-bootstrap-temp"


def digest(data: bytes) -> str:
    # Git for Windows may materialize managed text files with CRLF endings.
    # Hash their canonical LF form so snapshots stay portable across checkouts.
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def executable_mode_matches(actual: bool, expected: bool, *, windows: bool | None = None) -> bool:
    if windows is None:
        windows = os.name == "nt"
    return windows or actual == expected


def safe_path(root: Path, value: str) -> Path:
    rel = PurePosixPath(value)
    if rel.is_absolute() or not rel.parts or ".." in rel.parts or "\\" in value or ":" in value or rel.as_posix() != value:
        raise ValueError(f"unsafe repository path: {value!r}")
    path = root.joinpath(*rel.parts)
    resolved_root = root.resolve()
    resolved_parent = path.parent.resolve()
    if resolved_parent != resolved_root and resolved_root not in resolved_parent.parents:
        raise ValueError(f"path escapes project root: {value!r}")
    cursor = root
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"refusing symlink target: {value!r}")
    return path


def load_manifest(package: Path) -> dict:
    manifest_path = safe_path(package, "manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("version") != 1 or not isinstance(manifest.get("files"), list) or not isinstance(manifest.get("profiles", {}), dict):
        raise ValueError("unsupported or invalid project-bootstrap manifest")
    targets: set[str] = set()
    all_entries = list(manifest["files"])
    for profile, entries in manifest.get("profiles", {}).items():
        if not profile or not isinstance(entries, list):
            raise ValueError(f"invalid profile {profile!r}")
        all_entries.extend(entries)
    for entry in all_entries:
        source, target = entry.get("source"), entry.get("target")
        if not isinstance(source, str) or not isinstance(target, str):
            raise ValueError("manifest source and target must be strings")
        safe_path(package, source)
        safe_path(Path("/project-root"), target)
        if target in targets:
            raise ValueError(f"duplicate manifest target: {target}")
        targets.add(target)
        if not isinstance(entry.get("executable"), bool):
            raise ValueError(f"missing executable flag for {target}")
    sources = manifest.get("config_sources", [])
    if not isinstance(sources, list):
        raise ValueError("config_sources must be an array")
    names: set[str] = set()
    directories: set[str] = set()
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("invalid config source")
        name, directory, repository = (source.get(key) for key in ("name", "directory", "repository"))
        local = source.get("local")
        if not all(isinstance(value, str) and value for value in (name, directory)):
            raise ValueError("config source name and directory must be nonempty strings")
        if (isinstance(repository, str) and bool(repository)) == (local == "manager"):
            raise ValueError(f"config source {name} must specify repository or local manager")
        if local is not None and local != "manager":
            raise ValueError(f"invalid local config source: {local!r}")
        if name in names or directory in directories:
            raise ValueError(f"duplicate config source: {name}")
        if "/" in name or "\\" in name or name in {".", ".."}:
            raise ValueError(f"invalid config source name: {name}")
        if "/" in directory or "\\" in directory or directory in {".", ".."}:
            raise ValueError(f"invalid config directory: {directory}")
        names.add(name)
        directories.add(directory)
    for key in ("retired_targets", "removed_targets"):
        targets = manifest.get(key, [])
        if not isinstance(targets, list) or any(not isinstance(target, str) for target in targets):
            raise ValueError(f"{key} must be an array of paths")
        if len(targets) != len(set(targets)):
            raise ValueError(f"duplicate target in {key}")
        for target in targets:
            safe_path(Path("/project-root"), target)
            if target == SNAPSHOT.as_posix():
                raise ValueError("cannot retire bootstrap snapshot")
    deprecated_profiles = manifest.get("deprecated_profiles", [])
    if (
        not isinstance(deprecated_profiles, list)
        or any(not isinstance(profile, str) or not profile for profile in deprecated_profiles)
        or len(deprecated_profiles) != len(set(deprecated_profiles))
    ):
        raise ValueError("deprecated_profiles must be an array of unique profile names")
    if set(deprecated_profiles) & set(manifest.get("profiles", {})):
        raise ValueError("a profile cannot be both active and deprecated")
    migrations.migration_sources(package, manifest, safe_path)
    return manifest


def config_entries(manifest: dict, checkout_root: Path, package_root: Path | None = None) -> tuple[list[tuple[dict, Path]], dict[str, str]]:
    """Resolve each owner's declared conf files, fetching external sources."""
    entries: list[tuple[dict, Path]] = []
    versions: dict[str, str] = {}
    targets = {entry["target"] for entry in manifest["files"]}
    for profile_entries in manifest.get("profiles", {}).values():
        targets.update(entry["target"] for entry in profile_entries)
    for source in manifest.get("config_sources", []):
        if source.get("local") == "manager":
            if package_root is None:
                raise ValueError("manager config source requires package root")
            checkout = package_root.parent.parent
        else:
            for attempt in range(1, 5):
                checkout = checkout_root / f"{source['name']}-{attempt}"
                try:
                    subprocess.run(
                        ["git", "clone", "--quiet", "--depth", "1", "--single-branch", "--branch", "main", source["repository"], str(checkout)],
                        check=True,
                    )
                    break
                except subprocess.CalledProcessError:
                    if attempt == 4:
                        raise
                    delay = 2**attempt
                    print(f"warning: clone {source['name']} failed (attempt {attempt}/4); retrying in {delay}s", file=sys.stderr)
                    time.sleep(delay)
        conf = checkout / "conf"
        config_manifest_path = safe_path(conf, "manifest.json")
        if not config_manifest_path.is_file() or config_manifest_path.is_symlink():
            raise ValueError(f"missing regular conf/manifest.json in {source['name']}")
        manifest_bytes = config_manifest_path.read_bytes().replace(b"\r\n", b"\n")
        config_manifest = json.loads(manifest_bytes)
        files = config_manifest.get("files")
        if config_manifest.get("version") != 1 or not isinstance(files, list):
            raise ValueError(f"invalid conf/manifest.json in {source['name']}")
        hasher = hashlib.sha256()
        hasher.update(b"manifest.json\0" + manifest_bytes)
        for item in files:
            if not isinstance(item, dict) or not isinstance(item.get("source"), str) or not isinstance(item.get("target"), str):
                raise ValueError(f"invalid config entry in {source['name']}")
            path = safe_path(conf, item["source"])
            if not path.is_file() or path.is_symlink():
                raise ValueError(f"missing regular config file {item['source']} in {source['name']}")
            hasher.update(item["source"].encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n"))
            relative_target = PurePosixPath(item["target"])
            if relative_target.is_absolute() or not relative_target.parts or ".." in relative_target.parts or "\\" in item["target"]:
                raise ValueError(f"unsafe config target: {item['target']!r}")
            target = f".infra/{source['directory']}/{item['target']}"
            safe_path(Path("/project-root"), target)
            if target in targets:
                raise ValueError(f"duplicate manifest target: {target}")
            targets.add(target)
            entries.append(({"target": target, "executable": False}, path))
        if source["name"] == "rs-infra-dependency":
            current = conf / "policy/current.toml"
            if not current.is_file() or current.is_symlink():
                raise ValueError("dependency current baseline pointer is missing")
            if not {".infra/dependency/policy.toml", ".infra/dependency/policy/current.toml"} <= targets:
                raise ValueError("dependency policy and current pointer must be installed together")
            match = re.fullmatch(r'\s*baseline\s*=\s*"([A-Za-z0-9._-]+)"\s*', current.read_text(encoding="utf-8"))
            baseline = match.group(1) if match else None
            expected = {f".infra/dependency/policy/baselines/{baseline}.{suffix}" for suffix in ("txt", "toml")}
            if baseline is None or len(expected & targets) != 1:
                raise ValueError("dependency current baseline is absent from conf/manifest.json")
        versions[source["name"]] = "sha256:" + hasher.hexdigest()
    return entries, versions


def bootstrap_update_config(manifest: dict, project: Path) -> tuple[list[str], str | None, list[str]]:
    """Read selected profiles and remove explicitly deprecated names in memory."""
    config = safe_path(project, ".infra/bootstrap-update.toml")
    if not config.exists():
        return [], None, []
    if config.is_symlink() or not config.is_file():
        raise ValueError(".infra/bootstrap-update.toml must be a regular file")

    original = config.read_text(encoding="utf-8")
    lines = original.splitlines(keepends=True)
    profiles: list[str] = []
    deprecated = set(manifest.get("deprecated_profiles", []))
    removed: list[str] = []
    migrated_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            migrated_lines.append(line)
            continue
        key, separator, value = line.partition("=")
        if not separator or key.strip() != "profiles":
            raise ValueError("bootstrap-update.toml only supports the profiles array")
        parsed = json.loads(value.strip())
        if not isinstance(parsed, list) or any(not isinstance(name, str) for name in parsed):
            raise ValueError("profiles must be an array of strings in bootstrap-update.toml")
        profiles = parsed
        remaining = [name for name in parsed if name not in deprecated]
        removed.extend(name for name in parsed if name in deprecated)
        if len(remaining) != len(parsed):
            indent = line[:len(line) - len(line.lstrip())]
            newline = "\n" if line.endswith("\n") else ""
            migrated_lines.append(f"{indent}profiles = {json.dumps(remaining)}{newline}")
        else:
            migrated_lines.append(line)

    migrated = "".join(migrated_lines)
    selected = [name for name in profiles if name not in deprecated]
    return selected, migrated if migrated != original else None, list(dict.fromkeys(removed))


def selected_entries(manifest: dict, project: Path, profiles: list[str] | None = None) -> list[dict]:
    entries = list(manifest["files"])
    if profiles is None:
        profiles, _, _ = bootstrap_update_config(manifest, project)
    known = manifest.get("profiles", {})
    for name in profiles:
        if name not in known:
            if name in manifest.get("deprecated_profiles", []):
                raise ValueError(
                    f"obsolete bootstrap profile {name}; remove it from .infra/bootstrap-update.toml"
                )
            raise ValueError(f"unknown bootstrap profile: {name}")
        entries.extend(known[name])
    return entries


def package_state(package: Path, manifest: dict) -> str:
    hasher = hashlib.sha256()
    manifest_bytes = (package / "manifest.json").read_bytes()
    hasher.update(b"manifest.json\0" + manifest_bytes.replace(b"\r\n", b"\n"))
    entries = list(manifest["files"])
    for profile_entries in manifest.get("profiles", {}).values():
        entries.extend(profile_entries)
    for entry in entries:
        source = safe_path(package, entry["source"])
        data = source.read_bytes()
        executable = entry["executable"]
        canonical_data = data.replace(b"\r\n", b"\n")
        hasher.update(entry["target"].encode() + b"\0" + canonical_data + (b"\1" if executable else b"\0"))
    for source in migrations.migration_sources(package, manifest, safe_path):
        hasher.update(source.name.encode() + b"\0" + source.read_bytes().replace(b"\r\n", b"\n"))
    return hasher.hexdigest()


def project_state(project: Path) -> tuple[dict, list[str]]:
    snap_path = safe_path(project, SNAPSHOT.as_posix())
    if not snap_path.is_file():
        return {}, [SNAPSHOT.as_posix()]
    snapshot = json.loads(snap_path.read_text(encoding="utf-8"))
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("schema") != 1
        or not isinstance(snapshot.get("files"), dict)
        or not isinstance(snapshot.get("config_sources", {}), dict)
    ):
        raise ValueError("invalid bootstrap snapshot")
    drift: list[str] = []
    recorded = snapshot.get("files", {})
    for target, expected in recorded.items():
        path = safe_path(project, target)
        if not path.is_file():
            drift.append(target)
            continue
        mode = bool(path.stat().st_mode & stat.S_IXUSR)
        if digest(path.read_bytes()) != expected.get("sha256") or not executable_mode_matches(mode, expected.get("executable")):
            drift.append(target)
    return snapshot, drift


def obsolete_baselines(project: Path, snapshot: dict, current_targets: set[str]) -> list[Path]:
    """Find previous managed baselines that the current manifest no longer installs."""
    obsolete = []
    for target, record in snapshot.get("files", {}).items():
        if not target.startswith(".infra/dependency/policy/baselines/") or target in current_targets:
            continue
        path = safe_path(project, target)
        if not path.is_file() or path.is_symlink() or digest(path.read_bytes()) != record.get("sha256"):
            raise ValueError(f"obsolete baseline was modified or is missing: {target}")
        obsolete.append(path)
    return obsolete


def retired_config_paths(project: Path, manifest: dict, snapshot: dict, current_targets: set[str]) -> list[Path]:
    """Remove unchanged retired files and release modified ones to the project."""
    obsolete = []
    recorded = snapshot.get("files", {})
    removed = set(manifest.get("removed_targets", []))
    for target in dict.fromkeys([*manifest.get("retired_targets", []), *manifest.get("removed_targets", [])]):
        if target in current_targets:
            continue
        path = safe_path(project, target)
        record = recorded.get(target)
        if not path.exists():
            continue
        if not path.is_file():
            raise ValueError(f"retired config is not a regular file: {target}")
        if target in removed:
            obsolete.append(path)
            continue
        if record is None or digest(path.read_bytes()) != record.get("sha256"):
            continue
        mode = bool(path.stat().st_mode & stat.S_IXUSR)
        if not executable_mode_matches(mode, record.get("executable")):
            continue
        obsolete.append(path)
    return obsolete


def revision(package: Path) -> str:
    value = os.environ.get("RS_INFRA_SOURCE_REVISION")
    if value:
        return value
    try:
        return subprocess.check_output(["git", "-C", str(package), "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def cleanup_downloaded_package() -> None:
    value = os.environ.pop("RS_INFRA_BOOTSTRAP_TEMP_ROOT", None)
    if not value:
        return
    root = Path(value)
    marker = root / TEMP_MARKER
    try:
        if root.is_symlink() or not root.is_dir() or not root.name.startswith("rs-infra-bootstrap."):
            return
        if marker.read_text(encoding="utf-8") != "rs-infra-bootstrap-temp-v1\n":
            return
        shutil.rmtree(root)
    except OSError as error:
        print(f"warning: unable to clean bootstrap download {root}: {error}", file=sys.stderr)


def install_analyzer_for_legacy_bootstrap(project: Path, package: Path, package_files: dict, args) -> None:
    """Complete one-step upgrades whose already-running bootstrap predates Analyzer installation."""
    required = {".infra/bin/style-analyze.sh", ".infra/lib/style_analyze.py", ".infra/style/.gitignore"}
    if (args.defer_style_analyzer_install or args.configs_only or args.dry_run or args.status
            or not required.issubset(package_files)):
        return
    runner = os.environ.get("RS_INFRA_TOOLS_BIN")
    if not runner:
        # Fresh initialization builds the manager after sync, then explicitly
        # requests installation. Direct sync remains a file-only operation.
        return
    shared = os.environ.get("RS_INFRA_SHARED_ROOT")
    supplied_project = os.environ.get("RS_INFRA_PROJECT_ROOT")
    if (not shared or (Path(shared) / "assets/project-bootstrap").resolve() != package
            or not supplied_project or Path(supplied_project).resolve() != project):
        raise ValueError("Analyzer install hook requires the matching bootstrap runtime context")
    executable = Path(runner)
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError("Analyzer install hook cannot execute the bootstrap tool manager")
    subprocess.run([str(executable), "prewarm", "--project", str(project),
                    "--install-style-analyzer"], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--package-root", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--configs-only", action="store_true", help="install shared config without replacing project bootstrap scripts")
    parser.add_argument("--defer-style-analyzer-install", action="store_true", help=argparse.SUPPRESS)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--yes", action="store_true", help="accepted for compatibility; updates do not prompt")
    modes.add_argument("--dry-run", action="store_true", help="list targets without writing")
    modes.add_argument("--status", action="store_true", help="compare this package with the installed snapshot")
    modes.add_argument("--check", action="store_true", help="check the installed snapshot without fetching")
    args = parser.parse_args()
    project = args.project_root.resolve()
    package = args.package_root.resolve()
    try:
        with project_lock(project):
            return sync_project(project, package, args)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    finally:
        cleanup_downloaded_package()


def sync_project(project: Path, package: Path, args) -> int:
    if safe_path(project, JOURNAL).exists():
        if args.check or args.status or args.dry_run or args.configs_only:
            raise ValueError("an infrastructure update was interrupted; run ./update-infra.sh to resume")
        recover(project, safe_path)
        print("Resumed interrupted bootstrap update")
    plan = Plan(project, safe_path)

    def read_project_bytes(target: str) -> bytes | None:
        file = plan.read(target)
        return file.data if file is not None else None

    if args.check:
        snapshot, drift = project_state(project)
        if drift:
            print("locally modified or missing: " + ", ".join(drift))
            return 1
        if DEFAULTS in snapshot["files"]:
            updates = project_version_updates(project, read_project_bytes(DEFAULTS), read_project_bytes, PACKAGE_ROOT / "vendor")
            if updates:
                print("Rust version differs from the shared build toolchain: " + ", ".join(updates))
                print("run ./update-infra.sh")
                return 1
        workflow_updates = project_workflow_updates(project, read_project_bytes)
        if workflow_updates:
            print("GitHub CI workflow ref must use @main: " + ", ".join(workflow_updates))
            print("run ./update-infra.sh")
            return 1
        print("installed shared config snapshot matches")
        return 0

    manifest = load_manifest(package)
    fresh_install = not safe_path(project, ".infra").exists()
    plan.read(SNAPSHOT.as_posix())
    old_snapshot, drift = project_state(project)
    if args.configs_only:
        profiles, bootstrap_config_update = [], None
    else:
        plan.read(".infra/bootstrap-update.toml")
        profiles, bootstrap_config_update, removed_profiles = bootstrap_update_config(manifest, project)
        if removed_profiles:
            print("deprecated bootstrap profiles will be removed: " + ", ".join(removed_profiles))
    entries = [] if args.configs_only else selected_entries(manifest, project, profiles)
    sources = migrations.migration_sources(package, manifest, safe_path)
    package_digest = package_state(package, manifest)
    source_revision = revision(package)
    with tempfile.TemporaryDirectory(prefix="rs-infra-config-") as checkout_directory:
        external, config_versions = config_entries(manifest, Path(checkout_directory), package)
        planned_sources = [(entry, safe_path(package, entry["source"])) for entry in entries] + external
        managed = {entry["target"]: source.read_bytes() for entry, source in planned_sources}
        package_files = {
            entry["target"]: {"sha256": digest(managed[entry["target"]]), "executable": entry["executable"]}
            for entry, _ in planned_sources
        }
        if args.configs_only:
            package_files = retain_managed_files(manifest, old_snapshot, package_files)

        pending = migrations.plan_migrations(
            plan, sources, old_snapshot, {} if args.configs_only else managed, digest,
            args.configs_only, fresh_install,
        )
        if args.configs_only and pending and ".infra/ci/ci.toml" in managed:
            raise ValueError("run ./update-infra.sh to migrate project CI before refreshing shared config")
        migration_changes = plan.changes.copy()
        version_updates = {}
        if DEFAULTS in managed:
            version_updates = project_version_updates(project, managed[DEFAULTS], read_project_bytes, PACKAGE_ROOT / "vendor")
            for target, data in version_updates.items():
                existing = plan.read(target)
                plan.write(target, File(data, existing.mode if existing else 0o644))
        workflow_updates = project_workflow_updates(project, read_project_bytes)
        for target, data in workflow_updates.items():
            existing = plan.read(target)
            plan.write(target, File(data, existing.mode if existing else 0o644))
        current_targets = set(package_files)
        obsolete_targets = [
            target for target in old_snapshot.get("files", {})
            if target.startswith(".infra/dependency/policy/baselines/") and target not in current_targets
        ]
        obsolete_targets.extend(
            target for key in ("retired_targets", "removed_targets")
            for target in manifest.get(key, []) if target not in current_targets
        )
        for target in obsolete_targets:
            plan.read(target)
        obsolete = obsolete_baselines(project, old_snapshot, current_targets)
        obsolete.extend(retired_config_paths(project, manifest, old_snapshot, current_targets))

        if args.status:
            current = old_snapshot.get("package_sha256")
            if (
                current == package_digest and old_snapshot.get("config_sources", {}) == config_versions
                and not drift and bootstrap_config_update is None and not obsolete and not pending
                and not version_updates and not workflow_updates
            ):
                print("bootstrap snapshot matches upstream package and shared config")
                return 0
            if current != package_digest:
                print(f"bootstrap package differs: installed={current or 'missing'} upstream={package_digest}")
            if old_snapshot.get("config_sources", {}) != config_versions:
                print("shared config contents differ")
            if drift:
                print("locally modified or missing: " + ", ".join(drift))
            if version_updates:
                print("Rust version differs from the shared build toolchain: " + ", ".join(version_updates))
            if workflow_updates:
                print("GitHub CI workflow ref must use @main: " + ", ".join(workflow_updates))
            if bootstrap_config_update is not None:
                print("deprecated bootstrap profiles need cleanup")
            if obsolete:
                print("obsolete files need cleanup: " + ", ".join(str(path.relative_to(project)) for path in obsolete))
            migrations.describe(plan, pending, preview=False)
            return 1

        locally_modified = []
        for entry, _ in planned_sources:
            target = entry["target"]
            old = plan.read(target)
            data = managed[target]
            if old is not None:
                if (
                    digest(old.data) == digest(data)
                    and executable_mode_matches(bool(old.mode & stat.S_IXUSR), entry["executable"])
                ):
                    continue
                locally_modified.append(target)
            plan.write(target, File(data, 0o755 if entry["executable"] else 0o644))
        if locally_modified:
            print(
                "warning: overwriting local changes to remote-managed files: " + ", ".join(locally_modified),
                file=sys.stderr,
            )
        for path in obsolete:
            target = path.relative_to(project).as_posix()
            if target in migration_changes and migration_changes[target] is not None:
                raise ValueError(f"{target} is both migrated and retired by the manifest")
            plan.write(target, None)
        if bootstrap_config_update is not None:
            target = ".infra/bootstrap-update.toml"
            config = plan.read(target)
            plan.write(target, File(bootstrap_config_update.encode("utf-8"), config.mode))

        installed_revision = old_snapshot.get("source_revision", "unknown") if args.configs_only else source_revision
        installed_digest = old_snapshot.get("package_sha256") if args.configs_only else package_digest
        snapshot = {
            "schema": 1, "source_repository": "https://github.com/qubit-ltd/rs-infra-tools.git",
            "source_revision": installed_revision, "package_sha256": installed_digest,
            "config_sources": config_versions, "files": package_files,
        }
        snapshot_data = (json.dumps(snapshot, indent=2, sort_keys=True) + "\n").encode("utf-8")
        old = plan.read(SNAPSHOT.as_posix())
        if old is None or digest(old.data) != digest(snapshot_data) or old.mode & stat.S_IXUSR:
            plan.write(SNAPSHOT.as_posix(), File(snapshot_data, 0o644))
        if not args.configs_only:
            migrations.checkpoint(plan, sources)

        if not plan.changes:
            print("bootstrap files are already up to date")
        else:
            print(f"rs-infra-tools {source_revision} will update {len(plan.changes)} paths:")
            for target, file in plan.changes.items():
                print(f"  {'remove ' if file is None else ''}{target}")
            migrations.describe(plan, pending, preview=args.dry_run, changes=migration_changes)
            if args.dry_run:
                return 0
            plan.apply()
            print("bootstrap files updated")
        install_analyzer_for_legacy_bootstrap(project, package, package_files, args)
        return 0


def retain_managed_files(manifest: dict, snapshot: dict, config_files: dict) -> dict:
    package_targets = {entry["target"] for entry in manifest["files"]}
    for profile_entries in manifest.get("profiles", {}).values():
        package_targets.update(entry["target"] for entry in profile_entries)
    config_prefixes = tuple(f".infra/{source['directory']}/" for source in manifest.get("config_sources", []))
    retired = set(manifest.get("retired_targets", [])) | set(manifest.get("removed_targets", []))
    retained = {
        target: record for target, record in snapshot.get("files", {}).items()
        if target not in retired
        and not target.startswith(".infra/dependency/policy/baselines/")
        and (target in package_targets or not target.startswith(config_prefixes))
    }
    return retained | config_files


if __name__ == "__main__":
    raise SystemExit(main())
