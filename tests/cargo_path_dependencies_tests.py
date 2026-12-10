import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class CargoPathDependenciesTests(unittest.TestCase):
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

    def git(self, directory, *arguments):
        return subprocess.check_output(["git", "-C", directory, *arguments], text=True).strip()


if __name__ == "__main__":
    unittest.main()
