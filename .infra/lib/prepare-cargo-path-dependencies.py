"""Materialize missing Cargo path dependencies before Cargo resolves them."""

import glob
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib


DEPENDENCY_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")


def dependency_tables(manifest):
    for scope in (manifest, manifest.get("workspace", {}), *manifest.get("target", {}).values()):
        for name in DEPENDENCY_TABLES:
            yield scope.get(name, {})
    yield from manifest.get("patch", {}).values()
    yield manifest.get("replace", {})


def prepare(project, checkout_script):
    pending = [(project, project / "Cargo.toml", {})]
    visited = set()
    while pending:
        root, manifest_path, repositories = pending.pop()
        manifest_path = manifest_path.resolve()
        if manifest_path in visited:
            continue
        visited.add(manifest_path)
        with manifest_path.open("rb") as stream:
            manifest = tomllib.load(stream)

        directory = manifest_path.parent
        workspace = manifest.get("workspace", {})
        configured = workspace.get("metadata", {}).get("rs-infra", {}).get("path-dependencies", {})
        repositories = repositories | {
            (directory / path).resolve(): entry["git"] for path, entry in configured.items()
        }
        excluded = {
            Path(match).resolve()
            for pattern in workspace.get("exclude", [])
            for match in glob.glob(str(directory / pattern))
        }
        for pattern in workspace.get("members", []):
            for match in glob.glob(str(directory / pattern)):
                member = Path(match).resolve()
                if member not in excluded:
                    pending.append((root, member / "Cargo.toml", repositories))

        for table in dependency_tables(manifest):
            for entry in table.values():
                if not isinstance(entry, dict) or "path" not in entry:
                    continue
                target = (directory / entry["path"]).resolve()
                dependency_manifest = target / "Cargo.toml"
                if target.is_relative_to(root):
                    pending.append((root, dependency_manifest, repositories))
                    continue

                checkout, url = repository_for(root, target, repositories)
                if not dependency_manifest.is_file():
                    destination = os.path.relpath(checkout, project).replace(os.sep, "/")
                    subprocess.run(
                        ["bash", str(checkout_script), "--checkout-default", destination, url],
                        check=True,
                    )
                    if not dependency_manifest.is_file():
                        raise ValueError(f"{dependency_manifest} is missing in checkout {checkout}")
                checkout_manifest = checkout / "Cargo.toml"
                if checkout_manifest.is_file():
                    pending.append((checkout, checkout_manifest, repositories))
                pending.append((checkout, dependency_manifest, repositories))


def repository_for(root, target, repositories):
    for candidate in (target, *target.parents):
        if candidate in repositories:
            return candidate, repositories[candidate]
    relative = Path(os.path.relpath(target, root))
    candidate = root
    for part in relative.parts:
        candidate = (candidate / part).resolve()
        if re.fullmatch(r"rs-[A-Za-z0-9_-]+", part):
            return candidate, f"https://github.com/qubit-ltd/{part}.git"
    if (target / "Cargo.toml").is_file():
        return target, ""
    raise ValueError(f"cannot infer the repository for {target}; set workspace.metadata.rs-infra.path-dependencies")


if __name__ == "__main__":
    try:
        prepare(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        sys.exit(f"error: preparing Cargo path dependencies: {error}")
