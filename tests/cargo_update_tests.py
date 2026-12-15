from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "assets/project-bootstrap/files/.infra/bin/cargo-update.sh"


class CargoUpdateTests(unittest.TestCase):
    def test_real_cargo_detachment_is_skipped_without_color_for_each_setting(self) -> None:
        if shutil.which("cargo") is None:
            self.skipTest("Cargo is required for the real workspace-detachment fixture")

        for color in ("auto", "never", "always"):
            with self.subTest(color=color), tempfile.TemporaryDirectory() as directory:
                root = Path(directory) / "project"
                detached = root / "tests/fixtures/detached"
                detached_src = detached / "src"
                (root / ".infra/bin").mkdir(parents=True)
                (root / "src").mkdir()
                detached_src.mkdir(parents=True)
                (root / "Cargo.toml").write_text(
                    '[package]\nname = "root-crate"\nversion = "0.1.0"\nedition = "2024"\n'
                    '[workspace]\nresolver = "3"\n'
                )
                (root / "src/lib.rs").write_text("")
                (detached / "Cargo.toml").write_text(
                    '[package]\nname = "detached-fixture"\nversion = "0.1.0"\nedition = "2024"\n'
                )
                (detached_src / "lib.rs").write_text("")
                script = root / ".infra/bin/cargo-update.sh"
                script.write_bytes(SCRIPT.read_bytes())
                script.chmod(0o755)

                env = os.environ.copy()
                env.update(
                    CARGO_TERM_COLOR=color,
                    CARGO_TARGET_DIR=str(Path(directory) / "cargo-target"),
                )
                result = subprocess.run(
                    ["bash", str(script)], env=env, text=True, capture_output=True, timeout=60
                )

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Skipping Cargo manifest outside its workspace", result.stdout)
                self.assertNotIn("\x1b[", result.stdout + result.stderr)

    def test_real_cargo_bad_toml_with_detachment_phrase_stays_a_failure(self) -> None:
        if shutil.which("cargo") is None:
            self.skipTest("Cargo is required for the malformed-manifest fixture")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            malformed = root / "tests/fixtures/malformed"
            (root / ".infra/bin").mkdir(parents=True)
            (root / "src").mkdir()
            (malformed / "src").mkdir(parents=True)
            (root / "Cargo.toml").write_text(
                '[package]\nname = "root-crate"\nversion = "0.1.0"\nedition = "2024"\n'
                '[workspace]\nresolver = "3"\n'
            )
            (root / "src/lib.rs").write_text("")
            (malformed / "Cargo.toml").write_text(
                '[package]\nname = "malformed-fixture"\n'
                'version = ["current package believes it\'s in a workspace when it\'s not:"\n'
            )
            (malformed / "src/lib.rs").write_text("")
            script = root / ".infra/bin/cargo-update.sh"
            script.write_bytes(SCRIPT.read_bytes())
            script.chmod(0o755)
            env = os.environ.copy()
            env["CARGO_TARGET_DIR"] = str(Path(directory) / "cargo-target")

            result = subprocess.run(
                ["bash", str(script)], env=env, text=True, capture_output=True, timeout=60
            )

            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("current package believes it's in a workspace when it's not:", result.stderr)
            self.assertNotIn("Skipping Cargo manifest outside its workspace", result.stdout)

    def test_detachment_prompt_in_non_title_does_not_trigger_skip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            child = root / "tests/fixtures/child"
            bin_dir = Path(directory) / "bin"
            (root / ".infra/bin").mkdir(parents=True)
            (root / "src").mkdir()
            (child / "src").mkdir(parents=True)
            bin_dir.mkdir()
            (root / "Cargo.toml").write_text(
                '[package]\nname = "root-crate"\nversion = "0.1.0"\nedition = "2024"\n[workspace]\n'
            )
            (root / "src/lib.rs").write_text("")
            (child / "Cargo.toml").write_text(
                '[package]\nname = "child-crate"\nversion = "0.1.0"\nedition = "2024"\n'
            )
            (child / "src/lib.rs").write_text("")
            script = root / ".infra/bin/cargo-update.sh"
            script.write_bytes(SCRIPT.read_bytes())
            script.chmod(0o755)
            cargo = bin_dir / "cargo"
            cargo.write_text(
                '#!/usr/bin/env bash\n'
                'if [[ "$*" == *"child/Cargo.toml"* ]]; then\n'
                '  echo "error: failed to load child manifest" >&2\n'
                '  echo "  = help: current package believes it\'s in a workspace when it\'s not:" >&2\n'
                '  exit 37\n'
                'fi\n'
            )
            cargo.chmod(0o755)

            env = os.environ.copy()
            env.update(PATH=f"{bin_dir}:{env['PATH']}")
            result = subprocess.run(["bash", str(script)], env=env, text=True, capture_output=True)

            self.assertEqual(result.returncode, 37)
            self.assertIn("error: failed to load child manifest", result.stderr)
            self.assertIn("current package believes it's in a workspace when it's not:", result.stderr)
            self.assertNotIn("Skipping Cargo manifest outside its workspace", result.stdout)

    def test_skipping_detached_manifest_continues_in_controlled_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            detached = root / "tests/fixtures/detached"
            later = root / "tests/fixtures/later"
            bin_dir = Path(directory) / "bin"
            (root / ".infra/bin").mkdir(parents=True)
            (root / "src").mkdir()
            for path in (detached / "src", later / "src", bin_dir):
                path.mkdir(parents=True)
            (root / "Cargo.toml").write_text(
                '[package]\nname = "root-crate"\nversion = "0.1.0"\nedition = "2024"\n'
                '[workspace]\nresolver = "3"\n'
            )
            for crate, name in ((detached, "detached"), (later, "later")):
                (crate / "Cargo.toml").write_text(
                    f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2024"\n'
                )
                (crate / "src/lib.rs").write_text("")
            script = root / ".infra/bin/cargo-update.sh"
            script.write_bytes(SCRIPT.read_bytes())
            script.chmod(0o755)
            find = bin_dir / "find"
            find.write_text(
                '#!/usr/bin/env bash\n'
                'printf "%s\\0" "$PROJECT_ROOT/tests/fixtures/detached/Cargo.toml" '
                '"$PROJECT_ROOT/tests/fixtures/later/Cargo.toml"\n'
            )
            find.chmod(0o755)
            cargo = bin_dir / "cargo"
            cargo.write_text(
                '#!/usr/bin/env bash\n'
                'printf "%s\\n" "$*" >> "$CARGO_UPDATE_LOG"\n'
                'if [[ "$*" == *"detached/Cargo.toml"* ]]; then\n'
                '  echo "error: current package believes it\'s in a workspace when it\'s not:" >&2\n'
                '  exit 101\n'
                'fi\n'
            )
            cargo.chmod(0o755)
            log = Path(directory) / "cargo-update.log"
            env = os.environ.copy()
            env.update(PATH=f"{bin_dir}:{env['PATH']}", CARGO_UPDATE_LOG=str(log), PROJECT_ROOT=str(root))

            result = subprocess.run(["bash", str(script)], env=env, text=True, capture_output=True)

            self.assertEqual(result.returncode, 0, result.stderr)
            calls = log.read_text().splitlines()
            self.assertEqual(calls, [
                "update",
                f"update --manifest-path {detached / 'Cargo.toml'}",
                f"update --manifest-path {later / 'Cargo.toml'}",
            ])
            self.assertIn("Skipping Cargo manifest outside its workspace", result.stdout)

    def test_skips_fixture_packages_excluded_from_parent_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            script = root / ".infra/bin/cargo-update.sh"
            excluded_fixture = root / "tests/fixtures/excluded"
            later_fixture = root / "tests/fixtures/later/src"
            bin_dir = Path(directory) / "bin"
            for path in (script.parent, root / "src", excluded_fixture / "src", later_fixture, bin_dir):
                path.mkdir(parents=True)

            (root / "Cargo.toml").write_text(
                '[package]\nname = "root-crate"\nversion = "0.1.0"\nedition = "2024"\n'
                '[workspace]\n'
            )
            (root / "src/lib.rs").write_text("")
            (excluded_fixture / "Cargo.toml").write_text(
                '[package]\nname = "excluded-fixture"\nversion = "0.1.0"\nedition = "2024"\n'
            )
            (excluded_fixture / "src/lib.rs").write_text("")
            (later_fixture.parent / "Cargo.toml").write_text(
                '[package]\nname = "later-fixture"\nversion = "0.1.0"\nedition = "2024"\n[workspace]\n'
            )
            (later_fixture / "lib.rs").write_text("")

            script.write_bytes(SCRIPT.read_bytes())
            script.chmod(0o755)
            cargo = bin_dir / "cargo"
            cargo.write_text(
                '#!/usr/bin/env bash\n'
                'printf "%s\\n" "$*" >> "$CARGO_UPDATE_LOG"\n'
                'if [[ "$*" == *"excluded/Cargo.toml" ]]; then\n'
                '  echo "error: current package believes it\'s in a workspace when it\'s not" >&2\n'
                '  exit 101\n'
                'fi\n'
            )
            cargo.chmod(0o755)

            log = Path(directory) / "cargo-update.log"
            env = os.environ.copy()
            env.update(PATH=f"{bin_dir}:{env['PATH']}", CARGO_UPDATE_LOG=str(log))
            result = subprocess.run(["bash", str(script)], env=env, text=True, capture_output=True)

            self.assertEqual(result.returncode, 0, result.stderr)
            calls = log.read_text().splitlines()
            self.assertEqual(len(calls), 3, calls)
            self.assertTrue(any("excluded/Cargo.toml" in call for call in calls), calls)
            self.assertTrue(any("later/Cargo.toml" in call for call in calls), calls)
            self.assertIn("Skipping Cargo manifest outside its workspace", result.stdout)

    def test_does_not_skip_workspace_detachment_with_another_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            script = root / ".infra/bin/cargo-update.sh"
            excluded_fixture = root / "tests/fixtures/excluded"
            bin_dir = Path(directory) / "bin"
            for path in (script.parent, root / "src", excluded_fixture / "src", bin_dir):
                path.mkdir(parents=True)

            (root / "Cargo.toml").write_text(
                '[package]\nname = "root-crate"\nversion = "0.1.0"\nedition = "2024"\n'
                '[workspace]\n'
            )
            (root / "src/lib.rs").write_text("")
            (excluded_fixture / "Cargo.toml").write_text(
                '[package]\nname = "excluded-fixture"\nversion = "0.1.0"\nedition = "2024"\n'
            )
            (excluded_fixture / "src/lib.rs").write_text("")
            script.write_bytes(SCRIPT.read_bytes())
            script.chmod(0o755)
            cargo = bin_dir / "cargo"
            cargo.write_text(
                '#!/usr/bin/env bash\n'
                'if [[ "$*" == *"excluded/Cargo.toml" ]]; then\n'
                '  echo "error: current package believes it\'s in a workspace when it\'s not" >&2\n'
                '  echo "error: unrelated manifest failure" >&2\n'
                '  exit 101\n'
                'fi\n'
            )
            cargo.chmod(0o755)

            env = os.environ.copy()
            env.update(PATH=f"{bin_dir}:{env['PATH']}")
            result = subprocess.run(["bash", str(script)], env=env, text=True, capture_output=True)

            self.assertEqual(result.returncode, 101)
            self.assertIn("error: unrelated manifest failure", result.stderr)
            self.assertNotIn("Skipping Cargo manifest outside its workspace", result.stdout)

    def test_scans_fixtures_and_skips_manifests_without_targets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "project"
            script = root / ".infra/bin/cargo-update.sh"
            nested = root / "crates/nested"
            targetless_fixture = root / "tests/fixtures/sync-version-only"
            valid_fixture = root / "tests/fixtures/valid"
            bin_dir = Path(directory) / "bin"
            for path in (script.parent, nested / "src", targetless_fixture, valid_fixture / "src", bin_dir):
                path.mkdir(parents=True)

            (root / "Cargo.toml").write_text(
                '[package]\nname = "root-crate"\nversion = "0.1.0"\nedition = "2024"\n'
            )
            (root / "src").mkdir()
            (root / "src/lib.rs").write_text("")
            (nested / "Cargo.toml").write_text(
                '[package]\nname = "nested-crate"\nversion = "0.1.0"\nedition = "2024"\n'
            )
            (nested / "src/lib.rs").write_text("")
            (targetless_fixture / "Cargo.toml").write_text(
                '[package]\nname = "sync-version-only"\nversion = "0.1.0"\nedition = "2024"\n'
                '[dependencies]\nnum-bigint = "0.5"\n'
            )
            (valid_fixture / "Cargo.toml").write_text(
                '[package]\nname = "valid-fixture"\nversion = "0.1.0"\nedition = "2024"\n'
            )
            (valid_fixture / "src/lib.rs").write_text("")

            script.write_bytes(SCRIPT.read_bytes())
            script.chmod(0o755)
            cargo = bin_dir / "cargo"
            cargo.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$CARGO_UPDATE_LOG"\n')
            cargo.chmod(0o755)

            log = Path(directory) / "cargo-update.log"
            env = os.environ.copy()
            env.update(PATH=f"{bin_dir}:{env['PATH']}", CARGO_UPDATE_LOG=str(log))
            result = subprocess.run(["bash", str(script)], env=env, text=True, capture_output=True)

            self.assertEqual(result.returncode, 0, result.stderr)
            calls = log.read_text().splitlines()
            self.assertEqual(len(calls), 3, calls)
            self.assertEqual(calls[0], "update")
            self.assertTrue(any(str(nested / "Cargo.toml") in call for call in calls), calls)
            self.assertTrue(any(str(valid_fixture / "Cargo.toml") in call for call in calls), calls)
            self.assertNotIn(str(targetless_fixture / "Cargo.toml"), "\n".join(calls))
            self.assertIn("Skipping Cargo manifest without targets", result.stdout)

    def test_runs_nested_manifest_updates_from_crate_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            outer = Path(directory) / "outer"
            root = Path(directory) / "project"
            nested = root / "crates/nested"
            bin_dir = Path(directory) / "bin"
            for path in (outer, root / ".infra/bin", root / "src", nested / "src", bin_dir):
                path.mkdir(parents=True)

            (root / "Cargo.toml").write_text(
                '[package]\nname = "root-crate"\nversion = "0.1.0"\nedition = "2024"\n'
                '[workspace]\nmembers = ["crates/nested"]\n'
            )
            (root / "src/lib.rs").write_text("")
            (nested / "Cargo.toml").write_text(
                '[package]\nname = "nested-crate"\nversion = "0.1.0"\nedition = "2024"\n'
            )
            (nested / "src/lib.rs").write_text("")

            script = root / ".infra/bin/cargo-update.sh"
            script.write_bytes(SCRIPT.read_bytes())
            script.chmod(0o755)
            cargo = bin_dir / "cargo"
            cargo.write_text('#!/usr/bin/env bash\nprintf "%s|%s\\n" "$(pwd -P)" "$*" >> "$CARGO_UPDATE_LOG"\n')
            cargo.chmod(0o755)

            log = Path(directory) / "cargo-update.log"
            env = os.environ.copy()
            env.update(PATH=f"{bin_dir}:{env['PATH']}", CARGO_UPDATE_LOG=str(log))
            result = subprocess.run(
                ["bash", str(script)],
                cwd=outer,
                env=env,
                text=True,
                capture_output=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            calls = log.read_text().splitlines()
            self.assertEqual(
                calls,
                [
                    f"{root.resolve()}|update",
                    f"{nested.resolve()}|update --manifest-path {nested.resolve() / 'Cargo.toml'}",
                ],
            )


if __name__ == "__main__":
    unittest.main()
