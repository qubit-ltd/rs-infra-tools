import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class CargoPathDependenciesTests(unittest.TestCase):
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
            (checkout / "derive/Cargo.toml").write_text("# local change\n")
            table = project / ".infra/ci/local-path-dependencies.tsv"
            table.parent.mkdir(parents=True)
            table.write_text(f"../rs-dependency\t{remote.as_uri()}\t{'0' * 40}\n")
            result = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((checkout / "derive/Cargo.toml").read_text(), "# local change\n")

    def git(self, directory, *arguments):
        return subprocess.check_output(["git", "-C", directory, *arguments], text=True).strip()


if __name__ == "__main__":
    unittest.main()
