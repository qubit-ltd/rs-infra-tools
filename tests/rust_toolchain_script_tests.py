from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "assets/project-bootstrap/files/.infra/bin/rust-toolchain.sh"


class RustToolchainScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.script = self.root / ".infra/bin/rust-toolchain.sh"
        self.script.parent.mkdir(parents=True)
        shutil.copy2(SOURCE, self.script)
        self.defaults = self.root / ".infra/tools/defaults.toml"
        self.defaults.parent.mkdir(parents=True)
        self.rustup = self.root / "bin/rustup"
        self.rustup.parent.mkdir()
        self.args_file = self.root / "rustup-args"
        self.rustup.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$@" > "$RUSTUP_ARGS_FILE"\n'
            'if [ "${RUSTUP_FAIL:-0}" = 1 ]; then exit 19; fi\n'
        )
        self.rustup.chmod(0o755)
        self.github_env = self.root / "github-env"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_script(self, *args: str, fail: bool = False) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.rustup.parent}:{env['PATH']}"
        env["RUSTUP_ARGS_FILE"] = str(self.args_file)
        env["GITHUB_ENV"] = str(self.github_env)
        if fail:
            env["RUSTUP_FAIL"] = "1"
        return subprocess.run(
            ["bash", str(self.script), *args],
            cwd=self.root,
            env=env,
            text=True,
            capture_output=True,
        )

    def test_default_field_installs_and_forwards_components_targets_and_github_env(self) -> None:
        self.defaults.write_text('build_toolchain = "1.100.1"\n')
        result = self.run_script("install", "--component", "clippy", "--component", "rustfmt", "--target", "wasm32-wasip1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.args_file.read_text().splitlines(),
            ["toolchain", "install", "1.100.1", "--profile", "minimal", "--component", "clippy", "--component", "rustfmt", "--target", "wasm32-wasip1"],
        )
        self.assertEqual(self.github_env.read_text(), "RUSTUP_TOOLCHAIN=1.100.1\n")

    def test_selected_field_is_read(self) -> None:
        self.defaults.write_text('build_toolchain = "1.100.1"\nnightly_toolchain = "nightly-2026-12-01"\n')
        result = self.run_script("install", "--field", "nightly_toolchain")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.args_file.read_text().splitlines()[2], "nightly-2026-12-01")

    def test_missing_repeated_and_invalid_fields_fail_without_environment_write(self) -> None:
        cases = [
            "clippy_toolchain = \"nightly\"\n",
            'build_toolchain = "1.100.1"\nbuild_toolchain = "1.99.0"\n',
            'build_toolchain = "bad toolchain"\n',
            'build_toolchain = ""\n',
        ]
        for contents in cases:
            with self.subTest(contents=contents):
                self.defaults.write_text(contents)
                self.github_env.write_text("existing=value\n")
                result = self.run_script("install")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("defaults.toml", result.stderr)
                self.assertIn("build_toolchain", result.stderr)
                self.assertEqual(self.github_env.read_text(), "existing=value\n")

    def test_missing_rustup_fails_without_changing_github_env(self) -> None:
        self.defaults.write_text('build_toolchain = "1.100.1"\n')
        self.github_env.write_text("existing=value\n")
        minimal_path = self.root / "minimal-path"
        minimal_path.mkdir()
        for helper in ("python3", "bash", "dirname"):
            executable = shutil.which(helper)
            self.assertIsNotNone(executable, f"required test helper unavailable: {helper}")
            (minimal_path / helper).symlink_to(executable)
        env = os.environ.copy()
        env["PATH"] = str(minimal_path)
        env["GITHUB_ENV"] = str(self.github_env)

        result = subprocess.run(
            ["bash", str(self.script), "install"],
            cwd=self.root,
            env=env,
            text=True,
            capture_output=True,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rustup is not available on PATH", result.stderr)
        self.assertEqual(self.github_env.read_text(), "existing=value\n")

    def test_rustup_failure_does_not_write_toolchain_to_github_env(self) -> None:
        self.defaults.write_text('build_toolchain = "1.100.1"\n')
        self.github_env.write_text("existing=value\n")
        result = self.run_script("install", fail=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.github_env.read_text(), "existing=value\n")

    def test_option_looking_component_value_is_rejected_without_environment_write(self) -> None:
        self.defaults.write_text('build_toolchain = "1.100.1"\n')
        result = self.run_script("install", "--component", "--bogus")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.github_env.exists())
        self.assertFalse(self.args_file.exists())

    def test_option_looking_target_value_is_rejected_without_environment_write(self) -> None:
        self.defaults.write_text('build_toolchain = "1.100.1"\n')
        result = self.run_script("install", "--target", "--bogus")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.github_env.exists())
        self.assertFalse(self.args_file.exists())

    def test_invalid_cli_is_rejected(self) -> None:
        self.defaults.write_text('build_toolchain = "1.100.1"\n')
        for args in [("upgrade",), ("install", "--unknown"), ("install", "--component", "")]:
            with self.subTest(args=args):
                self.assertNotEqual(self.run_script(*args).returncode, 0)


if __name__ == "__main__":
    unittest.main()
