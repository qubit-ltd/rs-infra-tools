import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class CargoPathDependenciesTests(unittest.TestCase):
    def test_snapshot_prepares_and_checks_fixed_sha_after_branch_advances(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            source = root / "source"
            source.mkdir()
            package = source / "pkg"
            package.mkdir()
            manifest = package / "Cargo.toml"
            manifest.write_text("[package]\nname='fixture'\nversion='0.1.0'\n")
            self.git(source, "init", "-b", "development")
            self.git(source, "add", ".")
            self.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "first")
            pinned = self.git(source, "rev-parse", "HEAD")
            bare = root / "remote.git"
            subprocess.run(["git", "clone", "--bare", str(source), str(bare)], check=True, capture_output=True, text=True)
            manifest.write_text("[package]\nname='fixture'\nversion='0.1.0'\n# second\n")
            self.git(source, "add", ".")
            self.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "second")
            advanced = self.git(source, "rev-parse", "HEAD")
            self.git(source, "push", str(bare), "development")
            self.assertEqual(self.git(bare, "symbolic-ref", "HEAD"), "refs/heads/development")
            self.assertEqual(self.git(bare, "rev-parse", "HEAD"), advanced)
            self.assertEqual(self.git(bare, "rev-parse", "refs/heads/development"), advanced)
            declaration = f'git = "{bare.as_uri()}"\nbranch = "development"\n'
            (project / "Cargo.toml").write_text(
                '[workspace]\nmembers=[]\n\n[dependencies]\nfixture={path="../dependency/pkg"}\n\n'
                '[workspace.metadata.rs-infra.path-dependencies."../dependency"]\n' + declaration
            )
            snapshot = json.dumps([{"path": "../dependency", "url": bare.as_uri(), "branch": "development", "sha": pinned}])
            env = dict(os.environ, RS_INFRA_PROJECT_ROOT=str(project), RS_INFRA_NETWORK_MAX_ATTEMPTS="1",
                       RS_INFRA_PATH_DEPENDENCY_SNAPSHOT=snapshot)
            command = ["bash", str(ROOT / ".infra/lib/prepare-local-path-dependencies.sh")]
            prepared = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            checkout = root / "dependency"
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), pinned)
            self.assertEqual(self.git(checkout, "branch", "--show-current"), "")
            self.assertEqual(self.git(checkout, "status", "--porcelain", "--untracked-files=all"), "")
            self.assertTrue((checkout / "pkg/Cargo.toml").is_file())
            output = prepared.stdout + prepared.stderr
            self.assertIn(f"expected_sha={pinned}", output)
            self.assertIn(f"actual_head={pinned}", output)
            reused = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(reused.returncode, 0, reused.stderr)
            self.assertIn(f"actual_head={pinned}", reused.stdout + reused.stderr)

            self.git(checkout, "fetch", "origin", "development")
            self.git(checkout, "checkout", "--detach", advanced)
            wrong_head = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertNotEqual(wrong_head.returncode, 0)
            self.assertIn("HEAD mismatch", wrong_head.stderr)
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), advanced)
            self.git(checkout, "checkout", "--detach", pinned)
            package_manifest = checkout / "pkg/Cargo.toml"
            package_manifest.write_text(package_manifest.read_text() + "# dirty\n")
            dirty = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertNotEqual(dirty.returncode, 0)
            self.assertIn("dirty", dirty.stderr)
            self.assertIn("# dirty", package_manifest.read_text())
            package_manifest.write_text("[package]\nname='fixture'\nversion='0.1.0'\n")
            self.assertEqual(self.git(checkout, "status", "--porcelain", "--untracked-files=all"), "")
            checked = subprocess.run([*command, "--check-locked"], env=env, capture_output=True, text=True)
            self.assertEqual(checked.returncode, 0, checked.stderr)

            duplicate = dict(env, RS_INFRA_PATH_DEPENDENCY_SNAPSHOT=json.dumps([
                {"path": "../dependency", "url": bare.as_uri(), "branch": "development", "sha": pinned},
                {"path": "../dependency", "url": bare.as_uri(), "branch": "development", "sha": pinned},
            ]))
            rejected = subprocess.run(command, env=duplicate, capture_output=True, text=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("duplicate", rejected.stderr)
            omitted = dict(env, RS_INFRA_PATH_DEPENDENCY_SNAPSHOT="[]")
            rejected = subprocess.run(command, env=omitted, capture_output=True, text=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("missing declared", rejected.stderr)

    def test_checkout_default_rejects_invalid_explicit_sha(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, RS_INFRA_PROJECT_ROOT=directory,
                       RS_INFRA_SHARED_ROOT=str(ROOT), RS_INFRA_NETWORK_MAX_ATTEMPTS="1")
            result = subprocess.run(
                ["bash", str(ROOT / ".infra/lib/prepare-local-path-dependencies.sh"),
                 "--checkout-default", "../dependency", "https://example.invalid/dependency.git", "pkg", "bad"],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("invalid explicit dependency SHA", result.stderr)

    def test_snapshot_rejects_source_branch_and_sha_mismatches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            (project / "Cargo.toml").write_text(
                '[workspace]\nmembers=[]\n[workspace.metadata.rs-infra.path-dependencies."../dependency"]\n'
                'git="https://example.invalid/dependency.git"\nbranch="development"\n'
            )
            command = ["python3", str(ROOT / ".infra/lib/prepare-cargo-path-dependencies.py"),
                       str(project), str(ROOT / ".infra/lib/prepare-local-path-dependencies.sh"), "bash"]
            for entry, expected in [
                ({"path": "../dependency", "url": "https://other.invalid/repo.git", "branch": "development", "sha": "a" * 40}, "source mismatch"),
                ({"path": "../dependency", "url": "https://example.invalid/dependency.git", "branch": "main", "sha": "a" * 40}, "branch mismatch"),
                ({"path": "../dependency", "url": "https://example.invalid/dependency.git", "branch": "development", "sha": "bad"}, "invalid snapshot SHA"),
            ]:
                env = dict(os.environ, RS_INFRA_PATH_DEPENDENCY_SNAPSHOT=json.dumps([entry]))
                result = subprocess.run(command, env=env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)

    def test_opt_in_branch_check_tracks_remote_head_without_touching_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            source = root / "source"
            source.mkdir()
            package = source / "pkg"
            package.mkdir()
            (package / "Cargo.toml").write_text("[package]\nname='fixture'\nversion='0.1.0'\n")
            self.git(source, "init", "-b", "development")
            self.git(source, "add", ".")
            self.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "first")
            bare = root / "remote.git"
            subprocess.run(["git", "clone", "--bare", str(source), str(bare)], check=True, capture_output=True, text=True)
            (project / "Cargo.toml").write_text(f'''[workspace]\nmembers = []\n\n[dependencies]\nfixture = {{ path = "../dependency/pkg" }}\n\n[workspace.metadata.rs-infra]\nverify-path-dependency-branches = true\n\n[workspace.metadata.rs-infra.path-dependencies."../dependency"]\ngit = "{bare.as_uri()}"\nbranch = "development"\n''')
            env = dict(os.environ, RS_INFRA_PROJECT_ROOT=str(project), RS_INFRA_NETWORK_MAX_ATTEMPTS="1")
            command = ["bash", str(ROOT / ".infra/lib/prepare-local-path-dependencies.sh")]
            result = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            checkout = root / "dependency"
            check = subprocess.run([*command, "--check-locked"], env=env, capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, check.stderr)

            sentinel = project / "target/locked-check-sentinel"
            sentinel.parent.mkdir(parents=True)
            sentinel.write_bytes(b"preserve me\x00")
            (package / "Cargo.toml").write_text("[package]\nname='fixture'\nversion='0.1.0'\n# second\n")
            self.git(source, "add", ".")
            self.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "second")
            self.git(source, "push", str(bare), "development")
            advanced = self.git(bare, "rev-parse", "refs/heads/development")

            stale = subprocess.run([*command, "--check-locked"], env=env, capture_output=True, text=True)
            self.assertNotEqual(stale.returncode, 0)
            self.assertIn(advanced, stale.stderr)
            self.assertEqual(sentinel.read_bytes(), b"preserve me\x00")

            refreshed = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(refreshed.returncode, 0, refreshed.stderr)
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), advanced)
            passed = subprocess.run([*command, "--check-locked"], env=env, capture_output=True, text=True)
            self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_opt_in_branch_check_fails_when_remote_query_is_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            checkout = root / "dependency"
            checkout.mkdir()
            package = checkout / "pkg"
            package.mkdir()
            (package / "Cargo.toml").write_text("[package]\nname='fixture'\nversion='0.1.0'\n")
            self.git(checkout, "init", "-b", "development")
            self.git(checkout, "remote", "add", "origin", (root / "unavailable.git").as_uri())
            self.git(checkout, "add", ".")
            self.git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "first")
            (project / "Cargo.toml").write_text(f'''[workspace]\nmembers = []\n\n[dependencies]\nfixture = {{ path = "../dependency/pkg" }}\n\n[workspace.metadata.rs-infra]\nverify-path-dependency-branches = true\n\n[workspace.metadata.rs-infra.path-dependencies."../dependency"]\ngit = "{(root / 'unavailable.git').as_uri()}"\nbranch = "development"\n''')
            env = dict(os.environ, RS_INFRA_PROJECT_ROOT=str(project), RS_INFRA_NETWORK_MAX_ATTEMPTS="1")
            command = ["bash", str(ROOT / ".infra/lib/prepare-local-path-dependencies.sh"), "--check-locked"]
            result = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("cannot query remote branch", result.stderr)

    def test_prepares_missing_workspace_once_and_reuses_local_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "rs-project"
            project.mkdir()
            remote = root / "source"
            remote.mkdir()
            for name in ("", "derive"):
                crate = remote / name
                crate.mkdir(exist_ok=True)
                (crate / "Cargo.toml").write_text("[package]\nname = 'fixture'\n")
            self.git(remote, "init", "-b", "development")
            self.git(remote, "add", ".")
            self.git(remote, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                     "commit", "-m", "first")
            (project / "Cargo.toml").write_text(f"""
[workspace.dependencies]
a = {{ path = "../rs-dependency" }}
b = {{ path = "../rs-dependency/derive" }}
[workspace.metadata.rs-infra.path-dependencies]
"../rs-dependency" = {{ git = "{remote.as_uri()}" }}
""")
            env = dict(os.environ, RS_INFRA_PROJECT_ROOT=str(project),
                       RS_INFRA_NETWORK_MAX_ATTEMPTS="1")
            command = ["bash", str(ROOT / ".infra/lib/prepare-local-path-dependencies.sh")]
            result = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            checkout = root / "rs-dependency"
            self.assertTrue((checkout / "derive/Cargo.toml").is_file())
            self.assertEqual(self.git(checkout, "branch", "--show-current"), "development")
            table = project / ".infra/ci/local-path-dependencies.tsv"
            table.parent.mkdir(parents=True)
            table.write_text(f"../rs-dependency\t{remote.as_uri()}\t{self.git(checkout, 'rev-parse', 'HEAD')}\n")
            locked = subprocess.run([*command, "--check-locked"], env=env, capture_output=True, text=True)
            self.assertEqual(locked.returncode, 0, locked.stderr)
            (checkout / "derive/Cargo.toml").write_text("# local change\n")
            table.write_text(f"../rs-dependency\t{remote.as_uri()}\t{'0' * 40}\n")
            result = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((checkout / "derive/Cargo.toml").read_text(), "# local change\n")

    def test_trust_existing_path_dependencies_skips_branch_validation_without_bypassing_locked_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()

            # Simulate an isolated snapshot without an origin remote and on a detached HEAD.
            snapshot = root / "dependency"
            package = snapshot / "pkg"
            package.mkdir(parents=True)
            (package / "Cargo.toml").write_text(
                '[package]\nname = "fixture"\nversion = "0.1.0"\n\n'
                '[dependencies]\nleaf = { path = "../../leaf" }\n'
            )
            self.git(snapshot, "init", "-b", "feature")
            self.git(snapshot, "add", ".")
            self.git(snapshot, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "snap")
            snapshot_head = self.git(snapshot, "rev-parse", "HEAD")
            self.git(snapshot, "checkout", "--detach", snapshot_head)

            leaf_source = root / "leaf-source"
            leaf_source.mkdir()
            (leaf_source / "Cargo.toml").write_text('[package]\nname = "leaf"\nversion = "0.1.0"\n')
            self.git(leaf_source, "init", "-b", "main")
            self.git(leaf_source, "add", ".")
            self.git(leaf_source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "leaf")

            (project / "Cargo.toml").write_text(
                "[workspace]\nmembers = []\n\n"
                '[dependencies]\nfixture = { path = "../dependency/pkg" }\n\n'
                "[workspace.metadata.rs-infra]\n"
                "verify-path-dependency-branches = true\n\n"
                '[workspace.metadata.rs-infra.path-dependencies."../dependency"]\n'
                f'git = "{(root / "unavailable.git").as_uri()}"\n'
                'branch = "development"\n\n'
                '[workspace.metadata.rs-infra.path-dependencies."../leaf"]\n'
                f'git = "{leaf_source.as_uri()}"\n'
                'branch = "main"\n'
            )

            base_env = dict(os.environ, RS_INFRA_PROJECT_ROOT=str(project), RS_INFRA_NETWORK_MAX_ATTEMPTS="1")
            command = ["bash", str(ROOT / ".infra/lib/prepare-local-path-dependencies.sh")]

            default_run = subprocess.run(command, env=base_env, capture_output=True, text=True)
            self.assertNotEqual(default_run.returncode, 0)
            self.assertIn("No such remote 'origin'", default_run.stderr)

            trusted_env = dict(base_env, RS_INFRA_TRUST_EXISTING_PATH_DEPENDENCIES="1")
            trusted_run = subprocess.run(command, env=trusted_env, capture_output=True, text=True)
            self.assertEqual(trusted_run.returncode, 0, trusted_run.stderr)
            self.assertEqual(self.git(snapshot, "rev-parse", "HEAD"), snapshot_head)
            self.assertEqual(self.git(snapshot, "remote"), "")
            self.assertTrue((root / "leaf/Cargo.toml").is_file())

            locked_run = subprocess.run([*command, "--check-locked"], env=trusted_env, capture_output=True, text=True)
            self.assertNotEqual(locked_run.returncode, 0)
            self.assertIn("No such remote 'origin'", locked_run.stderr)

    def git(self, directory, *arguments):
        return subprocess.check_output(["git", "-C", directory, *arguments], text=True).strip()


if __name__ == "__main__":
    unittest.main()
