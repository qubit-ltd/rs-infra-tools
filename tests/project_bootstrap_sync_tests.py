from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock


REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "assets/project-bootstrap"
sys.path.insert(0, str(PACKAGE))
SPEC = importlib.util.spec_from_file_location("project_bootstrap_sync", PACKAGE / "sync.py")
sync = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = sync
SPEC.loader.exec_module(sync)


class ProjectBootstrapSyncTests(unittest.TestCase):
    def test_repository_manifest_installs_manager_defaults_and_declares_retirement(self) -> None:
        manifest = sync.load_manifest(PACKAGE)
        self.assertIn(
            {"name": "rs-infra-tools", "directory": "tools", "local": "manager"},
            manifest["config_sources"],
        )
        self.assertIn(".infra/ci/defaults.toml", manifest["retired_targets"])
        self.assertIn(".infra/style/exceptions.toml", manifest["retired_targets"])
        self.assertIn(".infra/bin/project-ci-check.sh", manifest["retired_targets"])
        self.assertNotIn("style-exceptions-default", manifest["profiles"])
        self.assertNotIn(
            ".infra/bin/project-ci-check.sh",
            {entry["target"] for entry in manifest["files"]},
        )
        ci_default = (PACKAGE / "files/config/ci-default").read_text(encoding="utf-8")
        self.assertNotIn("project-hook", ci_default)
        self.assertNotIn("hook =", ci_default)
        self.assertFalse((PACKAGE / "files/config/style-exceptions-default").exists())
        self.assertTrue(all(
            source.get("local") == "manager" or source["repository"].startswith("https://github.com/qubit-ltd/")
            for source in manifest["config_sources"]
        ))
        updater = (PACKAGE / "files/update-infra.sh").read_text()
        manager_bootstrap = (PACKAGE / "files/.infra/bootstrap.sh").read_text()
        current_bootstrap = (REPO / ".infra/bootstrap.sh").read_text()
        repository_updater = (REPO / "update-infra.sh").read_text()
        manager_updater = (REPO / "assets/bootstrap.sh").read_text()
        self.assertIn("repository=${RS_INFRA_TOOLS_REPOSITORY:-https://github.com/qubit-ltd/rs-infra-tools.git}", updater)
        self.assertIn("manager_repo=${RS_INFRA_TOOLS_REPOSITORY:-https://github.com/qubit-ltd/rs-infra-tools.git}", manager_bootstrap)
        self.assertIn("manager_repo=${RS_INFRA_TOOLS_REPOSITORY:-https://github.com/qubit-ltd/rs-infra-tools.git}", current_bootstrap)
        self.assertIn("repository=${RS_INFRA_TOOLS_REPOSITORY:-https://github.com/qubit-ltd/rs-infra-tools.git}", repository_updater)
        self.assertIn("manager_repo=${RS_INFRA_TOOLS_REPOSITORY:-https://github.com/qubit-ltd/rs-infra-tools.git}", manager_updater)
        for repository in (
            "https://github.com/qubit-ltd/rs-infra-tools.git",
            "git@github.com:qubit-ltd/rs-infra-tools.git",
            "ssh://git@github.com/qubit-ltd/rs-infra-tools.git",
        ):
            self.assertIn(repository, updater)
        self.assertIn("https://github.com/*", manager_bootstrap)
        self.assertIn("git@github.com:*", manager_bootstrap)
        self.assertIn("ssh://git@github.com/*", manager_bootstrap)
        self.assertIn(
            {"source": "files/.infra/bin/bootstrap-update.sh", "target": ".infra/bin/bootstrap-update.sh", "executable": True},
            manifest["files"],
        )
        self.assertIn(
            {"source": "files/.infra/bin/cargo-update.sh", "target": ".infra/bin/cargo-update.sh", "executable": True},
            manifest["files"],
        )
        self.assertEqual(updater, repository_updater)
        with mock.patch.object(sync.subprocess, "run", side_effect=AssertionError("unexpected clone")):
            entries, versions = sync.config_entries(
                {"files": [], "config_sources": [
                    {"name": "rs-infra-tools", "directory": "tools", "local": "manager"}
                ]}, Path(tempfile.gettempdir()) / "unused-checkouts", PACKAGE
            )
        self.assertEqual(entries[0][0]["target"], ".infra/tools/defaults.toml")
        self.assertIn("rs-infra-tools", versions)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name) / "project"
        self.project.mkdir()
        self.package = Path(self.temp.name) / "manager/assets/project-bootstrap"
        self.package.mkdir(parents=True)
        (self.package / "manifest.json").write_text(json.dumps({"version": 1, "files": [
            {"source": "source/tool.sh", "target": ".infra/tool.sh", "executable": True}
        ]}))
        (self.package / "source").mkdir()
        (self.package / "source/tool.sh").write_text("#!/bin/sh\necho upstream\n")

    def run_sync(self, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([
            sys.executable, str(PACKAGE / "sync.py"), "--project-root", str(self.project),
            "--package-root", str(self.package), *args,
        ], input=input_text, text=True, capture_output=True)

    def test_hundred_concurrent_updates_wait_for_the_project_lock(self) -> None:
        processes = [
            subprocess.Popen([
                sys.executable, str(PACKAGE / "sync.py"), "--project-root", str(self.project),
                "--package-root", str(self.package),
            ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            for _ in range(100)
        ]
        failures: list[tuple[int, str]] = []
        for process in processes:
            _, stderr = process.communicate(timeout=60)
            if process.returncode != 0:
                failures.append((process.returncode, stderr))
        self.assertEqual(failures, [])

    def test_update_removes_unmanaged_path_dependency_table_and_deprecated_profile(self) -> None:
        upstream = sync.load_manifest(PACKAGE)
        manifest_path = self.package / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["removed_targets"] = upstream.get("removed_targets", [])
        manifest["deprecated_profiles"] = upstream.get("deprecated_profiles", [])
        manifest["profiles"] = {
            name: entries for name, entries in upstream["profiles"].items()
            if name == "local-path-dependencies-default"
        }
        for entry in manifest["profiles"].get("local-path-dependencies-default", []):
            source = self.package / entry["source"]
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("# legacy table")
        manifest_path.write_text(json.dumps(manifest))

        table = self.project / ".infra/ci/local-path-dependencies.tsv"
        table.parent.mkdir(parents=True)
        table.write_text("../rs-dependency\tcustom-source\told-pin\n")
        selection = self.project / ".infra/bootstrap-update.toml"
        selection.write_text('profiles = ["local-path-dependencies-default"]\n')

        preview = self.run_sync("--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertTrue(table.exists())
        updated = self.run_sync()
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertFalse(table.exists())
        self.assertNotIn("local-path-dependencies-default", selection.read_text())
        self.assertEqual(self.run_sync().returncode, 0)

    def enable_migrations(self) -> None:
        path = self.package / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["migrations"] = sync.load_manifest(PACKAGE)["migrations"]
        for source in manifest["migrations"]:
            (self.package / source).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(PACKAGE / source, self.package / source)
        path.write_text(json.dumps(manifest))

    def legacy_ci(self) -> Path:
        ci = self.project / ".infra/ci/ci.toml"
        ci.parent.mkdir(parents=True)
        ci.write_text(
            'tasks = [\n  "miri", # keep\n  \'project-hook\',\n  "fuzz",\n]\n'
            '[local]\nhook = ".infra/bin/project-ci-check.sh"\nfuzz_mode = "smoke"\n'
        )
        return ci

    def test_migrates_legacy_ci_without_replacing_project_settings(self) -> None:
        ci = self.legacy_ci()
        original = ci.read_bytes()
        self.enable_migrations()
        status = self.run_sync("--status")
        self.assertEqual(status.returncode, 1, status.stderr)
        self.assertIn("0001-retire-project-hook", status.stdout)
        preview = self.run_sync("--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("0001-retire-project-hook", preview.stdout)
        self.assertIn("-  'project-hook',", preview.stdout)
        self.assertEqual(ci.read_bytes(), original)
        self.assertEqual(self.run_sync().returncode, 0)
        self.assertEqual(ci.read_text(), (
            'tasks = [\n  "miri", # keep\n  "fuzz",\n]\n'
            '[local]\nfuzz_mode = "smoke"\n'
        ))
        self.assertIn("already up to date", self.run_sync().stdout)

    def test_legacy_custom_hook_blocks_update_and_config_refresh(self) -> None:
        ci = self.legacy_ci()
        original = ci.read_bytes()
        self.enable_migrations()
        hook = self.project / ".infra/project-ci-check.local.sh"
        hook.write_text("exit 42\n")
        for args in ((), ("--configs-only",)):
            result = self.run_sync(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(".infra/project-ci-check.local.sh", result.stderr)
            self.assertEqual(ci.read_bytes(), original)
            self.assertFalse((self.project / ".infra/tool.sh").exists())

    def test_cross_version_migrations_apply_in_order_and_record_the_checkpoint(self) -> None:
        ci = self.legacy_ci()
        self.enable_migrations()
        manifest_path = self.package / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["migrations"] += [
            "migrations/0002-create-default.json",
            "migrations/0003-edit-default.json",
        ]
        for name, operations in zip(manifest["migrations"][1:], (
            [{"kind": "create-file", "path": ".infra/feature.toml", "content": 'options = ["old", "keep"]\n'}],
            [{"kind": "toml-remove-array-value", "path": ".infra/feature.toml", "key": ["options"], "value": "old"}],
        )):
            (self.package / name).write_text(json.dumps({"operations": operations}))
        manifest_path.write_text(json.dumps(manifest))

        updated = self.run_sync()
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertNotIn("project-hook", ci.read_text())
        self.assertEqual((self.project / ".infra/feature.toml").read_text(), 'options = ["keep"]\n')
        checkpoint = json.loads((self.project / ".infra/bootstrap-migrations.json").read_text())
        self.assertEqual(checkpoint["applied"], [Path(name).stem for name in manifest["migrations"]])
        self.assertIn("already up to date", self.run_sync().stdout)

    def test_fresh_install_skips_historical_edits(self) -> None:
        self.enable_migrations()
        path = self.package / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["migrations"].append("migrations/0002-create-file.json")
        path.write_text(json.dumps(manifest))
        (self.package / manifest["migrations"][-1]).write_text(json.dumps({"operations": [
            {"kind": "create-file", "path": ".infra/only-legacy.txt", "content": "old"}
        ]}))
        result = self.run_sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.project / ".infra/only-legacy.txt").exists())
        self.assertIn("0002-create-file", (self.project / ".infra/bootstrap-migrations.json").read_text())
        self.assertIn("already up to date", self.run_sync().stdout)

    def test_interrupted_migration_resumes_without_overwriting_a_concurrent_edit(self) -> None:
        ci = self.legacy_ci()
        self.enable_migrations()
        original_replace = sync.os.replace
        argv = [str(PACKAGE / "sync.py"), "--project-root", str(self.project), "--package-root", str(self.package)]

        def interrupted(source, target) -> None:
            if Path(target).name == "tool.sh":
                raise OSError("simulated interruption after migrating CI")
            original_replace(source, target)

        with mock.patch.object(sys, "argv", argv), mock.patch.object(sync.os, "replace", side_effect=interrupted):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(sync.main(), 2)
        committed_ci = ci.read_bytes()
        self.assertNotIn(b"project-hook", committed_ci)
        record = self.project / ".infra/bootstrap-transaction.json"
        self.assertTrue(record.exists())
        self.assertFalse((self.project / ".infra/bootstrap-migrations.json").exists())
        self.assertIn("interrupted", self.run_sync("--check").stderr)
        ci.write_bytes(committed_ci + b"# user edit\n")
        conflict = self.run_sync()
        self.assertEqual(conflict.returncode, 2, conflict.stderr)
        self.assertIn("ci.toml changed", conflict.stderr)
        self.assertTrue(ci.read_bytes().endswith(b"# user edit\n"))
        self.assertTrue(record.exists())
        ci.write_bytes(committed_ci)
        resumed = self.run_sync()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertIn("Resumed interrupted", resumed.stdout)
        self.assertFalse(record.exists())
        self.assertIn("already up to date", self.run_sync().stdout)

    def test_default_update_is_noninteractive(self) -> None:
        result = self.run_sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.project / ".infra/tool.sh").read_text(),
            "#!/bin/sh\necho upstream\n",
        )

    def test_update_installs_missing_cargo_updater_and_is_idempotent(self) -> None:
        target = ".infra/bin/cargo-update.sh"
        source = "source/cargo-update.sh"
        (self.package / source).write_text("#!/bin/sh\necho cargo-update\n")
        manifest = json.loads((self.package / "manifest.json").read_text())
        manifest["files"].append({"source": source, "target": target, "executable": True})
        (self.package / "manifest.json").write_text(json.dumps(manifest))

        installed = self.run_sync("--yes")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        script = self.project / target
        self.assertEqual(script.read_text(), "#!/bin/sh\necho cargo-update\n")
        self.assertTrue(script.stat().st_mode & 0o100)
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertEqual(snapshot["files"][target]["sha256"], sync.digest(script.read_bytes()))

        unchanged = self.run_sync("--yes")
        self.assertEqual(unchanged.returncode, 0, unchanged.stderr)
        self.assertIn("already up to date", unchanged.stdout)

    def test_dry_run_does_not_write(self) -> None:
        result = self.run_sync("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.project / ".infra/tool.sh").exists())

    def test_first_install_overwrites_untracked_managed_target(self) -> None:
        target = self.project / ".infra/tool.sh"
        target.parent.mkdir()
        target.write_text("locally changed")
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr.count("warning:"), 1)
        self.assertEqual(target.read_text(), "#!/bin/sh\necho upstream\n")
        snapshot, drift = sync.project_state(self.project)
        self.assertIn(".infra/tool.sh", snapshot["files"])
        self.assertFalse(drift)

    def test_first_install_accepts_identical_untracked_target(self) -> None:
        target = self.project / ".infra/tool.sh"
        target.parent.mkdir()
        target.write_text("#!/bin/sh\necho upstream\n")
        target.chmod(0o755)
        result = self.run_sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.project / ".infra/bootstrap-source.json").is_file())
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertEqual(snapshot["files"][".infra/tool.sh"]["executable"], True)

    def test_invalid_existing_snapshot_is_not_overwritten(self) -> None:
        snapshot = self.project / ".infra/bootstrap-source.json"
        snapshot.parent.mkdir()
        snapshot.write_text("{}\n")
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("invalid bootstrap snapshot", result.stderr)
        self.assertEqual(snapshot.read_text(), "{}\n")
        self.assertFalse((self.project / ".infra/tool.sh").exists())

    def test_managed_drift_is_overwritten_and_other_files_update(self) -> None:
        installed = self.run_sync("--yes")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        target = self.project / ".infra/tool.sh"
        snapshot_before = (self.project / ".infra/bootstrap-source.json").read_bytes()
        target.write_text("modified after installation")

        updater_source = self.package / "source/cargo-update.sh"
        updater_source.write_text("#!/bin/sh\necho cargo-update\n")
        manifest = json.loads((self.package / "manifest.json").read_text())
        manifest["files"].append({
            "source": "source/cargo-update.sh",
            "target": ".infra/bin/cargo-update.sh",
            "executable": True,
        })
        (self.package / "manifest.json").write_text(json.dumps(manifest))

        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr.count("warning:"), 1)
        self.assertEqual(target.read_text(), "#!/bin/sh\necho upstream\n")
        cargo_updater = self.project / ".infra/bin/cargo-update.sh"
        self.assertEqual(cargo_updater.read_text(), "#!/bin/sh\necho cargo-update\n")
        self.assertTrue(cargo_updater.stat().st_mode & 0o100)
        self.assertNotEqual((self.project / ".infra/bootstrap-source.json").read_bytes(), snapshot_before)
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertIn(".infra/bin/cargo-update.sh", snapshot["files"])

    def test_update_overwrites_modified_managed_file_but_preserves_unmanaged_file(self) -> None:
        installed = self.run_sync("--yes")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        managed = self.project / ".infra/tool.sh"
        managed.write_text("local managed edit\n")
        unmanaged = self.project / ".infra/custom.sh"
        unmanaged.parent.mkdir(exist_ok=True)
        unmanaged.write_text("project-owned\n")

        updated = self.run_sync("--yes")
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertEqual(managed.read_text(), "#!/bin/sh\necho upstream\n")
        self.assertEqual(unmanaged.read_text(), "project-owned\n")
        self.assertFalse(sync.project_state(self.project)[1])

    def test_path_escape_and_duplicate_targets_are_rejected(self) -> None:
        manifest = self.package / "manifest.json"
        manifest.write_text(json.dumps({"version": 1, "files": [
            {"source": "source/tool.sh", "target": "../outside", "executable": True}
        ]}))
        with self.assertRaises(ValueError):
            sync.load_manifest(self.package)
        manifest.write_text(json.dumps({"version": 1, "files": [
            {"source": "source/tool.sh", "target": "a", "executable": True},
            {"source": "source/tool.sh", "target": "a", "executable": True}
        ]}))
        with self.assertRaises(ValueError):
            sync.load_manifest(self.package)

    def test_selected_profile_is_loaded_from_project_config(self) -> None:
        manifest = json.loads((self.package / "manifest.json").read_text())
        (self.package / "source/config.toml").write_text("managed = true\n")
        manifest["profiles"] = {"shared-default": [
            {"source": "source/config.toml", "target": ".infra/config.toml", "executable": False}
        ]}
        (self.package / "manifest.json").write_text(json.dumps(manifest))
        (self.project / ".infra").mkdir()
        (self.project / ".infra/bootstrap-update.toml").write_text('profiles = ["shared-default"]\n')
        selected = sync.selected_entries(sync.load_manifest(self.package), self.project)
        self.assertEqual([entry["target"] for entry in selected], [".infra/tool.sh", ".infra/config.toml"])

    def test_deprecated_profile_is_removed_from_project_config_during_update(self) -> None:
        manifest = json.loads((self.package / "manifest.json").read_text())
        (self.package / "source/config.toml").write_text("managed = true\n")
        manifest["profiles"] = {"shared-default": [
            {"source": "source/config.toml", "target": ".infra/config.toml", "executable": False}
        ]}
        manifest["deprecated_profiles"] = ["style-exceptions-default"]
        (self.package / "manifest.json").write_text(json.dumps(manifest))
        (self.project / ".infra").mkdir()
        config = self.project / ".infra/bootstrap-update.toml"
        config.write_text('profiles = ["style-exceptions-default", "shared-default"]\n')

        dry_run = self.run_sync("--dry-run")
        self.assertEqual(dry_run.returncode, 0, dry_run.stdout + dry_run.stderr)
        self.assertIn(".infra/bootstrap-update.toml", dry_run.stdout)
        self.assertEqual(
            config.read_text(),
            'profiles = ["style-exceptions-default", "shared-default"]\n',
        )

        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(config.read_text(), 'profiles = ["shared-default"]\n')
        self.assertTrue((self.project / ".infra/config.toml").is_file())
        self.assertEqual(self.run_sync("--check").returncode, 0)

    def test_unknown_profile_is_still_rejected(self) -> None:
        (self.project / ".infra").mkdir()
        (self.project / ".infra/bootstrap-update.toml").write_text('profiles = ["unrecognized"]\n')
        result = self.run_sync("--dry-run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown bootstrap profile: unrecognized", result.stderr)

    def test_symlink_escape_is_rejected(self) -> None:
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (self.project / ".infra").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            sync.safe_path(self.project, ".infra/tool.sh")

    def test_windows_mode_check_ignores_unrepresentable_execute_bit(self) -> None:
        self.assertTrue(sync.executable_mode_matches(False, True, windows=True))
        self.assertFalse(sync.executable_mode_matches(False, True, windows=False))

    def test_downloaded_source_cleanup_requires_its_marker(self) -> None:
        temp_root = Path(self.temp.name) / "rs-infra-bootstrap.fixture"
        temp_root.mkdir()
        marker = temp_root / sync.TEMP_MARKER
        marker.write_text("rs-infra-bootstrap-temp-v1\n")
        (temp_root / "source").mkdir()
        sync.os.environ["RS_INFRA_BOOTSTRAP_TEMP_ROOT"] = str(temp_root)
        sync.cleanup_downloaded_package()
        self.assertFalse(temp_root.exists())
        self.assertNotIn("RS_INFRA_BOOTSTRAP_TEMP_ROOT", sync.os.environ)

    def test_repeated_sync_is_idempotent(self) -> None:
        first = self.run_sync("--yes")
        snapshot = (self.project / ".infra/bootstrap-source.json").read_bytes()
        self.assertEqual(first.returncode, 0, first.stderr)
        output = io.StringIO()
        argv = [
            "sync.py", "--project-root", str(self.project),
            "--package-root", str(self.package), "--yes",
        ]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(sync.os, "replace", wraps=sync.os.replace) as replace_file:
            with redirect_stdout(output):
                second = sync.main()
        self.assertEqual(second, 0)
        self.assertEqual(replace_file.call_count, 0)
        self.assertIn("already up to date", output.getvalue())
        self.assertEqual((self.project / ".infra/bootstrap-source.json").read_bytes(), snapshot)

    def test_snapshot_check_accepts_git_for_windows_crlf_checkout(self) -> None:
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.project / ".infra/tool.sh"
        target.write_bytes(target.read_bytes().replace(b"\n", b"\r\n"))
        checker = self.project / ".infra/bootstrap-check.py"
        checker.write_bytes((PACKAGE / "files/.infra/bootstrap-check.py").read_bytes())
        checked = subprocess.run(
            [sys.executable, str(checker)], text=True, capture_output=True
        )
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertIn("match", checked.stdout)

    def test_package_digest_is_stable_across_crlf_checkout(self) -> None:
        manifest_path = self.package / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        package_sha = sync.package_state(self.package, manifest)
        manifest_path.write_bytes(manifest_path.read_bytes().replace(b"\n", b"\r\n"))
        source_path = self.package / "source/tool.sh"
        source_path.write_bytes(source_path.read_bytes().replace(b"\n", b"\r\n"))
        self.assertEqual(sync.package_state(self.package, manifest), package_sha)

    def test_shared_config_version_tracks_conf_contents(self) -> None:
        source = Path(self.temp.name) / "source-repo"
        conf = source / "conf"
        conf.mkdir(parents=True)
        (conf / "manifest.json").write_text(json.dumps({"version": 1, "files": [
            {"source": "defaults.toml", "target": "defaults.toml"}
        ]}))
        config = conf / "defaults.toml"
        config.write_text('version = "1"\n')
        manifest = sync.load_manifest(self.package)
        manifest["config_sources"] = [{"name": "rs-infra-ci", "directory": "ci", "repository": str(source)}]

        def copy_checkout(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            shutil.copytree(conf, Path(command[-1]) / "conf")
            return subprocess.CompletedProcess(command, 0)

        with mock.patch.object(sync.subprocess, "run", side_effect=copy_checkout):
            _, first = sync.config_entries(manifest, Path(self.temp.name) / "checkout-1")
            (source / "unrelated.txt").write_text("a later repository commit\n")
            _, same = sync.config_entries(manifest, Path(self.temp.name) / "checkout-2")
            config.write_text('version = "2"\n')
            _, changed = sync.config_entries(manifest, Path(self.temp.name) / "checkout-3")

        self.assertEqual(first, same)
        self.assertNotEqual(first, changed)

    def test_external_config_clone_retries_transient_failure(self) -> None:
        source = Path(self.temp.name) / "source-repo/conf"
        source.mkdir(parents=True)
        (source / "manifest.json").write_text(json.dumps({"version": 1, "files": [
            {"source": "config.toml", "target": "config.toml"}
        ]}))
        (source / "config.toml").write_text("value = 1\n")
        manifest = sync.load_manifest(self.package)
        manifest["config_sources"] = [
            {"name": "rs-infra-ci", "directory": "ci", "repository": "https://github.com/qubit-ltd/rs-infra-ci.git"}
        ]
        calls = 0

        def clone(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal calls
            calls += 1
            if calls == 1:
                Path(command[-1]).mkdir(parents=True)
                (Path(command[-1]) / "partial-clone").write_text("incomplete\n")
                raise subprocess.CalledProcessError(128, command)
            shutil.copytree(source, Path(command[-1]) / "conf")
            return subprocess.CompletedProcess(command, 0)

        with mock.patch.object(sync.subprocess, "run", side_effect=clone), mock.patch("time.sleep") as pause:
            with redirect_stderr(io.StringIO()):
                entries, _ = sync.config_entries(manifest, Path(self.temp.name) / "checkouts")
        self.assertEqual(calls, 2)
        pause.assert_called_once()
        self.assertEqual(entries[0][0]["target"], ".infra/ci/config.toml")

    def test_external_config_clone_stops_after_bounded_attempts(self) -> None:
        manifest = sync.load_manifest(self.package)
        manifest["config_sources"] = [
            {"name": "rs-infra-ci", "directory": "ci", "repository": "https://github.com/qubit-ltd/rs-infra-ci.git"}
        ]
        with mock.patch.object(sync.subprocess, "run", side_effect=subprocess.CalledProcessError(128, ["git", "clone"])) as clone:
            with mock.patch("time.sleep") as pause:
                with redirect_stderr(io.StringIO()):
                    with self.assertRaises(subprocess.CalledProcessError):
                        sync.config_entries(manifest, Path(self.temp.name) / "checkouts")
        self.assertEqual(clone.call_count, 4)
        self.assertEqual(pause.call_count, 3)

    def write_manager_config(self) -> Path:
        manifest = json.loads((self.package / "manifest.json").read_text())
        manifest["config_sources"] = [
            {"name": "rs-infra-tools", "directory": "tools", "local": "manager"}
        ]
        (self.package / "manifest.json").write_text(json.dumps(manifest))
        conf = self.package.parent.parent / "conf"
        conf.mkdir()
        (conf / "manifest.json").write_text(json.dumps({"version": 1, "files": [
            {"source": "defaults.toml", "target": "defaults.toml"}
        ]}))
        defaults = conf / "defaults.toml"
        defaults.write_text('build_toolchain = "1.94.0"\n')
        return defaults

    def test_nested_crates_keep_their_manifest_and_toolchain_on_update_and_check(self) -> None:
        self.write_manager_config()
        (self.project / ".git").mkdir()
        workspace_manifest = b'[workspace]\nmembers = ["crates/member"]\nexclude = ["crates/excluded"]\n[workspace.package]\nrust-version = "1.90.0"\n'
        (self.project / "Cargo.toml").write_bytes(workspace_manifest)
        workspace = self.project

        for name, inherited in (("member", True), ("excluded", False)):
            with self.subTest(crate=name):
                self.project = workspace / "crates" / name
                self.project.mkdir(parents=True)
                cargo = b'[package]\nname = "' + name.encode() + b'"\n'
                if inherited:
                    cargo += b'rust-version.workspace = true\n'
                (self.project / "Cargo.toml").write_bytes(cargo)

                for args in ((), (), ("--check",)):
                    result = self.run_sync(*args)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual((self.project / "Cargo.toml").read_bytes(), cargo)
                    self.assertFalse((self.project / "rust-toolchain.toml").exists())
                    self.assertFalse((self.project / ".github").exists())

        self.assertEqual((workspace / "Cargo.toml").read_bytes(), workspace_manifest)
        self.project = workspace
        result = self.run_sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b'rust-version = "1.94.0"', (workspace / "Cargo.toml").read_bytes())
        self.assertTrue((workspace / "rust-toolchain.toml").is_file())

    def test_manager_config_uses_package_checkout_without_cloning(self) -> None:
        defaults = self.write_manager_config()
        manifest = sync.load_manifest(self.package)
        with mock.patch.object(sync.subprocess, "run", side_effect=AssertionError("unexpected clone")):
            entries, first_versions = sync.config_entries(
                manifest, Path(self.temp.name) / "checkout-1", self.package
            )
            defaults.write_text('build_toolchain = "1.95.0"\n')
            _, second_versions = sync.config_entries(
                manifest, Path(self.temp.name) / "checkout-2", self.package
            )
        self.assertEqual(entries[0][0]["target"], ".infra/tools/defaults.toml")
        self.assertNotEqual(first_versions, second_versions)

    def test_manager_config_install_tracks_contents_and_does_not_rewrite_unchanged_file(self) -> None:
        defaults = self.write_manager_config()
        first = self.run_sync("--yes")
        self.assertEqual(first.returncode, 0, first.stderr)
        target = self.project / ".infra/tools/defaults.toml"
        self.assertEqual(target.read_bytes(), defaults.read_bytes())
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertIn("rs-infra-tools", snapshot["config_sources"])
        first_version = snapshot["config_sources"]["rs-infra-tools"]
        first_inode = target.stat().st_ino
        same = self.run_sync("--yes")
        self.assertEqual(same.returncode, 0, same.stderr)
        self.assertEqual(target.stat().st_ino, first_inode)
        defaults.write_text('build_toolchain = "1.95.0"\n')
        changed = self.run_sync("--yes")
        self.assertEqual(changed.returncode, 0, changed.stderr)
        later, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertNotEqual(later["config_sources"]["rs-infra-tools"], first_version)
        self.assertEqual(target.read_bytes(), defaults.read_bytes())

    def install_old_defaults(self) -> Path:
        old = self.project / ".infra/ci/defaults.toml"
        old.parent.mkdir(parents=True)
        old.write_text('build_toolchain = "1.94.0"\n')
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        snapshot_path = self.project / ".infra/bootstrap-source.json"
        snapshot = json.loads(snapshot_path.read_text())
        snapshot["files"][".infra/ci/defaults.toml"] = {
            "sha256": sync.digest(old.read_bytes()), "executable": False
        }
        snapshot_path.write_text(json.dumps(snapshot))
        return old

    def enable_defaults_retirement(self) -> None:
        manifest_path = self.package / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["retired_targets"] = [".infra/ci/defaults.toml"]
        manifest_path.write_text(json.dumps(manifest))

    def test_retirement_removes_snapshot_owned_old_defaults(self) -> None:
        old = self.install_old_defaults()
        self.write_manager_config()
        self.enable_defaults_retirement()
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertNotIn(".infra/ci/defaults.toml", snapshot["files"])
        self.assertTrue((self.project / ".infra/tools/defaults.toml").exists())

    def test_retirement_allows_fresh_project_without_old_defaults(self) -> None:
        self.write_manager_config()
        self.enable_defaults_retirement()
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.project / ".infra/tools/defaults.toml").exists())

    def test_retirement_preserves_modified_old_defaults_and_releases_them(self) -> None:
        old = self.install_old_defaults()
        old.write_text("local changes\n")
        self.write_manager_config()
        self.enable_defaults_retirement()
        (self.package / "source/tool.sh").write_text("new upstream tool\n")
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(old.read_text(), "local changes\n")
        self.assertEqual((self.project / ".infra/tool.sh").read_text(), "new upstream tool\n")
        self.assertTrue((self.project / ".infra/tools/defaults.toml").exists())
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertNotIn(".infra/ci/defaults.toml", snapshot["files"])

    def test_retirement_accepts_missing_snapshot_owned_old_defaults(self) -> None:
        old = self.install_old_defaults()
        old.unlink()
        self.write_manager_config()
        self.enable_defaults_retirement()
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertNotIn(".infra/ci/defaults.toml", snapshot["files"])

    def test_retirement_preserves_untracked_old_defaults(self) -> None:
        old = self.install_old_defaults()
        snapshot_path = self.project / ".infra/bootstrap-source.json"
        snapshot = json.loads(snapshot_path.read_text())
        del snapshot["files"][".infra/ci/defaults.toml"]
        snapshot_path.write_text(json.dumps(snapshot))
        self.write_manager_config()
        self.enable_defaults_retirement()
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(old.exists())
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertNotIn(".infra/ci/defaults.toml", snapshot["files"])
        self.assertTrue((self.project / ".infra/tools/defaults.toml").exists())

    def install_old_managed_file(self, target: str, content: str) -> Path:
        installed = self.run_sync("--yes")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        path = self.project / target
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        snapshot_path = self.project / ".infra/bootstrap-source.json"
        snapshot = json.loads(snapshot_path.read_text())
        snapshot["files"][target] = {"sha256": sync.digest(path.read_bytes()), "executable": False}
        snapshot_path.write_text(json.dumps(snapshot))
        manifest_path = self.package / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["retired_targets"] = [target]
        manifest_path.write_text(json.dumps(manifest))
        return path

    def test_retired_default_exceptions_file_is_removed(self) -> None:
        target = ".infra/style/exceptions.toml"
        path = self.install_old_managed_file(target, "format = 1\n")
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(path.exists())
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertNotIn(target, snapshot["files"])

    def test_retired_custom_exceptions_file_is_preserved_and_released(self) -> None:
        target = ".infra/style/exceptions.toml"
        path = self.install_old_managed_file(target, "format = 1\n")
        custom = "format = 1\n\n[[exceptions]]\nrule = \"test-redirect\"\n"
        path.write_text(custom)
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(path.read_text(), custom)
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertNotIn(target, snapshot["files"])

    def test_upgrade_preserves_modified_retired_project_hook(self) -> None:
        target = ".infra/bin/project-ci-check.sh"
        path = self.install_old_managed_file(target, "#!/bin/sh\necho upstream hook\n")
        local_script = "#!/bin/sh\necho project-owned checks\n"
        path.write_text(local_script)

        result = self.run_sync("--yes")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(path.read_text(), local_script)
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertNotIn(target, snapshot["files"])

    def test_missing_retired_exceptions_file_is_ignored(self) -> None:
        target = ".infra/style/exceptions.toml"
        path = self.install_old_managed_file(target, "format = 1\n")
        path.unlink()
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertNotIn(target, snapshot["files"])

    def test_configs_only_preserves_package_records_and_retires_old_defaults(self) -> None:
        old = self.install_old_defaults()
        self.write_manager_config()
        self.enable_defaults_retirement()
        tool = self.project / ".infra/tool.sh"
        original_record = json.loads((self.project / ".infra/bootstrap-source.json").read_text())["files"][".infra/tool.sh"]
        tool.write_text("user modified script\n")
        result = self.run_sync("--configs-only", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertEqual(tool.read_text(), "user modified script\n")
        snapshot, drift = sync.project_state(self.project)
        self.assertEqual(snapshot["files"][".infra/tool.sh"], original_record)
        self.assertEqual(drift, [".infra/tool.sh"])
        self.assertNotIn(".infra/ci/defaults.toml", snapshot["files"])
        self.assertIn(".infra/tools/defaults.toml", snapshot["files"])

    def test_configs_only_omits_obsolete_baseline_from_snapshot(self) -> None:
        self.write_manager_config()
        first = self.run_sync("--yes")
        self.assertEqual(first.returncode, 0, first.stderr)
        baseline = self.project / ".infra/dependency/policy/baselines/old.txt"
        baseline.parent.mkdir(parents=True)
        baseline.write_text("old baseline\n")
        snapshot_path = self.project / ".infra/bootstrap-source.json"
        snapshot = json.loads(snapshot_path.read_text())
        snapshot["files"][".infra/dependency/policy/baselines/old.txt"] = {
            "sha256": sync.digest(baseline.read_bytes()), "executable": False
        }
        snapshot_path.write_text(json.dumps(snapshot))
        result = self.run_sync("--configs-only", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(baseline.exists())
        later, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertNotIn(".infra/dependency/policy/baselines/old.txt", later["files"])

    def test_configs_only_preserves_package_version_for_status(self) -> None:
        self.write_manager_config()
        with mock.patch.dict(sync.os.environ, {"RS_INFRA_SOURCE_REVISION": "old-revision"}):
            first = self.run_sync("--yes")
        self.assertEqual(first.returncode, 0, first.stderr)
        old_snapshot, _ = sync.project_state(self.project)
        old_tool_record = old_snapshot["files"][".infra/tool.sh"]
        (self.package / "source/tool.sh").write_text("#!/bin/sh\necho newer upstream\n")
        (self.package.parent.parent / "conf/defaults.toml").write_text('build_toolchain = "1.95.0"\n')
        with mock.patch.dict(sync.os.environ, {"RS_INFRA_SOURCE_REVISION": "new-revision"}):
            updated = self.run_sync("--configs-only", "--yes")
            status = self.run_sync("--status")
        self.assertEqual(updated.returncode, 0, updated.stderr)
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertEqual(snapshot["files"][".infra/tool.sh"], old_tool_record)
        self.assertEqual(snapshot["package_sha256"], old_snapshot["package_sha256"])
        self.assertEqual(snapshot["source_revision"], "old-revision")
        self.assertNotEqual(snapshot["config_sources"], old_snapshot["config_sources"])
        self.assertEqual(status.returncode, 1, status.stdout + status.stderr)
        self.assertIn("bootstrap package differs", status.stdout)
        self.assertNotIn("shared config contents differ", status.stdout)

    def test_fresh_configs_only_does_not_mark_package_as_installed(self) -> None:
        self.write_manager_config()
        installed = self.run_sync("--configs-only", "--yes")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        snapshot, drift = sync.project_state(self.project)
        self.assertFalse(drift)
        self.assertNotIn(".infra/tool.sh", snapshot["files"])
        status = self.run_sync("--status")
        self.assertEqual(status.returncode, 1, status.stdout + status.stderr)
        self.assertIn("bootstrap package differs", status.stdout)

    def test_snapshot_records_https_manager_repository(self) -> None:
        result = self.run_sync("--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        snapshot, _ = sync.project_state(self.project)
        self.assertEqual(snapshot["source_repository"], "https://github.com/qubit-ltd/rs-infra-tools.git")

    def test_sync_rewrites_pinned_rs_infra_ci_workflows_to_main_and_checks_drift(self) -> None:
        shutil.copyfile(PACKAGE / "files/.infra/bootstrap-check.py", self.package / "source/bootstrap-check.py")
        shutil.copyfile(PACKAGE / "project_workflows.py", self.package / "source/project_workflows.py")
        (self.package / "manifest.json").write_text(json.dumps({
            "version": 1,
            "files": [
                {"source": "source/tool.sh", "target": ".infra/tool.sh", "executable": True},
                {"source": "source/bootstrap-check.py", "target": ".infra/bootstrap-check.py", "executable": True},
                {"source": "source/project_workflows.py", "target": ".infra/project_workflows.py", "executable": False},
            ],
        }))
        workflows = self.project / ".github/workflows"
        workflows.mkdir(parents=True)
        ci_yml = workflows / "ci.yml"
        original_ci = (
            "name: Rust CI\r\n"
            "jobs:\r\n"
            "  ci:\r\n"
            "    uses: qubit-ltd/rs-infra-ci/.github/workflows/github-ci.yml@b531afdc0f7b8bf44d0477b114da2d1450c2e5c8\r\n"
            "  v2:\r\n"
            "    uses: 'qubit-ltd/rs-infra-ci/.github/workflows/github-ci-v2.yml@v1.2.3' # pinned\r\n"
            "  other:\r\n"
            "    steps:\r\n"
            "      - uses: actions/checkout@fbc6f3992d24b796d5a048ff273f7fcc4a7b6c09\r\n"
        )
        ci_yml.write_bytes(original_ci.encode("utf-8"))
        vendored = workflows / "rs-infra-ci.yaml"
        vendored_content = (
            "# Vendored from qubit-ltd/rs-infra-ci/.github/workflows/github-ci.yml@2f0f1631\n"
            "# uses: qubit-ltd/rs-infra-ci/.github/workflows/github-ci.yml@2f0f1631\n"
            "name: Vendored\n"
        )
        vendored.write_text(vendored_content, encoding="utf-8")

        dry = self.run_sync("--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn(".github/workflows/ci.yml", dry.stdout)
        self.assertNotIn(".github/workflows/rs-infra-ci.yaml", dry.stdout)
        self.assertEqual(ci_yml.read_bytes(), original_ci.encode("utf-8"))

        updated = self.run_sync("--yes")
        self.assertEqual(updated.returncode, 0, updated.stderr)
        expected_ci = (
            "name: Rust CI\r\n"
            "jobs:\r\n"
            "  ci:\r\n"
            "    uses: qubit-ltd/rs-infra-ci/.github/workflows/github-ci.yml@main\r\n"
            "  v2:\r\n"
            "    uses: 'qubit-ltd/rs-infra-ci/.github/workflows/github-ci-v2.yml@main' # pinned\r\n"
            "  other:\r\n"
            "    steps:\r\n"
            "      - uses: actions/checkout@fbc6f3992d24b796d5a048ff273f7fcc4a7b6c09\r\n"
        )
        self.assertEqual(ci_yml.read_bytes(), expected_ci.encode("utf-8"))
        self.assertEqual(vendored.read_text(encoding="utf-8"), vendored_content)

        # Idempotent when already @main.
        repeat = self.run_sync("--yes")
        self.assertEqual(repeat.returncode, 0, repeat.stderr)
        self.assertIn("already up to date", repeat.stdout)
        self.assertEqual(self.run_sync("--status").returncode, 0)
        self.assertEqual(self.run_sync("--check").returncode, 0)

        # Re-pinning to a SHA is caught by --status, --check, and installed bootstrap-check.py.
        ci_yml.write_bytes(original_ci.encode("utf-8"))
        status = self.run_sync("--status")
        self.assertEqual(status.returncode, 1, status.stdout + status.stderr)
        self.assertIn("GitHub CI workflow ref must use @main: .github/workflows/ci.yml", status.stdout)

        check = self.run_sync("--check")
        self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
        self.assertIn("GitHub CI workflow ref must use @main: .github/workflows/ci.yml", check.stdout)

        # Verify installed bootstrap-check.py also fails on pinned SHA and passes after fixing.
        checker = subprocess.run(
            [sys.executable, "-B", str(self.project / ".infra/bootstrap-check.py")],
            text=True,
            capture_output=True,
        )
        self.assertEqual(checker.returncode, 1, checker.stdout + checker.stderr)
        self.assertIn("GitHub CI workflow ref must use @main: .github/workflows/ci.yml", checker.stderr)

        ci_yml.write_bytes(expected_ci.encode("utf-8"))
        checker_ok = subprocess.run(
            [sys.executable, "-B", str(self.project / ".infra/bootstrap-check.py")],
            text=True,
            capture_output=True,
        )
        self.assertEqual(checker_ok.returncode, 0, checker_ok.stdout + checker_ok.stderr)

    def test_manifest_installs_project_workflows_helper(self) -> None:
        manifest = sync.load_manifest(PACKAGE)
        self.assertIn(
            {"source": "project_workflows.py", "target": ".infra/project_workflows.py", "executable": False},
            manifest["files"],
        )


if __name__ == "__main__":
    unittest.main()
