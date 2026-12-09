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


def prepare(project, checkout_script, bash_executable):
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
        configured_repositories = {}
        for path, entry in configured.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("git"), str):
                raise ValueError(f"invalid path dependency configuration for {path}")
            branch = entry.get("branch")
            if branch is not None:
                if not isinstance(branch, str) or not branch.strip():
                    raise ValueError(f"branch for path dependency {path} must be a non-empty Git branch")
                checked = subprocess.run(
                    ["git", "check-ref-format", "--branch", branch],
                    capture_output=True,
                    text=True,
                )
                if checked.returncode != 0:
                    raise ValueError(f"invalid Git branch {branch!r} for path dependency {path}")
            configured_repositories[(directory / path).resolve()] = (entry["git"], branch)
        repositories = repositories | configured_repositories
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

                checkout, url, branch = repository_for(root, target, repositories)
                if dependency_manifest.is_file() and branch is not None:
                    validate_existing_branch_checkout(checkout, url, branch)
                elif not dependency_manifest.is_file():
                    destination = os.path.relpath(checkout, project).replace(os.sep, "/")
                    package_relative = target.relative_to(checkout).as_posix()
                    arguments = ["--checkout-default", destination, url, package_relative]
                    if branch is not None:
                        arguments = ["--checkout-branch", destination, url, branch, package_relative]
                    subprocess.run(
                        [bash_executable, str(checkout_script), *arguments],
                        check=True,
                    )
                    if not dependency_manifest.is_file():
                        raise ValueError(f"{dependency_manifest} is missing in checkout {checkout}")
                    if branch is not None:
                        checkout = checkout.resolve()
                        actual_branch = subprocess.run(
                            ["git", "-C", str(checkout), "branch", "--show-current"],
                            capture_output=True,
                            text=True,
                            check=True,
                        ).stdout.strip()
                        actual_revision = subprocess.run(
                            ["git", "-C", str(checkout), "rev-parse", "HEAD"],
                            capture_output=True,
                            text=True,
                            check=True,
                        ).stdout.strip()
                        if actual_branch != branch:
                            raise ValueError(f"checkout for {target} is on branch {actual_branch!r}; expected {branch!r}")
                        package_directory = target.resolve()
                        if not (package_directory / "Cargo.toml").is_file():
                            raise ValueError(f"package manifest is missing from canonical path {package_directory}")
                        print(f"Prepared Cargo path dependency branch={branch} commit={actual_revision} package={package_directory}")
                checkout_manifest = checkout / "Cargo.toml"
                if checkout_manifest.is_file():
                    pending.append((checkout, checkout_manifest, repositories))
                pending.append((checkout, dependency_manifest, repositories))


def repository_for(root, target, repositories):
    for candidate in (target, *target.parents):
        if candidate in repositories:
            url, branch = repositories[candidate]
            return candidate, url, branch
    relative = Path(os.path.relpath(target, root))
    candidate = root
    for part in relative.parts:
        candidate = (candidate / part).resolve()
        if re.fullmatch(r"rs-[A-Za-z0-9_-]+", part):
            return candidate, f"https://github.com/qubit-ltd/{part}.git", None
    if (target / "Cargo.toml").is_file():
        return target, "", None
    raise ValueError(f"cannot infer the repository for {target}; set workspace.metadata.rs-infra.path-dependencies")


def validate_existing_branch_checkout(checkout, expected_url, branch):
    actual_url = git_output(checkout, "remote", "get-url", "origin")
    if canonical_repository_url(actual_url) != canonical_repository_url(expected_url):
        raise ValueError(f"existing checkout origin mismatch: actual {actual_url}; expected {expected_url}")

    actual_branch = git_output(checkout, "branch", "--show-current")
    revision = git_output(checkout, "rev-parse", "--verify", "HEAD^{commit}")
    branch_ref = f"refs/remotes/origin/{branch}"
    if not git_succeeds(checkout, "show-ref", "--verify", "--quiet", branch_ref):
        raise ValueError(f"cannot verify existing checkout against configured branch ref {branch_ref}")
    if actual_branch and actual_branch != branch:
        branch_tip = git_output(checkout, "rev-parse", "--verify", f"{branch_ref}^{{commit}}")
        if revision == branch_tip:
            return
        raise ValueError(f"existing checkout is on branch {actual_branch!r}; expected {branch!r}")
    if not git_succeeds(checkout, "merge-base", "--is-ancestor", revision, branch_ref):
        raise ValueError(f"existing checkout commit {revision} is not contained in configured branch ref {branch_ref}")


def git_output(checkout, *arguments):
    result = subprocess.run(
        ["git", "-C", str(checkout), *arguments],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ValueError(f"git {' '.join(arguments)} failed for {checkout}: {result.stderr.strip()}")
    return result.stdout.strip()


def git_succeeds(checkout, *arguments):
    return subprocess.run(
        ["git", "-C", str(checkout), *arguments],
        capture_output=True,
        text=True,
    ).returncode == 0


def canonical_repository_url(url):
    if url.startswith("git@") and ":" in url:
        host, path = url[4:].split(":", 1)
        url = f"{host}/{path}"
    elif "://" in url:
        url = url.split("://", 1)[1]
        if url.startswith("git@"):
            url = url[4:]
    url = url.rstrip("/")
    return url[:-4] if url.endswith(".git") else url


if __name__ == "__main__":
    try:
        prepare(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), sys.argv[3])
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        sys.exit(f"error: preparing Cargo path dependencies: {error}")
