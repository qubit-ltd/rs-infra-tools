"""Materialize missing Cargo path dependencies before Cargo resolves them."""

import glob
import json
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


def prepare(project, checkout_script, bash_executable, check_locked=False):
    snapshot = load_snapshot(project)
    if check_locked:
        with (project / "Cargo.toml").open("rb") as stream:
            manifest = tomllib.load(stream)
        enabled = manifest.get("workspace", {}).get("metadata", {}).get("rs-infra", {}).get(
            "verify-path-dependency-branches", False
        )
        if not enabled and snapshot is None:
            return 3
        verify_branch_dependencies(project, snapshot)
        return 0

    trust_existing = os.environ.get("RS_INFRA_TRUST_EXISTING_PATH_DEPENDENCIES") == "1"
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
            snapshot_entry = snapshot.get((directory / path).resolve()) if snapshot is not None else None
            configured_repositories[(directory / path).resolve()] = (entry["git"], branch, snapshot_entry)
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

                checkout, url, branch, snapshot_entry = repository_for(root, target, repositories)
                if snapshot_entry is not None:
                    sha = snapshot_entry["sha"]
                    if dependency_manifest.is_file():
                        verify_snapshot_checkout(checkout, url, target, sha)
                    else:
                        destination = os.path.relpath(checkout, project).replace(os.sep, "/")
                        package_relative = target.relative_to(checkout).as_posix()
                        subprocess.run(
                            [bash_executable, str(checkout_script), "--checkout-default", destination,
                             url, package_relative, sha], check=True,
                        )
                        verify_snapshot_checkout(checkout, url, target, sha)
                    checkout_manifest = checkout / "Cargo.toml"
                    if checkout_manifest.is_file():
                        pending.append((checkout, checkout_manifest, repositories))
                    pending.append((checkout, dependency_manifest, repositories))
                    continue
                if dependency_manifest.is_file() and branch is not None:
                    if not trust_existing:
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
            url, branch, *snapshot = repositories[candidate]
            return candidate, url, branch, snapshot[0] if snapshot else None
    relative = Path(os.path.relpath(target, root))
    candidate = root
    for part in relative.parts:
        candidate = (candidate / part).resolve()
        if re.fullmatch(r"rs-[A-Za-z0-9_-]+", part):
            return candidate, f"https://github.com/qubit-ltd/{part}.git", None, None
    if (target / "Cargo.toml").is_file():
        return target, "", None, None
    raise ValueError(f"cannot infer the repository for {target}; set workspace.metadata.rs-infra.path-dependencies")


def validate_existing_branch_checkout(checkout, expected_url, branch):
    actual_url = git_output(checkout, "remote", "get-url", "origin")
    if canonical_repository_url(actual_url) != canonical_repository_url(expected_url):
        raise ValueError(f"existing checkout origin mismatch: actual {actual_url}; expected {expected_url}")

    actual_branch = git_output(checkout, "branch", "--show-current")
    status = git_output(checkout, "status", "--porcelain", "--untracked-files=all")
    if not status:
        fetch = subprocess.run(
            ["git", "-C", str(checkout), "fetch", "origin",
             f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
            capture_output=True, text=True,
        )
        if fetch.returncode != 0:
            raise ValueError(f"cannot refresh configured branch {branch!r} for {checkout}: {fetch.stderr.strip()}")
    revision = git_output(checkout, "rev-parse", "--verify", "HEAD^{commit}")
    branch_ref = f"refs/remotes/origin/{branch}"
    if not git_succeeds(checkout, "show-ref", "--verify", "--quiet", branch_ref):
        raise ValueError(f"cannot verify existing checkout against configured branch ref {branch_ref}")
    branch_tip = git_output(checkout, "rev-parse", "--verify", f"{branch_ref}^{{commit}}")
    if actual_branch and actual_branch != branch:
        if revision == branch_tip:
            return
        raise ValueError(f"existing checkout is on branch {actual_branch!r}; expected {branch!r}")
    if revision != branch_tip and not status and actual_branch == branch:
        if git_succeeds(checkout, "merge-base", "--is-ancestor", revision, branch_ref):
            merge = subprocess.run(
                ["git", "-C", str(checkout), "merge", "--ff-only", branch_ref],
                capture_output=True, text=True,
            )
            if merge.returncode != 0:
                raise ValueError(f"cannot fast-forward checkout {checkout} to {branch}: {merge.stderr.strip()}")
            return
    if not git_succeeds(checkout, "merge-base", "--is-ancestor", revision, branch_ref):
        raise ValueError(f"existing checkout commit {revision} is not contained in configured branch ref {branch_ref}")


def load_snapshot(project):
    raw = os.environ.get("RS_INFRA_PATH_DEPENDENCY_SNAPSHOT")
    if raw is None:
        return None
    try:
        entries = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError(f"invalid path dependency snapshot JSON: {error}") from error
    if not isinstance(entries, list):
        raise ValueError("path dependency snapshot must be a JSON array")
    result = {}
    manifest_path = project / "Cargo.toml"
    with manifest_path.open("rb") as stream:
        manifest = tomllib.load(stream)
    directory = manifest_path.parent
    declared = manifest.get("workspace", {}).get("metadata", {}).get("rs-infra", {}).get("path-dependencies", {})
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"path", "url", "branch", "sha"}:
            raise ValueError("each path dependency snapshot entry must contain exactly path, url, branch, and sha")
        path, url, branch, sha = (entry[key] for key in ("path", "url", "branch", "sha"))
        if not all(isinstance(value, str) and value for value in (path, url, branch, sha)):
            raise ValueError("snapshot path, url, branch, and sha must be non-empty strings")
        if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            raise ValueError(f"invalid snapshot SHA for {path}: expected 40 hexadecimal characters")
        resolved = (directory / path).resolve()
        if resolved in result:
            raise ValueError(f"duplicate path dependency snapshot entry: {path}")
        declaration = declared.get(path)
        if not isinstance(declaration, dict):
            raise ValueError(f"snapshot path {path!r} is not declared by the calling manifest")
        if canonical_repository_url(url) != canonical_repository_url(declaration.get("git", "")):
            raise ValueError(f"snapshot source mismatch for {path}")
        if declaration.get("branch") != branch:
            raise ValueError(f"snapshot branch mismatch for {path}")
        result[resolved] = {"path": path, "url": url, "branch": branch, "sha": sha.lower()}
    missing = set(declared) - {entry["path"] for entry in result.values()}
    if missing:
        raise ValueError(f"snapshot is missing declared path dependencies: {', '.join(sorted(missing))}")
    return result


def verify_snapshot_checkout(checkout, expected_url, package, sha):
    if not checkout.is_dir():
        raise ValueError(f"snapshot checkout is missing: {checkout}")
    actual_root = git_output(checkout, "rev-parse", "--show-toplevel")
    if Path(actual_root).resolve() != checkout.resolve():
        raise ValueError(f"snapshot path {checkout} is not the repository root")
    actual_url = git_output(checkout, "remote", "get-url", "origin")
    if canonical_repository_url(actual_url) != canonical_repository_url(expected_url):
        raise ValueError(f"snapshot origin mismatch at {checkout}: actual {actual_url}; expected {expected_url}")
    actual_sha = git_output(checkout, "rev-parse", "--verify", "HEAD^{commit}").lower()
    if actual_sha != sha:
        raise ValueError(f"snapshot HEAD mismatch at {checkout}: actual {actual_sha}; expected {sha}")
    status = git_output(checkout, "status", "--porcelain", "--untracked-files=all")
    if status:
        raise ValueError(f"snapshot checkout is dirty at {checkout}:\n{status}")
    package_root = package.resolve()
    checkout_root = checkout.resolve()
    if not package_root.is_relative_to(checkout_root) or not (package_root / "Cargo.toml").is_file():
        raise ValueError(f"snapshot package manifest is missing: {package / 'Cargo.toml'}")
    print(f"Verified Cargo path dependency package={package_root} expected_sha={sha} actual_head={actual_sha}")


def verify_branch_dependencies(project, snapshot=None):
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
            if not isinstance(branch, str) or not branch.strip():
                raise ValueError(f"branch for path dependency {path} must be a non-empty Git branch")
            checked = subprocess.run(["git", "check-ref-format", "--branch", branch], capture_output=True, text=True)
            if checked.returncode != 0:
                raise ValueError(f"invalid Git branch {branch!r} for path dependency {path}")
            snapshot_entry = snapshot.get((directory / path).resolve()) if snapshot is not None else None
            configured_repositories[(directory / path).resolve()] = (entry["git"], branch, snapshot_entry)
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
                if target.is_relative_to(root):
                    pending.append((root, target / "Cargo.toml", repositories))
                    continue
                checkout, url, branch, snapshot_entry = repository_for(root, target, repositories)
                if snapshot_entry is not None:
                    verify_snapshot_checkout(checkout, url, target, snapshot_entry["sha"])
                    if (checkout / "Cargo.toml").is_file():
                        pending.append((checkout, checkout / "Cargo.toml", repositories))
                    pending.append((checkout, target / "Cargo.toml", repositories))
                    continue
                if branch is None:
                    continue
                if not (target / "Cargo.toml").is_file():
                    raise ValueError(f"path dependency checkout or package is missing: {target}")
                verify_branch_checkout(checkout, url, branch)
                if (checkout / "Cargo.toml").is_file():
                    pending.append((checkout, checkout / "Cargo.toml", repositories))
                pending.append((checkout, target / "Cargo.toml", repositories))


def verify_branch_checkout(checkout, expected_url, branch):
    if not checkout.is_dir():
        raise ValueError(f"path dependency checkout is missing: {checkout}")
    actual_root = git_output(checkout, "rev-parse", "--show-toplevel")
    if Path(actual_root).resolve() != checkout.resolve():
        raise ValueError(f"path dependency {checkout} is not the repository root (Git root: {actual_root})")
    actual_url = git_output(checkout, "remote", "get-url", "origin")
    if canonical_repository_url(actual_url) != canonical_repository_url(expected_url):
        raise ValueError(f"path dependency origin mismatch at {checkout}: actual {actual_url}; expected {expected_url}")
    query = subprocess.run(
        ["git", "ls-remote", "--heads", expected_url, f"refs/heads/{branch}"],
        capture_output=True, text=True,
    )
    if query.returncode != 0:
        raise ValueError(f"cannot query remote branch {branch!r} at {expected_url}: {query.stderr.strip()}")
    rows = [line.split() for line in query.stdout.splitlines() if line.strip()]
    if len(rows) != 1 or len(rows[0]) != 2 or rows[0][1] != f"refs/heads/{branch}" or not re.fullmatch(r"[0-9a-fA-F]{40}", rows[0][0]):
        raise ValueError(f"remote branch {branch!r} is missing or has an invalid head at {expected_url}")
    expected_revision = rows[0][0].lower()
    actual_revision = git_output(checkout, "rev-parse", "--verify", "HEAD^{commit}")
    if actual_revision.lower() != expected_revision:
        raise ValueError(f"path dependency HEAD mismatch at {checkout}: actual {actual_revision}; remote branch {branch} is {expected_revision}")
    status = git_output(checkout, "status", "--porcelain", "--untracked-files=all")
    if status:
        raise ValueError(f"path dependency checkout is dirty at {checkout}:\n{status}")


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
        status = prepare(
            Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), sys.argv[3],
            check_locked="--check-locked" in sys.argv[4:],
        )
        if status:
            sys.exit(status)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        sys.exit(f"error: preparing Cargo path dependencies: {error}")
