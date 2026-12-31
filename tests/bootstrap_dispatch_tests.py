from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal as signal_module
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
BOOTSTRAP = REPO / "assets/project-bootstrap/files/.infra/bootstrap.sh"


class BootstrapDispatchTests(unittest.TestCase):
    def make_git_pin_fixture(self, root: Path) -> tuple[dict[str, str], str, str, dict[str, tuple[Path, str]]]:
        """Build real remotes so bootstrap fetches the declared manager commit."""
        remotes = root / "remotes"
        remotes.mkdir()
        project = root / "project"
        project.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        real_git = shutil.which("git")
        assert real_git is not None
        git_log = root / "git.log"
        git_wrapper = bin_dir / "git"
        git_wrapper.write_text(
            "#!/usr/bin/env bash\n"
            'printf "%s\\n" "$*" >> "$GIT_CALL_LOG"\n'
            'for arg in "$@"; do if [[ "$arg" == get-url ]]; then exec env -u GIT_CONFIG_COUNT -u GIT_CONFIG_KEY_0 -u GIT_CONFIG_VALUE_0 "$REAL_GIT" "$@"; fi; done\n'
            'exec "$REAL_GIT" "$@"\n', encoding="utf-8"
        )
        git_wrapper.chmod(0o755)
        rustc = bin_dir / "rustc"
        rustc.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "${1:-}" == -vV ]]; then echo "host: x86_64-unknown-linux-gnu"; '
            'else echo "rustc 1.94.0 (fixture)"; fi\n', encoding="utf-8"
        )
        rustc.chmod(0o755)
        cargo = bin_dir / "cargo"
        cargo.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "${1:-}" == build ]]; then\n'
            '  mkdir -p "$CARGO_TARGET_DIR/release"\n'
            '  printf "#!/usr/bin/env bash\\nexit 0\\n" > "$CARGO_TARGET_DIR/release/rs-infra-tools"\n'
            '  chmod +x "$CARGO_TARGET_DIR/release/rs-infra-tools"\n'
            "fi\n", encoding="utf-8"
        )
        cargo.chmod(0o755)

        env = os.environ.copy()
        env.pop("CARGO_TARGET_DIR", None)
        env.update({
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "REAL_GIT": real_git,
            "GIT_CALL_LOG": str(git_log),
            "GIT_CONFIG_COUNT": "1",
            "GIT_ALLOW_PROTOCOL": ":".join(dict.fromkeys([*os.environ.get("GIT_ALLOW_PROTOCOL", "").split(":"), "file"] if os.environ.get("GIT_ALLOW_PROTOCOL") else ["file"])),
            "GIT_CONFIG_KEY_0": f"url.file://{remotes}/.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/qubit-ltd/",
            "GIT_AUTHOR_NAME": "Bootstrap Test",
            "GIT_AUTHOR_EMAIL": "bootstrap@example.invalid",
            "GIT_COMMITTER_NAME": "Bootstrap Test",
            "GIT_COMMITTER_EMAIL": "bootstrap@example.invalid",
            "HOME": str(root),
            "RS_INFRA_CACHE_DIR": str(root / "cache"),
            "RS_INFRA_PROJECT_ROOT": str(project),
            "RS_INFRA_NETWORK_MAX_ATTEMPTS": "1",
            "RS_INFRA_BOOTSTRAP_LOCK_TIMEOUT_SECONDS": "3",
            "HELPER_REVISION_LOG": str(root / "helper-revisions.log"),
        })

        def git(*args: str, cwd: Path | None = None) -> str:
            result = subprocess.run([real_git, *args], cwd=cwd, env=env,
                                    capture_output=True, text=True, check=True)
            return result.stdout.strip()

        repos: dict[str, tuple[Path, str]] = {}
        manager_work = root / "manager-work"
        manager_remote = remotes / "rs-infra-tools.git"
        git("init", "--bare", str(manager_remote))
        git("init", str(manager_work))
        (manager_work / ".infra/lib").mkdir(parents=True)
        (manager_work / ".infra/lib/prepare-cargo-path-dependencies.py").write_text(
            (REPO / ".infra/lib/prepare-cargo-path-dependencies.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (manager_work / "Cargo.toml").write_text("[workspace]\nmembers = []\n", encoding="utf-8")
        for name in ("cleanup-build-artifacts.sh", "network-retry.sh", "prepare-local-path-dependencies.sh"):
            shutil.copyfile(REPO / ".infra/lib" / name, manager_work / ".infra/lib" / name)
        helper_real = manager_work / ".infra/lib/prepare-local-path-dependencies.real.sh"
        helper_real.write_text((manager_work / ".infra/lib/prepare-local-path-dependencies.sh").read_text(encoding="utf-8"), encoding="utf-8")
        helper_real.chmod(0o755)
        helper = manager_work / ".infra/lib/prepare-local-path-dependencies.sh"
        helper.write_text(
            "#!/usr/bin/env bash\n# pinned helper revision\n"
            'git -C "$RS_INFRA_SHARED_ROOT" rev-parse HEAD >> "$HELPER_REVISION_LOG"\n'
            'exec "$(dirname "${BASH_SOURCE[0]}")/prepare-local-path-dependencies.real.sh" "$@"\n',
            encoding="utf-8",
        )
        helper.chmod(0o755)
        git("-C", str(manager_work), "remote", "add", "origin", "https://github.com/qubit-ltd/rs-infra-tools.git")
        git("-C", str(manager_work), "add", ".")
        git("-C", str(manager_work), "commit", "-m", "pin helper")
        pin_revision = git("-C", str(manager_work), "rev-parse", "HEAD")
        git("-C", str(manager_work), "push", "origin", "HEAD:refs/heads/main")
        helper.write_text(
            "#!/usr/bin/env bash\n# main helper revision\n"
            'git -C "$RS_INFRA_SHARED_ROOT" rev-parse HEAD >> "$HELPER_REVISION_LOG"\n'
            'exec "$(dirname "${BASH_SOURCE[0]}")/prepare-local-path-dependencies.real.sh" "$@"\n',
            encoding="utf-8",
        )
        helper.chmod(0o755)
        git("-C", str(manager_work), "add", ".infra/lib/prepare-local-path-dependencies.sh")
        git("-C", str(manager_work), "commit", "-m", "main helper")
        main_revision = git("-C", str(manager_work), "rev-parse", "HEAD")
        git("-C", str(manager_work), "push", "origin", "HEAD:refs/heads/main", "--force")
        git("--git-dir", str(manager_remote), "symbolic-ref", "HEAD", "refs/heads/main")
        repos["rs-infra-tools"] = (manager_remote, pin_revision)

        entries = [("../deps/rs-infra-tools", "rs-infra-tools", pin_revision)]
        for name in ("rs-infra-ci", "rs-infra-style", "rs-operation"):
            remote = remotes / f"{name}.git"
            work = root / f"{name}-work"
            git("init", "--bare", str(remote))
            git("init", str(work))
            (work / "fixture.txt").write_text(name, encoding="utf-8")
            git("-C", str(work), "add", "fixture.txt")
            git("-C", str(work), "commit", "-m", name)
            revision = git("-C", str(work), "rev-parse", "HEAD")
            git("-C", str(work), "remote", "add", "origin", f"https://github.com/qubit-ltd/{name}.git")
            git("-C", str(work), "push", "origin", "HEAD:refs/heads/main")
            git("--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/main")
            entries.append((f"../deps/{name}", name, revision))
            repos[name] = (remote, revision)
        config = project / ".infra/ci/local-path-dependencies.tsv"
        config.parent.mkdir(parents=True)
        config.write_text("".join(
            f"{path}\thttps://github.com/qubit-ltd/{name}.git\t{revision}\n"
            for path, name, revision in entries
        ), encoding="utf-8")
        return env, pin_revision, main_revision, repos

    def run_git_pin_prepare(self, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(BOOTSTRAP), ".infra/bin/prepare-local-path-dependencies.sh", *args],
            env=env, capture_output=True, text=True, timeout=30,
        )

    def make_coverage_fixture(self, root: Path) -> tuple[Path, dict[str, str], Path]:
        project = root / "project"
        shared = root / "shared"
        (project / ".infra/bin").mkdir(parents=True)
        (shared / ".infra/lib").mkdir(parents=True)
        bootstrap = project / ".infra/bootstrap.sh"
        shutil.copyfile(BOOTSTRAP, bootstrap)
        bootstrap.chmod(0o755)
        (shared / ".infra/lib/prepare-local-path-dependencies.sh").write_text(
            '#!/usr/bin/env bash\nprintf "prepare\\n" >> "$CALL_LOG"\n', encoding="utf-8"
        )
        (shared / ".infra/lib/coverage-report.sh").write_text(
            '#!/usr/bin/env bash\n'
            'printf "report-build-dir:%s:%s\\n" "$CARGO_LLVM_COV_TARGET_DIR" "$CARGO_LLVM_COV_BUILD_DIR" >> "$CALL_LOG"\n'
            'printf "report:%s\\n" "$(test -d "$RS_INFRA_PROJECT_ROOT/target/infra/coverage-run.lock" && echo locked || echo unlocked)" >> "$CALL_LOG"\n'
            'if [[ "${REPORT_FAIL:-0}" != 0 ]]; then exit "$REPORT_FAIL"; fi\n'
            'if [[ "${REPORT_SKIP:-0}" == 1 ]]; then exit 0; fi\n'
            'if [[ "${REPORT_PRESERVE_MANAGER_REPORT:-0}" != 1 || ! -e "$RS_INFRA_PROJECT_ROOT/coverage.json" ]]; then '
            'if [[ -n "${REPORT_AS_SYMLINK_ONCE:-}" && ! -e "$RS_INFRA_PROJECT_ROOT/.coverage-link-created" ]]; then '
            'ln -s "$REPORT_AS_SYMLINK_ONCE" "$RS_INFRA_PROJECT_ROOT/coverage.json"; touch "$RS_INFRA_PROJECT_ROOT/.coverage-link-created"; '
            'else printf "fresh-report\\n" > "$RS_INFRA_PROJECT_ROOT/coverage.json"; fi; fi\n', encoding="utf-8"
        )
        cleanup = shared / ".infra/lib/cleanup-build-artifacts.sh"
        cleanup.write_text(
            '#!/usr/bin/env bash\n'
            'cleanup_build_artifacts() { local status=$?; printf "cleanup:%s\\n" "$status" >> "$CALL_LOG"; return "$status"; }\n'
            'if [[ -z "${RS_INFRA_CLEANUP_OWNER_PID:-}" ]]; then trap cleanup_build_artifacts EXIT; fi\n',
            encoding="utf-8",
        )
        for path in (shared / ".infra/lib/prepare-local-path-dependencies.sh",
                     shared / ".infra/lib/coverage-report.sh", cleanup):
            path.chmod(0o755)
        manager = root / "manager"
        manager.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == *rs-infra-coverage* ]]; then printf "collect-build-dir:%s:%s\\n" "$CARGO_LLVM_COV_TARGET_DIR" "$CARGO_LLVM_COV_BUILD_DIR" >> "$CALL_LOG"; fi\n'
            'printf "manager:%s:%s\\n" "$*" "$(test -d "$RS_INFRA_PROJECT_ROOT/target/infra/coverage-run.lock" && echo locked || echo unlocked)" >> "$CALL_LOG"\n'
            'if [[ -n "${BLOCK_MARKER:-}" && "$*" == *rs-infra-coverage* && ( -z "${BLOCK_MATCH:-}" || "$*" == *"$BLOCK_MATCH"* ) ]]; then\n'
            '  touch "$BLOCK_MARKER"; [[ -z "${BLOCK_WRITER_PID_FILE:-}" ]] || printf "%s\\n" "$$" > "$BLOCK_WRITER_PID_FILE"\n'
            '  if [[ -n "${BLOCK_RELEASE:-}" ]]; then while [[ ! -e "$BLOCK_RELEASE" ]]; do sleep 0.02; done; else sleep "${BLOCK_SECONDS:-2}"; fi\n'
            'fi\n'
            'if [[ "$*" == *rs-infra-coverage* && "$*" == *--label* ]]; then\n'
            '  label="${*: -1}"; printf "child-%s\\n" "$label" > "$RS_INFRA_PROJECT_ROOT/coverage.json"\n'
            '  if [[ "$label" == A ]]; then touch "$FIRST_CHILD_MARKER"; while [[ ! -e "$RELEASE_FIRST_CHILD" ]]; do sleep 0.02; done; fi\n'
            'fi\n'
            'if [[ "${RUN_NESTED_SIBLINGS:-0}" == 1 && "$*" == *rs-infra-ci* ]]; then\n'
            '  env REPORT_PRESERVE_MANAGER_REPORT=1 bash "$RS_INFRA_PROJECT_ROOT/.infra/bootstrap.sh" .infra/bin/coverage.sh --label A & child_a=$!\n'
            '  while [[ ! -e "$FIRST_CHILD_MARKER" ]]; do sleep 0.02; done\n'
            '  wait "$child_a"\n'
            '  env REPORT_PRESERVE_MANAGER_REPORT=1 bash "$RS_INFRA_PROJECT_ROOT/.infra/bootstrap.sh" .infra/bin/coverage.sh --label B\n'
            'fi\n'
            'if [[ "${RUN_NESTED_COVERAGE:-0}" == 1 && "$*" == *rs-infra-ci* ]]; then\n'
            '  if [[ -n "${NESTED_SEED_SYMLINK:-}" ]]; then ln -s "$NESTED_SEED_SYMLINK" "$RS_INFRA_PROJECT_ROOT/coverage.json"; touch "$RS_INFRA_PROJECT_ROOT/.coverage-link-created"; fi\n'
            '  bash "$RS_INFRA_PROJECT_ROOT/.infra/bootstrap.sh" .infra/bin/coverage.sh --nested; nested_status=$?\n'
            '  [[ "${NESTED_EXIT_STATUS_PROPAGATE:-0}" != 1 ]] || exit "$nested_status"\n'
            'fi\n'
            'if [[ "${RUN_NESTED_NO_REPORT:-0}" == 1 && "$*" == *rs-infra-ci* ]]; then\n'
            '  bash "$RS_INFRA_PROJECT_ROOT/.infra/bootstrap.sh" .infra/bin/coverage.sh --first\n'
            '  env REPORT_SKIP=1 bash "$RS_INFRA_PROJECT_ROOT/.infra/bootstrap.sh" .infra/bin/coverage.sh --second\n'
            'fi\n'
            'if [[ "${RUN_NESTED_INTERRUPT:-0}" == 1 && "$*" == *rs-infra-ci* ]]; then\n'
            '  bash "$RS_INFRA_PROJECT_ROOT/.infra/bootstrap.sh" .infra/bin/coverage.sh --first\n'
            '  bash "$RS_INFRA_PROJECT_ROOT/.infra/bootstrap.sh" .infra/bin/coverage.sh --interrupt 2> "${NESTED_STDERR_CAPTURE:-/dev/null}"\n'
            'fi\n'
            'if [[ "${MANAGER_REPORT_BEFORE_FAIL:-0}" == 1 && "${MANAGER_EXIT_STATUS:-0}" != 0 ]]; then printf "partial-report\\n" > "$RS_INFRA_PROJECT_ROOT/coverage.json"; fi\n'
            'exit "${MANAGER_EXIT_STATUS:-0}"\n', encoding="utf-8"
        )
        manager.chmod(0o755)
        call_log = root / "calls.log"
        env = os.environ.copy()
        env.update({
            "RS_INFRA_PROJECT_ROOT": str(project),
            "RS_INFRA_SHARED_ROOT": str(shared),
            "RS_INFRA_TOOLS_BIN": str(manager),
            "RS_INFRA_CACHE_DIR": str(root / "cache"),
            "CALL_LOG": str(call_log),
        })
        return project, env, call_log

    def run_coverage_entry(self, project: Path, env: dict[str, str], entrypoint: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(project / ".infra/bootstrap.sh"), f".infra/bin/{entrypoint}.sh", *args],
            env=env, capture_output=True, text=True, timeout=10,
        )

    def assert_coverage_scratch_clean(self, project: Path, call_log: Path) -> None:
        lines = call_log.read_text(encoding="utf-8").splitlines()
        build_dirs = [Path(line.split(":", 2)[1]) for line in lines
                      if line.startswith(("collect-build-dir:", "report-build-dir:"))]
        self.assertTrue(build_dirs, "coverage did not record its scratch directory")
        for build_dir in build_dirs:
            resolved = build_dir.resolve()
            self.assertFalse(resolved.is_relative_to(project.resolve()), "scratch directory must be outside the repository")
            self.assertFalse(build_dir.exists(), "the invocation scratch directory should be removed")

    def test_coverage_rejects_legacy_project_hook_flag_before_collection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-hook-") as temp:
            root = Path(temp)
            project, env, call_log = self.make_coverage_fixture(root)
            result = self.run_coverage_entry(project, env, "coverage", "--check-project-files")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("unsupported legacy option --check-project-files", result.stderr)
            self.assertFalse(call_log.exists(), "legacy option must be rejected before collection")
            self.assertFalse((project / "target/infra/coverage-run.lock").exists())

    def test_coverage_lock_conflict_preserves_report_and_blocks_collection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-conflict-") as temp:
            root = Path(temp)
            project, env, call_log = self.make_coverage_fixture(root)
            report = project / "coverage.json"
            report.write_text("keep-me\n", encoding="utf-8")
            lock = project / "target/infra/coverage-run.lock"
            lock.mkdir(parents=True)
            (lock / "pid").write_text("99999999\n", encoding="utf-8")
            result = self.run_coverage_entry(project, env, "coverage")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(str(lock), result.stderr)
            self.assertEqual(report.read_text(encoding="utf-8"), "keep-me\n")
            self.assertFalse(call_log.exists())
            self.assertTrue(lock.is_dir())

    def test_coverage_transaction_restores_old_report_before_output_and_keeps_new_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-recovery-") as temp:
            root = Path(temp)
            project, env, call_log = self.make_coverage_fixture(root)
            report = project / "coverage.json"
            report.write_text("old-report\n", encoding="utf-8")
            failed_collection = self.run_coverage_entry(project, env | {"MANAGER_EXIT_STATUS": "23"}, "coverage")
            self.assertEqual(failed_collection.returncode, 23, failed_collection.stdout + failed_collection.stderr)
            self.assertEqual(report.read_text(encoding="utf-8"), "old-report\n")
            self.assert_coverage_scratch_clean(project, call_log)
            failed_generation = self.run_coverage_entry(project, env | {"REPORT_FAIL": "31"}, "coverage")
            self.assertEqual(failed_generation.returncode, 31, failed_generation.stdout + failed_generation.stderr)
            self.assertEqual(report.read_text(encoding="utf-8"), "old-report\n")
            self.assert_coverage_scratch_clean(project, call_log)
            failed_collection_with_output = self.run_coverage_entry(
                project, env | {"MANAGER_EXIT_STATUS": "23", "MANAGER_REPORT_BEFORE_FAIL": "1"}, "coverage"
            )
            self.assertEqual(failed_collection_with_output.returncode, 23, failed_collection_with_output.stdout + failed_collection_with_output.stderr)
            self.assertEqual(report.read_text(encoding="utf-8"), "partial-report\n")
            self.assert_coverage_scratch_clean(project, call_log)
            self.assertFalse((project / "target/infra/coverage-run.lock").exists())

    def test_coverage_parent_setup_failures_roll_back_and_retry(self) -> None:
        for entrypoint in ("coverage", "ci-check"):
            for failure in ("mktemp", "parent-pid", "term", "mkdir-term", "owner-term"):
                with self.subTest(entrypoint=entrypoint, failure=failure), tempfile.TemporaryDirectory(
                    prefix="bootstrap-coverage-setup-failure-"
                ) as temp:
                    root = Path(temp)
                    project, env, call_log = self.make_coverage_fixture(root)
                    report = project / "coverage.json"
                    report.write_text("old-report\n", encoding="utf-8")
                    wrapper_dir = root / "fault-bin"
                    wrapper_dir.mkdir()
                    real_mktemp = shutil.which("mktemp")
                    assert real_mktemp is not None
                    real_mkdir = shutil.which("mkdir")
                    assert real_mkdir is not None
                    ready = root / "mktemp-ready"
                    release = root / "mktemp-release"
                    wrapper = wrapper_dir / "mktemp"
                    wrapper.write_text(
                        "#!/usr/bin/env bash\n"
                        'target="${@: -1}"\n'
                        'case "$target" in\n'
                        '  */coverage-run.lock/transaction.XXXXXX)\n'
                        '    case "${SETUP_FAULT:-}" in\n'
                        '      mktemp) exit 73 ;;\n'
                        '      parent-pid) dir=$("$REAL_MKTEMP" "$@"); mkdir "$dir/parent-pid"; printf "%s\\n" "$dir"; exit 0 ;;\n'
                        '      term) dir=$("$REAL_MKTEMP" "$@"); touch "$SETUP_READY"; while [[ ! -e "$SETUP_RELEASE" ]]; do sleep 0.02; done; printf "%s\\n" "$dir"; exit 0 ;;\n'
                        '    esac\n'
                        '    ;;\n'
                        'esac\n'
                        'exec "$REAL_MKTEMP" "$@"\n', encoding="utf-8"
                    )
                    wrapper.chmod(0o755)
                    mkdir_wrapper = wrapper_dir / "mkdir"
                    mkdir_wrapper.write_text(
                        "#!/usr/bin/env bash\n"
                        'target="${@: -1}"\n'
                        '"$REAL_MKDIR" "$@" || exit $?\n'
                        'if [[ "${SETUP_FAULT:-}" == mkdir-term && "$target" == */coverage-run.lock ]]; then\n'
                        '  touch "$SETUP_READY"\n'
                        '  while [[ ! -e "$SETUP_RELEASE" ]]; do sleep 0.02; done\n'
                        'fi\n', encoding="utf-8"
                    )
                    mkdir_wrapper.chmod(0o755)
                    fault_env = env | {
                        "PATH": f"{wrapper_dir}{os.pathsep}{env['PATH']}",
                        "REAL_MKTEMP": real_mktemp,
                        "REAL_MKDIR": real_mkdir,
                        "SETUP_FAULT": failure,
                        "SETUP_READY": str(ready),
                        "SETUP_RELEASE": str(release),
                    }
                    debug_env = root / "ownership-debug-env"
                    debug_env.write_text(
                        "set -T\n"
                        "trap '\n"
                        "  if [[ \"${INJECT_OWNERSHIP_TERM:-}\" == \"$BASH_COMMAND\" ]]; then\n"
                        "    unset INJECT_OWNERSHIP_TERM\n"
                        "    kill -TERM \"$BASHPID\"\n"
                        "  fi\n"
                        "' DEBUG\n",
                        encoding="utf-8",
                    )
                    lock = project / "target/infra/coverage-run.lock"
                    command = ["bash", str(project / ".infra/bootstrap.sh"), f".infra/bin/{entrypoint}.sh"]
                    if failure in {"term", "mkdir-term"}:
                        process = subprocess.Popen(command, env=fault_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                        try:
                            deadline = time.time() + 5
                            while time.time() < deadline and not ready.exists() and process.poll() is None:
                                time.sleep(0.02)
                            self.assertTrue(ready.exists(), f"{failure} wrapper did not reach its barrier")
                            process.send_signal(signal_module.SIGTERM)
                            release.touch()
                            stdout, stderr = process.communicate(timeout=10)
                            self.assertEqual(process.returncode, 143, stdout + stderr)
                        finally:
                            release.touch()
                            if process.poll() is None:
                                process.kill()
                                process.wait(timeout=5)
                    else:
                        if failure == "owner-term":
                            fault_env |= {
                                "BASH_ENV": str(debug_env),
                                "INJECT_OWNERSHIP_TERM": "coverage_lock_owned=true",
                            }
                        failed = subprocess.run(command, env=fault_env, capture_output=True, text=True, timeout=10)
                        if failure == "owner-term":
                            self.assertEqual(failed.returncode, 143, failed.stdout + failed.stderr)
                        else:
                            self.assertNotEqual(failed.returncode, 0, failed.stdout + failed.stderr)
                            expected = "transaction directory" if failure == "mktemp" else "transaction owner"
                            self.assertIn(expected, failed.stderr)
                    self.assertEqual(report.read_text(encoding="utf-8"), "old-report\n")
                    self.assertFalse(lock.exists(), stderr if failure == "term" else "")
                    self.assertFalse(call_log.exists(), "setup failure must happen before collectors, report writers, hooks, and cleanup")

                    retry = self.run_coverage_entry(project, env, entrypoint)
                    self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                    self.assertEqual(
                        report.read_text(encoding="utf-8"),
                        "fresh-report\n" if entrypoint == "coverage" else "old-report\n",
                    )
                    self.assertFalse(lock.exists())
                    calls = call_log.read_text(encoding="utf-8")
                    if entrypoint == "ci-check":
                        self.assertIn("manager:", calls)
                    else:
                        self.assertIn("report:", calls)

    def test_mktemp_allocation_handoff_survives_process_group_term(self) -> None:
        for entrypoint, allocation in (
            ("coverage", "transaction"),
            ("ci-check", "transaction"),
            ("coverage", "parent-backup"),
            ("ci-check", "parent-backup"),
            ("ci-check", "child-backup"),
        ):
            with self.subTest(entrypoint=entrypoint, allocation=allocation), tempfile.TemporaryDirectory(
                prefix="bootstrap-mktemp-handoff-"
            ) as temp:
                root = Path(temp)
                project, env, call_log = self.make_coverage_fixture(root)
                report = project / "coverage.json"
                report.write_text("old-report\n", encoding="utf-8")
                wrapper_dir = root / "wrapper"
                wrapper_dir.mkdir()
                ready, release = root / "ready", root / "release"
                wrapper = wrapper_dir / "mktemp"
                real_mktemp = shutil.which("mktemp")
                assert real_mktemp is not None
                wrapper.write_text(
                    "#!/usr/bin/env bash\n"
                    'template="${@: -1}"\n'
                    'case "$template" in\n'
                    '  */transaction.XXXXXX) kind=transaction ;;\n'
                    '  */.coverage-run.XXXXXX) kind=parent-backup ;;\n'
                    '  *) kind=other ;;\n'
                    'esac\n'
                    'if [[ "$MK_TEMP_BARRIER_KIND" == child-backup && "$kind" == parent-backup ]]; then\n'
                    '  if [[ ! -e "$MK_CHILD_BARRIER_SEEN" ]]; then path=$("$REAL_MKTEMP" "$@") || exit $?; touch "$MK_CHILD_BARRIER_SEEN"; printf "%s\\n" "$path"; exit 0; fi\n'
                    '  kind=child-backup\n'
                    'fi\n'
                    'if [[ "$kind" == "$MK_TEMP_BARRIER_KIND" ]]; then\n'
                    '  path=$("$REAL_MKTEMP" "$@") || exit $?\n'
                    '  touch "$MK_TEMP_READY"\n'
                    '  while [[ ! -e "$MK_TEMP_RELEASE" ]]; do sleep 0.02; done\n'
                    '  printf "%s\\n" "$path"\n'
                    'else exec "$REAL_MKTEMP" "$@"; fi\n', encoding="utf-8"
                )
                wrapper.chmod(0o755)
                run_env = env | {
                    "PATH": f"{wrapper_dir}{os.pathsep}{env['PATH']}",
                    "REAL_MKTEMP": real_mktemp,
                    "MK_TEMP_READY": str(ready),
                    "MK_TEMP_RELEASE": str(release),
                    "MK_TEMP_BARRIER_KIND": "child-backup" if allocation == "child-backup" else allocation,
                }
                if allocation == "child-backup":
                    run_env["RUN_NESTED_COVERAGE"] = "1"
                    run_env["NESTED_SEED_SYMLINK"] = "nested-missing-report.json"
                    # Child backup is the second report allocation in the run.
                    marker = root / "seen-parent-backup"
                    run_env["MK_CHILD_BARRIER_SEEN"] = str(marker)
                if allocation in {"parent-backup", "child-backup"}:
                    run_env["RUN_NESTED_COVERAGE"] = "1" if allocation == "child-backup" else run_env.get("RUN_NESTED_COVERAGE", "0")
                command = ["bash", str(project / ".infra/bootstrap.sh"), f".infra/bin/{entrypoint}.sh"]
                process = subprocess.Popen(command, env=run_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           text=True, start_new_session=True)
                try:
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline and not ready.exists() and process.poll() is None:
                        time.sleep(0.02)
                    self.assertTrue(ready.exists(), "mktemp wrapper did not reach post-creation barrier")
                    os.killpg(process.pid, signal_module.SIGTERM)
                    release.touch()
                    stdout, stderr = process.communicate(timeout=10)
                    self.assertEqual(process.returncode, 143, stdout + stderr)
                finally:
                    release.touch()
                    if process.poll() is None:
                        os.killpg(process.pid, signal_module.SIGKILL)
                        process.wait(timeout=5)
                lock = project / "target/infra/coverage-run.lock"
                if not report.exists() and (lock / "backup-path").is_file():
                    recoverable_backup = Path((lock / "backup-path").read_text(encoding="utf-8").strip())
                    self.assertTrue(recoverable_backup.is_file())
                    os.replace(recoverable_backup, report)
                    recoverable_backup.parent.rmdir()
                self.assertEqual(report.read_text(encoding="utf-8"), "old-report\n")
                self.assertEqual(list(project.glob(".coverage-run.*")), [])
                if allocation == "transaction":
                    self.assertFalse(lock.exists(), stderr)
                    self.assertFalse(call_log.exists())
                else:
                    self.assertTrue(lock.is_dir())
                    self.assertEqual(call_log.exists(), allocation == "child-backup")
                    shutil.rmtree(lock)
                retry = self.run_coverage_entry(project, env, entrypoint)
                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)

    def test_top_level_coverage_recovers_symlink_directory_entries(self) -> None:
        for link_kind, target_name, target_exists in (
            ("valid", "report-data.json", True),
            ("dangling", "missing-report.json", False),
        ):
            for new_report in (False, True):
                with self.subTest(link_kind=link_kind, new_report=new_report), tempfile.TemporaryDirectory(
                    prefix="bootstrap-coverage-symlink-"
                ) as temp:
                    root = Path(temp)
                    project, env, _ = self.make_coverage_fixture(root)
                    report = project / "coverage.json"
                    target = project / target_name
                    if target_exists:
                        target.write_text("target-bytes\n", encoding="utf-8")
                    report.symlink_to(target_name)
                    run_env = env | ({"REPORT_SKIP": "1"} if not new_report else {})
                    result = self.run_coverage_entry(project, run_env, "coverage")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    if new_report:
                        self.assertFalse(report.is_symlink())
                        self.assertEqual(report.read_text(encoding="utf-8"), "fresh-report\n")
                    else:
                        self.assertTrue(report.is_symlink())
                        self.assertEqual(os.readlink(report), target_name)
                        self.assertEqual(target.exists(), target_exists)
                        if target_exists:
                            self.assertEqual(target.read_text(encoding="utf-8"), "target-bytes\n")
                    self.assertFalse((project / "target/infra/coverage-run.lock").exists())
                    self.assertEqual(list(project.glob(".coverage-run.*")), [])

    def test_top_level_coverage_preserves_failure_status_when_restoring_symlink(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-symlink-failure-") as temp:
            root = Path(temp)
            project, env, _ = self.make_coverage_fixture(root)
            report = project / "coverage.json"
            target = project / "target-data.json"
            target.write_text("preserve\n", encoding="utf-8")
            report.symlink_to(target.name)
            result = self.run_coverage_entry(project, env | {"REPORT_FAIL": "23"}, "coverage")
            self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
            self.assertTrue(report.is_symlink())
            self.assertEqual(os.readlink(report), target.name)
            self.assertEqual(target.read_text(encoding="utf-8"), "preserve\n")
            self.assertFalse((project / "target/infra/coverage-run.lock").exists())

    def test_nested_coverage_recovers_symlink_directory_entries(self) -> None:
        for link_kind, target_name, target_exists in (
            ("valid", "nested-data.json", True),
            ("dangling", "nested-missing.json", False),
        ):
            for new_report in (False, True):
                with self.subTest(link_kind=link_kind, new_report=new_report), tempfile.TemporaryDirectory(
                    prefix="bootstrap-nested-coverage-symlink-"
                ) as temp:
                    root = Path(temp)
                    project, env, _ = self.make_coverage_fixture(root)
                    target = project / target_name
                    if target_exists:
                        target.write_text("nested-target\n", encoding="utf-8")
                    report = project / "coverage.json"
                    nested_env = env | {"RUN_NESTED_COVERAGE": "1", "NESTED_SEED_SYMLINK": target_name}
                    if not new_report:
                        nested_env["REPORT_SKIP"] = "1"
                    result = self.run_coverage_entry(project, nested_env, "ci-check", "--dry-run")
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    if new_report:
                        self.assertFalse(report.is_symlink())
                        self.assertEqual(report.read_text(encoding="utf-8"), "fresh-report\n")
                    else:
                        self.assertTrue(report.is_symlink())
                        self.assertEqual(os.readlink(report), target_name)
                        self.assertEqual(target.exists(), target_exists)
                        if target_exists:
                            self.assertEqual(target.read_text(encoding="utf-8"), "nested-target\n")
                    self.assertFalse((project / "target/infra/coverage-run.lock").exists())
                    self.assertEqual(list(project.glob(".coverage-run.*")), [])

    def test_nested_coverage_preserves_failure_status_while_restoring_symlinks(self) -> None:
        for target_name, target_exists in (("nested-failure-target.json", True), ("nested-failure-missing.json", False)):
            with self.subTest(target_name=target_name), tempfile.TemporaryDirectory(
                prefix="bootstrap-nested-coverage-symlink-failure-"
            ) as temp:
                root = Path(temp)
                project, env, _ = self.make_coverage_fixture(root)
                target = project / target_name
                if target_exists:
                    target.write_text("nested-preserve\n", encoding="utf-8")
                nested_env = env | {
                    "RUN_NESTED_COVERAGE": "1",
                    "NESTED_SEED_SYMLINK": target_name,
                    "NESTED_EXIT_STATUS_PROPAGATE": "1",
                    "REPORT_FAIL": "23",
                }
                result = self.run_coverage_entry(project, nested_env, "ci-check", "--dry-run")
                self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
                report = project / "coverage.json"
                self.assertTrue(report.is_symlink())
                self.assertEqual(os.readlink(report), target_name)
                self.assertEqual(target.exists(), target_exists)
                if target_exists:
                    self.assertEqual(target.read_text(encoding="utf-8"), "nested-preserve\n")
                self.assertFalse((project / "target/infra/coverage-run.lock").exists())
                self.assertEqual(list(project.glob(".coverage-run.*")), [])

    def test_coverage_collects_without_project_callback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-no-hook-") as temp:
            root = Path(temp)
            project, env, call_log = self.make_coverage_fixture(root)
            external_input_dir = root / "external-input-build-dir"
            external_input_dir.mkdir()
            env["CARGO_LLVM_COV_TARGET_DIR"] = str(external_input_dir)
            env["CARGO_LLVM_COV_BUILD_DIR"] = str(external_input_dir)
            result = self.run_coverage_entry(project, env, "coverage", "--plain")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((project / "coverage.json").read_text(encoding="utf-8"), "fresh-report\n")
            build_dirs = [line.split(":", 1)[1].split(":") for line in call_log.read_text(encoding="utf-8").splitlines()
                          if line.startswith(("collect-build-dir:", "report-build-dir:"))]
            self.assertEqual(len(build_dirs), 2)
            self.assertEqual(build_dirs[0][0], build_dirs[0][1])
            self.assertEqual(build_dirs[1][0], build_dirs[1][1])
            self.assertEqual(build_dirs[0][0], build_dirs[1][0])
            self.assertNotEqual(Path(build_dirs[0][0]).resolve(), project.resolve())
            self.assertNotEqual(Path(build_dirs[0][0]).resolve(), external_input_dir.resolve())
            self.assertFalse(Path(build_dirs[0][0]).exists(), "the invocation scratch directory should be removed")
            call_log.unlink()
            rejected = self.run_coverage_entry(project, env, "coverage", "--check-project-files")
            self.assertEqual(rejected.returncode, 2)
            self.assertIn("unsupported legacy option --check-project-files", rejected.stderr)
            self.assertFalse(call_log.exists())

    def test_coverage_scratch_cleanup_failure_is_reported_and_preserves_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-rm-failure-") as temp:
            root = Path(temp)
            project, env, call_log = self.make_coverage_fixture(root)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            real_rm = shutil.which("rm")
            self.assertIsNotNone(real_rm)
            rm = bin_dir / "rm"
            rm.write_text(
                "#!/usr/bin/env bash\n"
                'for arg in "$@"; do\n'
                '  if [[ "$arg" == /tmp/rs-infra-coverage.* ]]; then\n'
                '    echo "injected rm failure for $arg" >&2\n'
                '    exit 73\n'
                '  fi\n'
                'done\n'
                'exec "$REAL_RM" "$@"\n',
                encoding="utf-8",
            )
            rm.chmod(0o755)
            result = self.run_coverage_entry(project, env | {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "REAL_RM": str(real_rm),
            }, "coverage")

            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("unable to remove temporary coverage build directory", result.stderr)
            build_dirs = [Path(line.split(":", 2)[1]) for line in call_log.read_text(encoding="utf-8").splitlines()
                          if line.startswith(("collect-build-dir:", "report-build-dir:"))]
            self.assertTrue(build_dirs)
            scratch = build_dirs[0]
            self.assertIn(str(scratch), result.stderr)
            self.assertTrue(scratch.is_dir(), "failed cleanup must preserve the residual directory")
            self.assertEqual((project / "coverage.json").read_text(encoding="utf-8"), "fresh-report\n")
            self.assertFalse((project / "target/infra/coverage-run.lock").exists())
            shutil.rmtree(scratch)

    def test_ci_check_holds_transaction_for_nested_coverage_and_competitors_fail_fast(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-ci-coverage-lock-") as temp:
            root = Path(temp)
            project, env, call_log = self.make_coverage_fixture(root)
            env["RUN_NESTED_COVERAGE"] = "1"
            ci = self.run_coverage_entry(project, env, "ci-check", "--dry-run")
            self.assertEqual(ci.returncode, 0, ci.stdout + ci.stderr)
            lines = call_log.read_text(encoding="utf-8").splitlines()
            self.assertTrue(any(line.startswith("manager:") and "rs-infra-ci" in line and line.endswith(":locked") for line in lines))
            self.assertIn("cleanup:0", lines)
            self.assertFalse((project / "target/infra/coverage-run.lock").exists())

            call_log.unlink()
            failed_ci = self.run_coverage_entry(project, env | {"MANAGER_EXIT_STATUS": "23"}, "ci-check")
            self.assertEqual(failed_ci.returncode, 23, failed_ci.stdout + failed_ci.stderr)
            self.assertIn("cleanup:23", call_log.read_text(encoding="utf-8").splitlines())
            self.assertFalse((project / "target/infra/coverage-run.lock").exists())

            call_log.unlink()
            report = project / "coverage.json"
            report.write_text("unchanged\n", encoding="utf-8")
            lock = project / "target/infra/coverage-run.lock"
            lock.mkdir(parents=True)
            owner = str(os.getpid())
            (lock / "pid").write_text(f"{owner}\n", encoding="utf-8")
            transaction = lock / "transaction.active"
            transaction.mkdir()
            (transaction / "parent-pid").write_text(f"{owner}\n", encoding="utf-8")
            cleanup_env = root / "preloaded-cleanup-env"
            cleanup_env.write_text(
                'cleanup_build_artifacts() { local status=$?; printf "cleanup:%s\\n" "$status" >> "$CALL_LOG"; return "$status"; }\n',
                encoding="utf-8",
            )
            blocked_ci = self.run_coverage_entry(project, env | {"BASH_ENV": str(cleanup_env)}, "ci-check")
            self.assertNotEqual(blocked_ci.returncode, 0)
            self.assertIn(str(lock), blocked_ci.stderr)
            self.assertEqual(report.read_text(encoding="utf-8"), "unchanged\n")
            self.assertFalse(call_log.exists(), "a failed lock acquirer must not clean build artifacts")
            self.assertEqual((lock / "pid").read_text(encoding="utf-8"), f"{owner}\n")
            self.assertEqual((transaction / "parent-pid").read_text(encoding="utf-8"), f"{owner}\n")
            self.assertTrue(lock.is_dir())
            self.assertTrue(transaction.is_dir())

    def test_nested_coverage_children_serialize_before_touching_report(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-nested-coverage-siblings-") as temp:
            root = Path(temp)
            project, env, call_log = self.make_coverage_fixture(root)
            report = project / "coverage.json"
            report.write_text("parent-report\n", encoding="utf-8")
            marker = root / "first-child-entered"
            release = root / "release-first-child"
            child_env = env | {
                "RUN_NESTED_SIBLINGS": "1",
                "FIRST_CHILD_MARKER": str(marker),
                "RELEASE_FIRST_CHILD": str(release),
            }
            parent = subprocess.Popen(
                ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/ci-check.sh"],
                env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.time() + 5
                while time.time() < deadline and not marker.exists():
                    if parent.poll() is not None:
                        break
                    time.sleep(0.02)
                self.assertTrue(marker.exists(), "first nested child did not enter its collector")
                lock = project / "target/infra/coverage-run.lock"
                owner = (lock / "pid").read_text(encoding="utf-8").strip()
                self.assertEqual(owner, str(parent.pid))
                transaction_dir = next(lock.glob("transaction.*"))
                child_lock = transaction_dir / "child-run.lock"
                self.assertTrue(child_lock.is_dir())
                competing = subprocess.run(
                    ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/coverage.sh", "--label", "B"],
                    env=child_env | {
                        "RS_INFRA_COVERAGE_LOCK_OWNER_PID": owner,
                        "RS_INFRA_COVERAGE_TRANSACTION_ID": transaction_dir.name,
                    },
                    capture_output=True, text=True, timeout=5,
                )
                self.assertNotEqual(competing.returncode, 0)
                self.assertIn(str(child_lock), competing.stderr)
                self.assertEqual(report.read_text(encoding="utf-8"), "child-A\n")
                self.assertEqual((lock / "pid").read_text(encoding="utf-8").strip(), owner)
                self.assertTrue(child_lock.is_dir())
                release.touch()
                stdout, stderr = parent.communicate(timeout=10)
                self.assertEqual(parent.returncode, 0, stdout + stderr + call_log.read_text(encoding="utf-8"))
                self.assertEqual(report.read_text(encoding="utf-8"), "child-B\n")
                self.assertFalse(lock.exists())
                calls = call_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(sum(line.startswith("report:") for line in calls), 2)
            finally:
                release.touch()
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)

    def test_stale_child_cannot_join_replacement_parent_transaction(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-parent-handoff-") as temp:
            root = Path(temp)
            project, env, _ = self.make_coverage_fixture(root)
            lock = project / "target/infra/coverage-run.lock"
            parent_a_marker = root / "parent-a-entered"
            parent_a_release = root / "parent-a-release"
            parent_a_env = env | {"BLOCK_MARKER": str(parent_a_marker), "BLOCK_RELEASE": str(parent_a_release)}
            parent_a = subprocess.Popen(
                ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/coverage.sh"],
                env=parent_a_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            child_marker = root / "stale-child-at-admission"
            child_release = root / "release-stale-child"
            parent_b_marker = root / "parent-b-entered"
            parent_b_release = root / "parent-b-release"
            try:
                deadline = time.time() + 5
                while time.time() < deadline and not parent_a_marker.exists():
                    if parent_a.poll() is not None:
                        break
                    time.sleep(0.02)
                self.assertTrue(parent_a_marker.exists(), "parent A did not enter its collector")
                old_transaction = next(lock.glob("transaction.*"))
                old_owner = (lock / "pid").read_text(encoding="utf-8").strip()

                mkdir_wrapper_dir = root / "stale-child-bin"
                mkdir_wrapper_dir.mkdir()
                real_mkdir = shutil.which("mkdir")
                assert real_mkdir is not None
                mkdir_wrapper = mkdir_wrapper_dir / "mkdir"
                mkdir_wrapper.write_text(
                    "#!/usr/bin/env bash\n"
                    'target="${@: -1}"\n'
                    'if [[ "$target" == */child-run.lock && -n "${STALE_CHILD_MARKER:-}" ]]; then '
                    'touch "$STALE_CHILD_MARKER"; while [[ ! -e "$STALE_CHILD_RELEASE" ]]; do sleep 0.02; done; fi\n'
                    'exec "$REAL_MKDIR" "$@"\n', encoding="utf-8"
                )
                mkdir_wrapper.chmod(0o755)
                stale_env = env | {
                    "PATH": f"{mkdir_wrapper_dir}{os.pathsep}{env['PATH']}",
                    "REAL_MKDIR": real_mkdir,
                    "STALE_CHILD_MARKER": str(child_marker),
                    "STALE_CHILD_RELEASE": str(child_release),
                    "RS_INFRA_COVERAGE_LOCK_OWNER_PID": old_owner,
                    "RS_INFRA_COVERAGE_TRANSACTION_ID": old_transaction.name,
                }
                stale_child = subprocess.Popen(
                    ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/coverage.sh"],
                    env=stale_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                deadline = time.time() + 5
                while time.time() < deadline and not child_marker.exists():
                    if stale_child.poll() is not None:
                        break
                    time.sleep(0.02)
                self.assertTrue(child_marker.exists(), "stale child did not stop at the admission barrier")

                parent_a_release.touch()
                a_stdout, a_stderr = parent_a.communicate(timeout=10)
                self.assertEqual(parent_a.returncode, 0, a_stdout + a_stderr)
                self.assertFalse(lock.exists())

                parent_b_env = env | {"BLOCK_MARKER": str(parent_b_marker), "BLOCK_RELEASE": str(parent_b_release)}
                parent_b = subprocess.Popen(
                    ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/coverage.sh"],
                    env=parent_b_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                deadline = time.time() + 5
                while time.time() < deadline and not parent_b_marker.exists():
                    if parent_b.poll() is not None:
                        break
                    time.sleep(0.02)
                self.assertTrue(parent_b_marker.exists(), "parent B did not acquire its collector")
                b_transaction = next(lock.glob("transaction.*"))
                b_owner = (lock / "pid").read_text(encoding="utf-8").strip()
                b_backup = Path((lock / "backup-path").read_text(encoding="utf-8").strip())
                backup_before = b_backup.read_bytes()

                child_release.touch()
                stale_stdout, stale_stderr = stale_child.communicate(timeout=10)
                self.assertNotEqual(stale_child.returncode, 0, stale_stdout + stale_stderr)
                self.assertIn(str(old_transaction / "child-run.lock"), stale_stderr)
                self.assertEqual((lock / "pid").read_text(encoding="utf-8").strip(), b_owner)
                self.assertTrue(b_transaction.is_dir())
                self.assertFalse((b_transaction / "child-run.lock").exists())
                self.assertEqual(b_backup.read_bytes(), backup_before)

                parent_b_release.touch()
                b_stdout, b_stderr = parent_b.communicate(timeout=10)
                self.assertEqual(parent_b.returncode, 0, b_stdout + b_stderr)
                self.assertEqual((project / "coverage.json").read_text(encoding="utf-8"), "fresh-report\n")
                self.assertFalse(lock.exists())
                retry = self.run_coverage_entry(project, env, "coverage")
                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                self.assertFalse(lock.exists())
            finally:
                parent_a_release.touch()
                child_release.touch()
                if parent_a.poll() is None:
                    parent_a.kill()
                    parent_a.wait(timeout=5)
                if "stale_child" in locals() and stale_child.poll() is None:
                    stale_child.kill()
                    stale_child.wait(timeout=5)
                if "parent_b" in locals() and parent_b.poll() is None:
                    parent_b_release.touch()
                    parent_b.kill()
                    parent_b.wait(timeout=5)

    def test_coverage_pid_metadata_write_failures_remove_early_locks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-pid-write-") as temp:
            root = Path(temp)
            project, env, call_log = self.make_coverage_fixture(root)
            wrapper_dir = root / "bin"
            wrapper_dir.mkdir()
            real_mkdir = shutil.which("mkdir")
            assert real_mkdir is not None
            wrapper = wrapper_dir / "mkdir"
            wrapper.write_text(
                "#!/usr/bin/env bash\n"
                'target="${@: -1}"\n'
                '"$REAL_MKDIR" "$@" || exit $?\n'
                'case "$target" in\n'
                '  */coverage-run.lock) [[ "${FAIL_PID_LEVEL:-}" != parent ]] || "$REAL_MKDIR" "$target/pid" ;;\n'
                '  */child-run.lock) [[ "${FAIL_PID_LEVEL:-}" != child ]] || "$REAL_MKDIR" "$target/pid" ;;\n'
                'esac\n', encoding="utf-8"
            )
            wrapper.chmod(0o755)
            failing_env = env | {"PATH": f"{wrapper_dir}{os.pathsep}{env['PATH']}", "REAL_MKDIR": real_mkdir}
            lock = project / "target/infra/coverage-run.lock"
            bash_env = root / "bash-env"
            bash_env.write_text(
                'printf() {\n'
                '  if [[ "${FAIL_PID_WRITE:-}" == empty && "$1" == "%s\\n" && "$2" == "$$" ]]; then return 1; fi\n'
                '  if [[ "${FAIL_PID_WRITE:-}" == partial && "$1" == "%s\\n" && "$2" == "$$" ]]; then builtin printf %s "${2:0:1}"; return 1; fi\n'
                '  builtin printf "$@"\n'
                '}\nexport -f printf\n', encoding="utf-8"
            )
            for entrypoint in ("coverage", "ci-check"):
                for write_failure in ("directory", "empty", "partial"):
                    with self.subTest(entrypoint=entrypoint, write_failure=write_failure):
                        write_env = failing_env | {"BASH_ENV": str(bash_env)}
                        if write_failure == "directory":
                            write_env["FAIL_PID_LEVEL"] = "parent"
                        else:
                            write_env["FAIL_PID_WRITE"] = write_failure
                        parent_failure = self.run_coverage_entry(project, write_env, entrypoint)
                        self.assertNotEqual(parent_failure.returncode, 0)
                        self.assertIn("unable to write coverage lock owner", parent_failure.stderr)
                        self.assertFalse(lock.exists(), parent_failure.stderr)
                        self.assertFalse(call_log.exists())
                        retry = self.run_coverage_entry(project, env, entrypoint)
                        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                        self.assertFalse(lock.exists())
                        call_log.unlink(missing_ok=True)

            marker = root / "parent-entered"
            release = root / "parent-release"
            parent = subprocess.Popen(
                ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/coverage.sh"],
                env=env | {"BLOCK_MARKER": str(marker), "BLOCK_RELEASE": str(release)},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.time() + 5
                while time.time() < deadline and not marker.exists():
                    if parent.poll() is not None:
                        break
                    time.sleep(0.02)
                self.assertTrue(marker.exists(), "parent collector did not start")
                owner = (lock / "pid").read_text(encoding="utf-8").strip()
                transaction_id = next(lock.glob("transaction.*")).name
                child_failure = self.run_coverage_entry(
                    project,
                    failing_env | {
                        "FAIL_PID_LEVEL": "child",
                        "RS_INFRA_COVERAGE_LOCK_OWNER_PID": owner,
                        "RS_INFRA_COVERAGE_TRANSACTION_ID": transaction_id,
                    },
                    "coverage",
                )
                self.assertNotEqual(child_failure.returncode, 0)
                self.assertIn("unable to write nested coverage lock owner", child_failure.stderr)
                self.assertFalse((lock / transaction_id / "child-run.lock").exists(), child_failure.stderr)
                self.assertEqual((lock / "pid").read_text(encoding="utf-8").strip(), owner)
                release.touch()
                stdout, stderr = parent.communicate(timeout=10)
                self.assertEqual(parent.returncode, 0, stdout + stderr)
                self.assertFalse(lock.exists())
            finally:
                release.touch()
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)

    def test_nested_coverage_term_during_child_slot_mkdir_rolls_back_only_child(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-child-mkdir-term-") as temp:
            root = Path(temp)
            project, env, _ = self.make_coverage_fixture(root)
            parent_marker = root / "parent-entered"
            parent_release = root / "parent-release"
            parent = subprocess.Popen(
                ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/coverage.sh"],
                env=env | {"BLOCK_MARKER": str(parent_marker), "BLOCK_RELEASE": str(parent_release)},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            wrapper_dir = root / "fault-bin"
            wrapper_dir.mkdir()
            real_mkdir = shutil.which("mkdir")
            assert real_mkdir is not None
            ready = root / "child-mkdir-ready"
            release = root / "child-mkdir-release"
            wrapper = wrapper_dir / "mkdir"
            wrapper.write_text(
                "#!/usr/bin/env bash\n"
                'target="${@: -1}"\n'
                '"$REAL_MKDIR" "$@" || exit $?\n'
                'if [[ "$target" == */child-run.lock ]]; then\n'
                '  touch "$CHILD_MKDIR_READY"\n'
                '  while [[ ! -e "$CHILD_MKDIR_RELEASE" ]]; do sleep 0.02; done\n'
                'fi\n', encoding="utf-8"
            )
            wrapper.chmod(0o755)
            child_env = env | {
                "PATH": f"{wrapper_dir}{os.pathsep}{env['PATH']}",
                "REAL_MKDIR": real_mkdir,
                "CHILD_MKDIR_READY": str(ready),
                "CHILD_MKDIR_RELEASE": str(release),
            }
            child = None
            try:
                deadline = time.time() + 5
                while time.time() < deadline and not parent_marker.exists() and parent.poll() is None:
                    time.sleep(0.02)
                self.assertTrue(parent_marker.exists(), "parent collector did not start")
                lock = project / "target/infra/coverage-run.lock"
                owner = (lock / "pid").read_text(encoding="utf-8").strip()
                transaction_id = next(lock.glob("transaction.*")).name
                child_env |= {
                    "RS_INFRA_COVERAGE_LOCK_OWNER_PID": owner,
                    "RS_INFRA_COVERAGE_TRANSACTION_ID": transaction_id,
                }
                child = subprocess.Popen(
                    ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/coverage.sh"],
                    env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                deadline = time.time() + 5
                while time.time() < deadline and not ready.exists() and child.poll() is None:
                    time.sleep(0.02)
                self.assertTrue(ready.exists(), "child mkdir wrapper did not reach its barrier")
                child.send_signal(signal_module.SIGTERM)
                release.touch()
                stdout, stderr = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 143, stdout + stderr)
                self.assertFalse((lock / transaction_id / "child-run.lock").exists(), stderr)
                self.assertEqual((lock / "pid").read_text(encoding="utf-8").strip(), owner)
                parent_release.touch()
                parent_stdout, parent_stderr = parent.communicate(timeout=10)
                self.assertEqual(parent.returncode, 0, parent_stdout + parent_stderr)
                self.assertFalse(lock.exists())
            finally:
                release.touch()
                parent_release.touch()
                if child is not None and child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)

    def test_nested_coverage_term_between_mkdir_result_and_owner_registration(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-child-owner-term-") as temp:
            root = Path(temp)
            project, env, _ = self.make_coverage_fixture(root)
            parent_marker = root / "parent-entered"
            parent_release = root / "parent-release"
            parent = subprocess.Popen(
                ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/coverage.sh"],
                env=env | {"BLOCK_MARKER": str(parent_marker), "BLOCK_RELEASE": str(parent_release)},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            debug_env = root / "ownership-debug-env"
            debug_env.write_text(
                "set -T\n"
                "trap '\n"
                "  if [[ \"${INJECT_OWNERSHIP_TERM:-}\" == \"$BASH_COMMAND\" ]]; then\n"
                "    unset INJECT_OWNERSHIP_TERM\n"
                "    kill -TERM \"$BASHPID\"\n"
                "  fi\n"
                "' DEBUG\n",
                encoding="utf-8",
            )
            child = None
            try:
                deadline = time.time() + 5
                while time.time() < deadline and not parent_marker.exists() and parent.poll() is None:
                    time.sleep(0.02)
                self.assertTrue(parent_marker.exists(), "parent collector did not start")
                lock = project / "target/infra/coverage-run.lock"
                owner = (lock / "pid").read_text(encoding="utf-8").strip()
                transaction_id = next(lock.glob("transaction.*")).name
                child = subprocess.Popen(
                    ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/coverage.sh"],
                    env=env | {
                        "BASH_ENV": str(debug_env),
                        "INJECT_OWNERSHIP_TERM": "coverage_child_owned=true",
                        "RS_INFRA_COVERAGE_LOCK_OWNER_PID": owner,
                        "RS_INFRA_COVERAGE_TRANSACTION_ID": transaction_id,
                    },
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                stdout, stderr = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 143, stdout + stderr)
                self.assertFalse(
                    (lock / transaction_id / "child-run.lock").exists(),
                    "TERM in the mkdir-result/owner-registration transition must roll back the owned child slot",
                )
                self.assertEqual((lock / "pid").read_text(encoding="utf-8").strip(), owner)
                parent_release.touch()
                parent_stdout, parent_stderr = parent.communicate(timeout=10)
                self.assertEqual(parent.returncode, 0, parent_stdout + parent_stderr)
                self.assertFalse(lock.exists())
            finally:
                parent_release.touch()
                if child is not None and child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)

    def test_nested_coverage_without_new_report_restores_its_own_input(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-nested-coverage-restore-") as temp:
            root = Path(temp)
            project, env, call_log = self.make_coverage_fixture(root)
            env["RUN_NESTED_NO_REPORT"] = "1"
            report = project / "coverage.json"
            report.write_text("parent-report\n", encoding="utf-8")
            result = self.run_coverage_entry(project, env, "ci-check")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(report.read_text(encoding="utf-8"), "fresh-report\n")
            self.assertFalse((project / "target/infra/coverage-run.lock").exists())
            self.assertEqual(call_log.read_text(encoding="utf-8").count("report:locked"), 2)

    def test_interrupted_nested_coverage_keeps_locks_and_backup_until_recovery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-nested-coverage-interrupt-") as temp:
            root = Path(temp)
            project, env, _ = self.make_coverage_fixture(root)
            marker = root / "nested-writer-entered"
            release = root / "release-nested-writer"
            writer_pid_file = root / "nested-writer.pid"
            env.update(
                RUN_NESTED_INTERRUPT="1",
                BLOCK_MARKER=str(marker),
                BLOCK_MATCH="--interrupt",
                BLOCK_RELEASE=str(release),
                BLOCK_WRITER_PID_FILE=str(writer_pid_file),
                NESTED_STDERR_CAPTURE=str(root / "nested-child.stderr"),
            )
            report = project / "coverage.json"
            report.write_text("parent-report\n", encoding="utf-8")
            parent = subprocess.Popen(
                ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/ci-check.sh"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.time() + 5
                while time.time() < deadline and not marker.exists():
                    if parent.poll() is not None:
                        break
                    time.sleep(0.02)
                self.assertTrue(marker.exists(), "nested report writer did not reach its barrier")
                lock = project / "target/infra/coverage-run.lock"
                transaction_dir = next(lock.glob("transaction.*"))
                child_lock = transaction_dir / "child-run.lock"
                child_pid = int((child_lock / "pid").read_text(encoding="utf-8"))
                child_backup = Path((child_lock / "backup-path").read_text(encoding="utf-8").strip())
                writer_pid = int(writer_pid_file.read_text(encoding="utf-8"))
                self.assertEqual(child_backup.read_text(encoding="utf-8"), "fresh-report\n")

                os.kill(child_pid, signal_module.SIGTERM)
                time.sleep(0.1)
                self.assertIsNone(parent.poll(), "parent should wait while the report writer remains gated")
                self.assertTrue(child_lock.is_dir())
                self.assertTrue(child_backup.exists())
                os.kill(writer_pid, 0)

                release.touch()
                stdout, stderr = parent.communicate(timeout=10)
                self.assertNotEqual(parent.returncode, 0, stdout + stderr)
                self.assertTrue(lock.is_dir(), stderr)
                self.assertTrue(child_lock.is_dir(), stderr)
                self.assertTrue(child_backup.exists(), stderr)
                self.assertIn("preserving coverage lock", stderr)
                self.assertFalse(report.exists(), "interrupted child must leave its saved report for deliberate recovery")
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
                with self.assertRaises(ProcessLookupError):
                    os.kill(writer_pid, 0)

                parent_backup = Path((lock / "backup-path").read_text(encoding="utf-8").strip())
                self.assertEqual(parent_backup.read_text(encoding="utf-8"), "parent-report\n")
                self.assertIn(str(parent_backup), stderr)
                self.assertIn(str(transaction_dir / "child-run.lock"), stderr)
                child_stderr = (root / "nested-child.stderr").read_text(encoding="utf-8")
                self.assertIn(str(child_lock), child_stderr)
                self.assertIn(str(child_backup), child_stderr)
                self.assertIn(f"parent report backup marker at {lock / 'backup-path'}", child_stderr)
                self.assertNotIn("parent report backup at <none>", child_stderr)
                os.replace(child_backup, report)
                child_backup.parent.rmdir()
                parent_backup.unlink()
                parent_backup.parent.rmdir()
                shutil.rmtree(lock)

                retry = self.run_coverage_entry(project, env, "coverage")
                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                self.assertEqual(report.read_text(encoding="utf-8"), "fresh-report\n")
                self.assertFalse(lock.exists())
            finally:
                release.touch()
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)

    def test_interrupted_nested_coverage_diagnostic_marks_missing_parent_backup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-nested-coverage-no-parent-backup-") as temp:
            root = Path(temp)
            project, env, _ = self.make_coverage_fixture(root)
            marker = root / "nested-writer-entered"
            release = root / "release-nested-writer"
            child_stderr_path = root / "nested-child.stderr"
            env.update(
                RUN_NESTED_INTERRUPT="1",
                BLOCK_MARKER=str(marker),
                BLOCK_MATCH="--interrupt",
                BLOCK_RELEASE=str(release),
                NESTED_STDERR_CAPTURE=str(child_stderr_path),
            )
            parent = subprocess.Popen(
                ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/ci-check.sh"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.time() + 5
                while time.time() < deadline and not marker.exists() and parent.poll() is None:
                    time.sleep(0.02)
                self.assertTrue(marker.exists(), "nested report writer did not reach its barrier")
                lock = project / "target/infra/coverage-run.lock"
                child_lock = next(lock.glob("transaction.*/child-run.lock"))
                child_backup = Path((child_lock / "backup-path").read_text(encoding="utf-8").strip())
                os.kill(int((child_lock / "pid").read_text(encoding="utf-8")), signal_module.SIGTERM)
                release.touch()
                stdout, stderr = parent.communicate(timeout=10)
                self.assertNotEqual(parent.returncode, 0, stdout + stderr)
                self.assertFalse((lock / "backup-path").exists())
                self.assertTrue(child_backup.is_file())
                child_stderr = child_stderr_path.read_text(encoding="utf-8")
                self.assertIn(str(child_backup), child_stderr)
                self.assertIn(f"parent report backup marker at {lock / 'backup-path'}", child_stderr)
                self.assertNotIn("parent report backup at <none>", child_stderr)
            finally:
                release.touch()
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)

    def test_normal_ci_competing_with_coverage_does_not_change_the_report(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-ci-race-") as temp:
            root = Path(temp)
            project, env, call_log = self.make_coverage_fixture(root)
            marker = root / "collector-entered"
            env.update(BLOCK_MARKER=str(marker), BLOCK_SECONDS="2")
            collector = subprocess.Popen(
                ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/coverage.sh"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            deadline = time.time() + 5
            while time.time() < deadline and not marker.exists():
                time.sleep(0.02)
            self.assertTrue(marker.exists(), "coverage collector did not enter its critical section")
            competing_ci = self.run_coverage_entry(project, env, "ci-check")
            self.assertNotEqual(competing_ci.returncode, 0)
            self.assertIn("coverage is already running", competing_ci.stderr)
            self.assertFalse(any(line.startswith("manager:") and "rs-infra-ci" in line for line in call_log.read_text(encoding="utf-8").splitlines()))
            stdout, stderr = collector.communicate(timeout=10)
            self.assertEqual(collector.returncode, 0, stdout + stderr)

    def test_interrupted_coverage_preserves_lock_and_prior_report_backup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-coverage-interrupt-") as temp:
            root = Path(temp)
            project, env, _ = self.make_coverage_fixture(root)
            marker = root / "collector-entered"
            env.update(BLOCK_MARKER=str(marker), BLOCK_SECONDS="2")
            report = project / "coverage.json"
            report.write_text("old-report\n", encoding="utf-8")
            process = subprocess.Popen(
                ["bash", str(project / ".infra/bootstrap.sh"), ".infra/bin/coverage.sh"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            deadline = time.time() + 5
            while time.time() < deadline and not marker.exists():
                time.sleep(0.02)
            self.assertTrue(marker.exists(), "coverage collector did not enter its critical section")
            process.send_signal(signal_module.SIGTERM)
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 143, stdout + stderr)
            lock = project / "target/infra/coverage-run.lock"
            self.assertTrue(lock.is_dir(), stderr)
            self.assertEqual((lock / "pid").read_text(encoding="utf-8").strip(), str(process.pid))
            backup = Path((lock / "backup-path").read_text(encoding="utf-8").strip())
            self.assertEqual(backup.read_text(encoding="utf-8"), "old-report\n")
            self.assertEqual(backup.parent.parent, project)
            self.assertFalse(report.exists())
            self.assertIn("preserving coverage lock", stderr)
            self.assertIn(str(lock), stderr)
            self.assertIn(str(backup), stderr)
            self.assertIn(str(next(lock.glob("transaction.*")) / "child-run.lock"), stderr)

    def test_legacy_infra_pins_are_ignored_and_real_path_dependencies_are_prepared(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-path-dependencies-") as temp:
            root = Path(temp)
            env, _, main_revision, repos = self.make_git_pin_fixture(root)
            result = self.run_git_pin_prepare(env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("ls-remote", (root / "git.log").read_text(encoding="utf-8"))
            self.assertEqual((root / "helper-revisions.log").read_text(encoding="utf-8").splitlines(), [main_revision])
            for name in ("rs-infra-tools", "rs-infra-ci", "rs-infra-style"):
                self.assertFalse((root / "deps" / name).exists())
            checkout = root / "deps/rs-operation"
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip(),
                repos["rs-operation"][1],
            )
            locked = self.run_git_pin_prepare(env, "--check-locked")
            self.assertEqual(locked.returncode, 0, locked.stdout + locked.stderr)

            # The public consumer entry must keep build artifacts intact for
            # both successful and failed locked validation.
            sentinels = {
                root / "project/target/infra/coverage/locked-check-sentinel": b"coverage bytes\x00\xff",
                root / "project/target/debug/locked-check-sentinel": b"debug bytes\n",
                root / "project/fuzz/target/locked-check-sentinel": b"fuzz bytes\n",
            }
            for path, contents in sentinels.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(contents)
            locked_with_artifacts = self.run_git_pin_prepare(env, "--check-locked")
            self.assertEqual(
                locked_with_artifacts.returncode,
                0,
                locked_with_artifacts.stdout + locked_with_artifacts.stderr,
            )
            for path, contents in sentinels.items():
                self.assertEqual(path.read_bytes(), contents, f"changed sentinel: {path}")

            config = root / "project/.infra/ci/local-path-dependencies.tsv"
            config_text = config.read_text(encoding="utf-8")
            expected_revision = repos["rs-operation"][1]
            wrong_revision = "0" * 40
            config.write_text(
                config_text.replace(
                    f"../deps/rs-operation\thttps://github.com/qubit-ltd/rs-operation.git\t{expected_revision}",
                    f"../deps/rs-operation\thttps://github.com/qubit-ltd/rs-operation.git\t{wrong_revision}",
                ),
                encoding="utf-8",
            )
            mismatched_locked = self.run_git_pin_prepare(env, "--check-locked")
            self.assertNotEqual(mismatched_locked.returncode, 0)
            self.assertIn("HEAD mismatch", mismatched_locked.stderr)
            self.assertIn(expected_revision, mismatched_locked.stderr)
            self.assertIn(wrong_revision, mismatched_locked.stderr)
            for path, contents in sentinels.items():
                self.assertEqual(path.read_bytes(), contents, f"changed sentinel: {path}")

            config.write_text(config_text, encoding="utf-8")
            (root / "project/Cargo.toml").write_text(
                "[workspace]\nmembers = []\n",
                encoding="utf-8",
            )
            ordinary_prepare = self.run_git_pin_prepare(env)
            self.assertEqual(
                ordinary_prepare.returncode,
                0,
                ordinary_prepare.stdout + ordinary_prepare.stderr,
            )
            for path in sentinels:
                self.assertFalse(path.exists(), f"ordinary prepare did not clean: {path}")

            (checkout / ".unexpected").write_text("dirty", encoding="utf-8")
            dirty = self.run_git_pin_prepare(env, "--check-locked")
            self.assertNotEqual(dirty.returncode, 0)
            self.assertIn("dirty", dirty.stderr)

    def test_nested_shared_manager_injection_remains_available(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-shared-manager-") as temp:
            root = Path(temp)
            env, _, _, _ = self.make_git_pin_fixture(root)
            injected = root / "injected-manager"
            (injected / ".infra/lib").mkdir(parents=True)
            helper = injected / ".infra/lib/prepare-local-path-dependencies.sh"
            helper.write_text('#!/usr/bin/env bash\nprintf "injected\\n" >> "$HELPER_REVISION_LOG"\n', encoding="utf-8")
            helper.chmod(0o755)
            manager_bin = root / "injected-tools"
            manager_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            manager_bin.chmod(0o755)
            env.update(RS_INFRA_SHARED_ROOT=str(injected), RS_INFRA_TOOLS_BIN=str(manager_bin))
            result = self.run_git_pin_prepare(env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((root / "helper-revisions.log").read_text(encoding="utf-8").splitlines(), ["injected"])
            self.assertFalse((root / "git.log").exists())

    def test_stable_update_script_initializes_project_without_infra(self) -> None:
        with tempfile.TemporaryDirectory(prefix="stable-update-initialize-") as temp:
            root = Path(temp)
            project = root / "project"
            project.mkdir()
            updater = project / "update-infra.sh"
            shutil.copyfile(REPO / "assets/project-bootstrap/files/update-infra.sh", updater)
            updater.chmod(0o755)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            git = bin_dir / "git"
            git.write_text(
                "#!/usr/bin/env bash\n"
                'if [[ "$1" == clone ]]; then\n'
                '  destination="${@: -1}"\n'
                '  mkdir -p "$destination/assets/project-bootstrap"\n'
                '  touch "$destination/Cargo.toml"\n'
                '  touch "$destination/rust-toolchain.toml"\n'
                '  touch "$destination/assets/project-bootstrap/sync.py"\n'
                'elif [[ "$1" == -C ]]; then\n'
                '  printf "0123456789abcdef0123456789abcdef01234567\\n"\n'
                'else exit 2; fi\n'
            )
            git.chmod(0o755)
            rustup = bin_dir / "rustup"
            rustup.write_text(
                "#!/usr/bin/env bash\n"
                '[[ "$*" == "show active-toolchain" && -f rust-toolchain.toml && -z ${RUSTUP_TOOLCHAIN+x} ]] || exit 2\n'
                'printf "1.100.1-host (overridden by pinned source)\\n"\n'
            )
            rustup.chmod(0o755)
            python = bin_dir / "python-stub"
            call_log = root / "python-args"
            python.write_text(
                "#!/usr/bin/env bash\n"
                'if [[ "${1:-}" == -c ]]; then exit 0; fi\n'
                'printf "%s\\n" "$@" > "$PYTHON_CALL_LOG"\n'
                'printf "%s|%s\\n" "${RS_INFRA_SOURCE_REVISION-<unset>}" "${RS_INFRA_PROJECT_ROOT-<unset>}" > "$SYNC_ENV_LOG"\n'
            )
            python.chmod(0o755)
            cargo = bin_dir / "cargo"
            cargo_log = root / "cargo-args"
            cargo.write_text(
                "#!/usr/bin/env bash\n"
                'for arg in "$@"; do if [[ "$arg" == */Cargo.toml ]]; then [[ "${arg%/*}" == "$(pwd -P)" ]] || exit 2; fi; done\n'
                'printf "%s\\n" "$@" > "$CARGO_CALL_LOG"\n'
                'printf "%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s\\n" "${RS_INFRA_SHARED_ROOT-<unset>}" "${RS_INFRA_TOOLS_BIN-<unset>}" "${RS_INFRA_PROJECT_ROOT-<unset>}" "${RS_INFRA_BIN_DIR-<unset>}" "${RS_INFRA_CACHE_DIR-<unset>}" "${CARGO_TARGET_DIR-<unset>}" "${RUSTC-<unset>}" "${RUSTC_WRAPPER-<unset>}" "${RUSTC_WORKSPACE_WRAPPER-<unset>}" "${RUSTUP_TOOLCHAIN-<unset>}" "${RUSTFLAGS-<unset>}" "${CARGO_ENCODED_RUSTFLAGS-<unset>}" "${RUSTDOC-<unset>}" "${RS_INFRA_SOURCE_REVISION-<unset>}" > "$CARGO_ENV_LOG"\n'
                'exit "${CARGO_PREWARM_EXIT_STATUS:-0}"\n'
            )
            cargo.chmod(0o755)
            env = os.environ | {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "TMPDIR": str(root),
                "RS_INFRA_PYTHON": str(python),
                "PYTHON_CALL_LOG": str(call_log),
                "CARGO_CALL_LOG": str(cargo_log),
                "SYNC_ENV_LOG": str(root / "sync-env"),
                "CARGO_ENV_LOG": str(root / "cargo-env"),
                "RS_INFRA_SOURCE_REVISION": "stale-inherited-revision",
                "RS_INFRA_CACHE_DIR": str(root / "caller-cache"),
                "CARGO_TARGET_DIR": str(root / "caller-target"),
                "RUSTC": "stale-rustc",
                "RUSTC_WRAPPER": "stale-rustc-wrapper",
                "RUSTC_WORKSPACE_WRAPPER": "stale-workspace-wrapper",
                "RUSTUP_TOOLCHAIN": "stale-toolchain",
                "RUSTFLAGS": "-C stale-rustflags",
                "CARGO_ENCODED_RUSTFLAGS": "-C\x1fstale-encoded-rustflags",
                "RUSTDOC": "stale-rustdoc",
            }
            stale_env = {
                "RS_INFRA_SHARED_ROOT": str(root / "old-project/shared"),
                "RS_INFRA_TOOLS_BIN": str(root / "old-project/manager"),
                "RS_INFRA_PROJECT_ROOT": str(root / "old-project"),
                "RS_INFRA_BIN_DIR": str(root / "old-project/.infra/bin"),
            }
            for option, inherited in (([], False), ([], True), (["--dry-run"], True), (["--status"], True), (["--yes"], True)):
                with self.subTest(option=option, inherited=inherited):
                    cargo_log.unlink(missing_ok=True)
                    run_env = env | (stale_env if inherited else {})
                    result = subprocess.run(
                        ["bash", str(updater), *option], env=run_env,
                        capture_output=True, text=True, timeout=3,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    args = call_log.read_text().splitlines()
                    self.assertTrue(args[0].endswith("/assets/project-bootstrap/sync.py"))
                    self.assertIn("--project-root", args)
                    self.assertEqual(args[args.index("--project-root") + 1], str(project))
                    self.assertIn("--package-root", args)
                    package_root = Path(args[args.index("--package-root") + 1])
                    source_root = package_root.parent.parent
                    self.assertEqual(
                        (root / "sync-env").read_text().splitlines(),
                        [f"0123456789abcdef0123456789abcdef01234567|{project}"],
                    )
                    self.assertIn("--defer-style-analyzer-install", args)
                    self.assertEqual(args[-len(option):] if option else [], option)
                    if option == ["--yes"]:
                        self.assertIn("--yes", args)
                    else:
                        self.assertNotIn("--yes", args)
                    self.assertEqual(list(root.glob("rs-infra-bootstrap.*")), [])
                    if option in (["--dry-run"], ["--status"]):
                        self.assertFalse(cargo_log.exists())
                        self.assertEqual(list(root.glob("rs-infra-bootstrap.*")), [])
                    else:
                        self.assertTrue(cargo_log.is_file())
                        self.assertEqual(
                            cargo_log.read_text().splitlines()[-5:],
                            ["--", "prewarm", "--project", str(project), "--install-style-analyzer"],
                        )
                        self.assertIn(str(source_root / "Cargo.toml"), cargo_log.read_text().splitlines())
                        self.assertEqual(
                            (root / "cargo-env").read_text().splitlines(),
                            [f"<unset>|<unset>|{project}|<unset>|{root / 'caller-cache'}|{root / 'caller-target'}|<unset>|<unset>|<unset>|1.100.1-host|<unset>|<unset>|<unset>|0123456789abcdef0123456789abcdef01234567"],
                        )
            result = subprocess.run(
                ["bash", str(updater)],
                env=env | stale_env | {"CARGO_PREWARM_EXIT_STATUS": "23"},
                capture_output=True, text=True, timeout=3,
            )
            self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
            self.assertEqual(list(root.glob("rs-infra-bootstrap.*")), [])

    def test_stable_update_script_delegates_existing_project_to_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="stable-update-delegate-") as temp:
            root = Path(temp)
            project = root / "project"
            (project / ".infra").mkdir(parents=True)
            updater = project / "update-infra.sh"
            shutil.copyfile(REPO / "assets/project-bootstrap/files/update-infra.sh", updater)
            updater.chmod(0o755)
            call_log = root / "bootstrap-args"
            bootstrap = project / ".infra/bootstrap.sh"
            bootstrap.write_text(
                "#!/usr/bin/env bash\n"
                'printf "%s\\n" "$@" > "$BOOTSTRAP_CALL_LOG"\n'
            )
            bootstrap.chmod(0o755)
            for option in ([], ["--dry-run"], ["--status"]):
                result = subprocess.run(
                    ["bash", str(updater), *option],
                    env=os.environ | {"BOOTSTRAP_CALL_LOG": str(call_log)},
                    capture_output=True, text=True, timeout=3,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                args = call_log.read_text().splitlines()
                self.assertEqual(args[0], ".infra/bin/bootstrap-update.sh")
                self.assertEqual(args[1:], option)
            checker = project / ".infra/bootstrap-check.py"
            checker.write_text("# local checker fixture\n")
            python = root / "python-stub"
            python.write_text(
                "#!/usr/bin/env bash\n"
                'if [[ "${1:-}" == -c ]]; then exit 0; fi\n'
                'printf "%s\\n" "$@" > "$PYTHON_CALL_LOG"\n'
            )
            python.chmod(0o755)
            result = subprocess.run(
                ["bash", str(updater), "--check"],
                env=os.environ | {"RS_INFRA_PYTHON": str(python), "PYTHON_CALL_LOG": str(call_log)},
                capture_output=True, text=True, timeout=3,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(call_log.read_text().splitlines(), [str(checker)])

    def test_manager_repository_update_uses_full_bootstrap_sync(self) -> None:
        with tempfile.TemporaryDirectory(prefix="stable-update-manager-") as temp:
            root = Path(temp)
            project = root / "project"
            (project / ".infra").mkdir(parents=True)
            (project / "Cargo.toml").write_text(
                '[package]\nname = "qubit-infra-tools"\nversion = "0.1.0"\n'
            )
            updater = project / "update-infra.sh"
            shutil.copyfile(REPO / "update-infra.sh", updater)
            call_log = root / "bootstrap-args"
            bootstrap = project / ".infra/bootstrap.sh"
            bootstrap.write_text(
                "#!/usr/bin/env bash\n"
                'printf "%s\\n" "$@" > "$BOOTSTRAP_CALL_LOG"\n'
            )
            bootstrap.chmod(0o755)
            for option in ([], ["--dry-run"], ["--status"]):
                with self.subTest(option=option):
                    result = subprocess.run(
                        ["bash", str(updater), *option],
                        env=os.environ | {"BOOTSTRAP_CALL_LOG": str(call_log)},
                        capture_output=True, text=True, timeout=3,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(
                        call_log.read_text().splitlines(),
                        [".infra/bin/bootstrap-update.sh", *option],
                    )

    def test_stable_update_check_reports_uninitialized_project(self) -> None:
        with tempfile.TemporaryDirectory(prefix="stable-update-check-") as temp:
            project = Path(temp)
            updater = project / "update-infra.sh"
            shutil.copyfile(REPO / "update-infra.sh", updater)
            result = subprocess.run(
                ["bash", str(updater), "--check"], capture_output=True, text=True, timeout=3
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("not initialized", result.stderr)

    def test_bootstrap_update_route_runs_manager_sync_source(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-update-route-") as temp:
            root = Path(temp)
            env, revision, _ = self.make_bootstrap_fixture(root, REPO / "assets/bootstrap.sh")
            project = Path(env["RS_INFRA_PROJECT_ROOT"])
            shared = Path(env["RS_INFRA_CACHE_DIR"]) / "rs-infra/sources/rs-infra-tools" / revision
            package = shared / "assets/project-bootstrap"
            package.mkdir(parents=True)
            (shared / ".git").mkdir()
            (shared / ".infra/lib").mkdir(parents=True)
            call_log = root / "sync-args"
            (package / "sync.py").write_text(
                "import os, sys\n"
                "with open(os.environ['SYNC_CALL_LOG'], 'w', encoding='utf-8') as stream:\n"
                "    stream.write('\\n'.join(sys.argv[1:]))\n"
            )
            manager = root / "injected-manager"
            manager.write_text("#!/usr/bin/env bash\nexit 99\n")
            manager.chmod(0o755)
            env.update({
                "RS_INFRA_SHARED_ROOT": str(root / "injected-shared"),
                "RS_INFRA_TOOLS_BIN": str(manager),
                "SYNC_CALL_LOG": str(call_log),
            })
            platform_manager = Path(env["RS_INFRA_CACHE_DIR"]) / "rs-infra/tools/rs-infra-tools/0123456789abcdef0123456789abcdef01234567/x86_64-unknown-linux-gnu/rustc_1.94.0_(fake)/bin/rs-infra-tools"
            platform_manager.parent.mkdir(parents=True, exist_ok=True)
            platform_manager.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > \"$MANAGER_CALL_LOG\"\n", encoding="utf-8")
            platform_manager.chmod(0o755)
            for option in ([], ["--dry-run"], ["--status"], ["--configs-only"]):
                with self.subTest(option=option):
                    prewarm_log = root / "manager-args"
                    prewarm_log.unlink(missing_ok=True)
                    result = subprocess.run(
                        ["bash", str(REPO / "assets/bootstrap.sh"), ".infra/bin/bootstrap-update.sh", *option],
                        env=env | {"MANAGER_CALL_LOG": str(prewarm_log)},
                        capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(call_log.read_text().splitlines(), [
                        "--project-root", str(project), "--package-root", str(package),
                        "--defer-style-analyzer-install", *option,
                    ])
                    self.assertIn("ls-remote", Path(env["GIT_LOG"]).read_text())
                    if "--dry-run" in option or "--status" in option:
                        self.assertFalse(prewarm_log.exists())
                    else:
                        self.assertEqual(prewarm_log.read_text().splitlines(), [
                            "prewarm", "--project", str(project),
                        ])

    def test_installed_updater_installs_latest_package_and_removes_legacy_path_table(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-retire-path-table-") as temp:
            root = Path(temp)
            env, revision, _ = self.make_bootstrap_fixture(root, BOOTSTRAP)
            project = Path(env["RS_INFRA_PROJECT_ROOT"])
            shared = Path(env["RS_INFRA_CACHE_DIR"]) / "rs-infra/sources/rs-infra-tools" / revision
            package = shared / "assets/project-bootstrap"
            (shared / ".git").mkdir(parents=True)
            shutil.copytree(REPO / "assets/project-bootstrap", package)
            manifest_path = package / "manifest.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["config_sources"] = []
            manifest_path.write_text(json.dumps(manifest))

            table = project / ".infra/ci/local-path-dependencies.tsv"
            table.parent.mkdir(parents=True)
            table.write_text("../rs-dependency\tcustom-source\told-pin\n")
            bootstrap = project / ".infra/bootstrap.sh"
            shutil.copy2(BOOTSTRAP, bootstrap)
            updater = project / "update-infra.sh"
            shutil.copy2(REPO / "update-infra.sh", updater)

            result = subprocess.run(["bash", str(updater)], env=env, capture_output=True,
                                    text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("refs/heads/main", Path(env["GIT_LOG"]).read_text())
            self.assertIn("prewarm", Path(env["CARGO_LOG"]).read_text())
            self.assertFalse(table.exists())
            self.assertTrue((project / ".infra/bootstrap-source.json").is_file())

    def test_template_and_self_bootstrap_update_defer_analyzer_and_obey_modes(self) -> None:
        for bootstrap in (BOOTSTRAP, REPO / ".infra/bootstrap.sh"):
            for option, install_analyzer, prewarm in (
                ("--yes", True, True),
                ("--configs-only", False, True),
                ("--dry-run", False, False),
                ("--status", False, False),
            ):
                with self.subTest(bootstrap=bootstrap, option=option), tempfile.TemporaryDirectory(prefix="bootstrap-template-dispatch-") as temp:
                    root = Path(temp)
                    env, revision, _ = self.make_bootstrap_fixture(root, bootstrap)
                    shared = Path(env["RS_INFRA_CACHE_DIR"]) / "rs-infra/sources/rs-infra-tools" / revision
                    package = shared / "assets/project-bootstrap"
                    (shared / ".git").mkdir(parents=True)
                    (shared / ".infra/lib").mkdir(parents=True)
                    package.mkdir(parents=True)
                    sync_log = root / "sync-args"
                    (package / "sync.py").write_text(
                        "import os, sys\n"
                        "with open(os.environ['SYNC_CALL_LOG'], 'w', encoding='utf-8') as stream:\n"
                        "    stream.write('\\n'.join(sys.argv[1:]))\n",
                        encoding="utf-8",
                    )
                    env.update(
                        SYNC_CALL_LOG=str(sync_log),
                        CARGO_TARGET_DIR=str(root / "caller-target"),
                        FIXTURE_CARGO_TARGET_DIR=str(root / "caller-target"),
                        RUSTC="caller-rustc",
                        RUSTC_WRAPPER="caller-wrapper",
                        RUSTC_WORKSPACE_WRAPPER="caller-workspace-wrapper",
                        RUSTUP_TOOLCHAIN="caller-toolchain",
                        RUSTFLAGS="caller-rustflags",
                        CARGO_ENCODED_RUSTFLAGS="caller-encoded-rustflags",
                        RUSTDOC="caller-rustdoc",
                    )

                    result = subprocess.run(
                        ["bash", str(bootstrap), ".infra/bin/bootstrap-update.sh", option],
                        env=env, capture_output=True, text=True, timeout=10,
                    )

                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    sync_args = sync_log.read_text(encoding="utf-8").splitlines()
                    self.assertIn("--defer-style-analyzer-install", sync_args)
                    self.assertIn(option, sync_args)
                    cargo_log = Path(env["CARGO_LOG"])
                    if prewarm:
                        cargo_args = cargo_log.read_text(encoding="utf-8")
                        self.assertIn("prewarm", cargo_args)
                        self.assertEqual(
                            Path(env["RUNTIME_ENV_LOG"]).read_text().splitlines(),
                            ["<unset>|<unset>|<unset>|<unset>|<unset>|<unset>|<unset>"],
                        )
                        if install_analyzer:
                            self.assertIn("--install-style-analyzer", cargo_args)
                        else:
                            self.assertNotIn("--install-style-analyzer", cargo_args)
                    else:
                        self.assertFalse(cargo_log.exists())

    def test_template_and_self_bootstrap_update_propagate_prewarm_failure(self) -> None:
        for bootstrap in (BOOTSTRAP, REPO / ".infra/bootstrap.sh"):
            for option in ("--yes", "--configs-only"):
                with self.subTest(bootstrap=bootstrap, option=option), tempfile.TemporaryDirectory(prefix="bootstrap-prewarm-failure-") as temp:
                    root = Path(temp)
                    env, revision, _ = self.make_bootstrap_fixture(root, bootstrap)
                    shared = Path(env["RS_INFRA_CACHE_DIR"]) / "rs-infra/sources/rs-infra-tools" / revision
                    package = shared / "assets/project-bootstrap"
                    (shared / ".git").mkdir(parents=True)
                    (shared / ".infra/lib").mkdir(parents=True)
                    package.mkdir(parents=True)
                    (package / "sync.py").write_text("pass\n", encoding="utf-8")
                    env["CARGO_PREWARM_EXIT_STATUS"] = "23"

                    result = subprocess.run(
                        ["bash", str(bootstrap), ".infra/bin/bootstrap-update.sh", option],
                        env=env, capture_output=True, text=True, timeout=10,
                    )

                    self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
                    self.assertIn("prewarm", Path(env["CARGO_LOG"]).read_text(encoding="utf-8"))
                    self.assertNotIn("warning: tool prewarm failed", result.stderr)

    def test_project_updater_uses_main_even_with_a_stale_local_pin(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-update-pin-") as temp:
            root = Path(temp)
            env, revision, _ = self.make_bootstrap_fixture(root, BOOTSTRAP)
            project = Path(env["RS_INFRA_PROJECT_ROOT"])
            pin = project / ".infra/ci/local-path-dependencies.tsv"
            pin.parent.mkdir(parents=True)
            pinned_revision = "f" * 40
            pin_bytes = f"../local\thttps://github.com/qubit-ltd/rs-infra-tools.git\t{pinned_revision}\n"
            pin.write_text(pin_bytes, encoding="utf-8")
            (root / "local/.git").mkdir(parents=True)
            bootstrap = project / ".infra/bootstrap.sh"
            shutil.copy2(BOOTSTRAP, bootstrap)
            updater = project / "update-infra.sh"
            shutil.copy2(REPO / "assets/project-bootstrap/files/update-infra.sh", updater)
            shared = root / "cache/rs-infra/sources/rs-infra-tools" / revision
            package = shared / "assets/project-bootstrap"
            package.mkdir(parents=True)
            (shared / ".git").mkdir()
            (shared / ".infra/lib").mkdir(parents=True)
            tool = shared / ".infra/lib/infra-tool.sh"
            tool.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            tool.chmod(0o755)
            (package / "sync.py").write_text(
                "import os, sys\n"
                "print(os.environ['RS_INFRA_SOURCE_REVISION'], *sys.argv[1:], sep='\\n')\n",
                encoding="utf-8",
            )
            cargo = root / "bin/cargo"
            cargo_script = cargo.read_text(encoding="utf-8")
            cargo.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "$CARGO_LOG"\nexit 7\n', encoding="utf-8")
            env |= {
                "RS_INFRA_SHARED_ROOT": str(root / "local"),
                "RS_INFRA_TOOLS_BIN": env["MANAGER_STUB"],
                "RS_INFRA_SOURCE_REVISION": pinned_revision,
            }
            for option in ("--dry-run", "--status", "--yes"):
                with self.subTest(option=option):
                    result = subprocess.run(
                        ["bash", str(updater), option], env=env, capture_output=True, text=True, timeout=6,
                    )
                    self.assertEqual(result.returncode, 7 if option == "--yes" else 0, result.stdout + result.stderr)
                    self.assertEqual(result.stdout.splitlines(), [
                        revision, "--project-root", str(project), "--package-root", str(package),
                        "--defer-style-analyzer-install", option,
                    ])
                    if option == "--yes":
                        self.assertNotIn("tool prewarm failed", result.stderr)
                        self.assertIn("--install-style-analyzer", Path(env["CARGO_LOG"]).read_text())
                    else:
                        self.assertFalse(Path(env["CARGO_LOG"]).exists())
                    self.assertEqual(pin.read_text(encoding="utf-8"), pin_bytes)
            git_log = Path(env["GIT_LOG"]).read_text()
            self.assertEqual(git_log.count("ls-remote https://github.com/qubit-ltd/rs-infra-tools.git refs/heads/main"), 3)
            self.assertNotIn(f"-C {root / 'local'}", git_log)
            cargo.write_text(cargo_script, encoding="utf-8")
            result = self.run_bootstrap(
                bootstrap, {key: value for key, value in env.items() if key not in {
                    "RS_INFRA_SHARED_ROOT", "RS_INFRA_TOOLS_BIN",
                }},
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn(f"-C {root / 'local'}", Path(env["GIT_LOG"]).read_text())

    def test_infra_tool_wrapper_runs_cached_platform_binary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-platform-") as temp:
            root = Path(temp)
            project = root / "project"
            scripts = project / ".infra/bin"
            scripts.mkdir(parents=True)
            keep = project / "target/debug/keep"
            keep.parent.mkdir(parents=True)
            keep.write_text("original project artifact")
            wrapper = scripts / "infra-tool.sh"
            shutil.copyfile(REPO / ".infra/bin/infra-tool.sh", wrapper)
            bootstrap = project / ".infra/bootstrap.sh"
            shutil.copyfile(REPO / ".infra/bootstrap.sh", bootstrap)
            bootstrap.chmod(0o755)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            call_log = root / "calls"
            platform = bin_dir / "rs-infra-platform"
            platform.write_text(
                "#!/usr/bin/env bash\n"
                'printf "%s\\n" "$@" > "$CALL_LOG"\n'
                "exit 23\n"
            )
            platform.chmod(0o755)
            manager = root / "manager"
            manager.write_text("#!/usr/bin/env bash\nexit 99\n")
            manager.chmod(0o755)
            env = os.environ | {
                "RS_INFRA_PROJECT_ROOT": str(project),
                "RS_INFRA_SHARED_ROOT": str(REPO),
                "RS_INFRA_TOOLS_BIN": str(manager),
                "RS_INFRA_BIN_DIR": str(bin_dir),
                "RS_INFRA_CACHE_DIR": str(root / "cache"),
                "CALL_LOG": str(call_log),
            }
            args = ["--project", str(project), "check"]
            result = subprocess.run(
                ["bash", str(wrapper), "rs-infra-platform", *args],
                env=env, capture_output=True, text=True, timeout=3,
            )
            self.assertEqual(result.returncode, 23, result.stderr)
            self.assertEqual(call_log.read_text().splitlines(), args)
            self.assertEqual(keep.read_text(), "original project artifact")
            rejected = subprocess.run(
                ["bash", str(wrapper), "rs-infra-unknown"],
                env=env, capture_output=True, text=True, timeout=3,
            )
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertIn("unknown infra tool 'rs-infra-unknown'", rejected.stderr)
            self.assertEqual(call_log.read_text().splitlines(), args)

    def test_platform_runtime_failure_preserves_original_target(self) -> None:
        with tempfile.TemporaryDirectory(prefix="platform-cleanup-boundary-") as temp:
            root = Path(temp)
            project = root / "project"
            keep = project / "target/debug/keep"
            keep.parent.mkdir(parents=True)
            env = os.environ | {
                "RS_INFRA_PROJECT_ROOT": str(project),
                "RS_INFRA_SHARED_ROOT": str(REPO),
                "RS_INFRA_TOOLS_BIN": str(root / "missing-manager"),
                "RS_INFRA_BIN_DIR": str(root / "empty-bin"),
            }
            env.pop("RS_INFRA_CLEANUP_OWNER_PID", None)
            for tool in ("rs-infra-platform", "rs-infra-style"):
                with self.subTest(tool=tool):
                    keep.parent.mkdir(parents=True, exist_ok=True)
                    keep.write_text("original project artifact")
                    result = subprocess.run(
                        ["bash", str(REPO / ".infra/lib/infra-tool.sh"), tool,
                         "--project", str(project), "check", "--no-cleanup"],
                        env=env, capture_output=True, text=True, timeout=3,
                    )
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("runtime is unavailable", result.stderr)
                    if tool == "rs-infra-platform":
                        self.assertTrue(keep.is_file(), result.stdout)
                        self.assertEqual(keep.read_text(), "original project artifact")
                    else:
                        self.assertFalse(keep.exists(), "legacy cleanup must remain active")

    def test_ci_check_does_not_probe_project_scripts_for_worker_builds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-ci-worker-") as temp:
            root = Path(temp)
            project = root / "project"
            bin_dir = root / "bin"
            script_dir = project / ".infra/bin"
            script_dir.mkdir(parents=True)
            bin_dir.mkdir()
            shutil.copyfile(REPO / "assets/project-bootstrap/files/.infra/bin/ci-check.sh", script_dir / "ci-check.sh")
            (script_dir / "ci-check.sh").chmod(0o755)
            (project / ".infra/bootstrap.sh").write_text(
                "#!/usr/bin/env bash\n"
                'printf "bootstrap:%s:%s\\n" "$*" "${_RS_INFRA_CI_CHECK_LOCK_WRAPPED:-unset}" >> "$CALL_LOG"\n'
            )
            (project / ".infra/bootstrap.sh").chmod(0o755)
            worker = project / "worker"
            worker.mkdir()
            (worker / "package.json").write_text(
                '{"scripts":{"build:test-worker":"build fixture"}}\n'
            )
            calls = root / "calls"
            for executable, label in (("node", "node"), ("corepack", "corepack")):
                stub = bin_dir / executable
                stub.write_text(
                    "#!/usr/bin/env bash\n"
                    f'printf "{label}:%s:%s:%s\\n" "$PWD" "$*" "${{_RS_INFRA_CI_CHECK_LOCK_WRAPPED:-unset}}" >> "$CALL_LOG"\n'
                )
                stub.chmod(0o755)

            result = subprocess.run(
                ["bash", str(script_dir / "ci-check.sh"), "--dry-run"],
                env=os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CALL_LOG": str(calls)},
                capture_output=True,
                text=True,
                timeout=3,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                calls.read_text().splitlines(),
                [
                    "bootstrap:.infra/bin/ci-check.sh --dry-run:unset",
                ],
            )

    def test_ci_check_routes_darwin_fuzz_through_project_shim(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-ci-darwin-fuzz-") as temp:
            root = Path(temp)
            project = root / "project"
            script_dir = project / ".infra/bin"
            darwin_dir = project / ".infra/ci/darwin"
            bin_dir = root / "bin"
            script_dir.mkdir(parents=True)
            darwin_dir.mkdir(parents=True)
            bin_dir.mkdir()
            script = script_dir / "ci-check.sh"
            shutil.copyfile(REPO / "assets/project-bootstrap/files/.infra/bin/ci-check.sh", script)
            script.chmod(0o755)
            uname = bin_dir / "uname"
            uname.write_text("#!/usr/bin/env bash\nprintf 'Darwin\\n'\n", encoding="utf-8")
            uname.chmod(0o755)
            bootstrap = project / ".infra/bootstrap.sh"
            bootstrap.write_text(
                "#!/usr/bin/env bash\n"
                'printf "saved-path=%s\\npath=%s\\n" "$RS_FS_LOCAL_CARGO_FUZZ_PATH" "$PATH" > "$CALLS"\n',
                encoding="utf-8",
            )
            bootstrap.chmod(0o755)
            calls = root / "calls"
            original_path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

            result = subprocess.run(
                ["bash", str(script), "--dry-run"], env=os.environ | {
                    "PATH": original_path,
                    "CALLS": str(calls),
                    "RUNNER_ENVIRONMENT": "github-hosted",
                }, capture_output=True, text=True, timeout=20,
            )

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            values = dict(line.split("=", 1) for line in calls.read_text(encoding="utf-8").splitlines())
            self.assertEqual(values["saved-path"], original_path)
            self.assertEqual(values["path"].split(os.pathsep, 1)[0], str(darwin_dir.resolve()))
            self.assertIn(original_path, values["path"])

    def test_local_ci_check_without_selection_uses_optional_12_group_matrix(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-ci-local-matrix-") as temp:
            root = Path(temp)
            project = root / "project"
            script_dir = project / ".infra/bin"
            matrix_dir = project / ".infra/ci"
            script_dir.mkdir(parents=True)
            matrix_dir.mkdir(parents=True)
            script = script_dir / "ci-check.sh"
            shutil.copyfile(REPO / "assets/project-bootstrap/files/.infra/bin/ci-check.sh", script)
            script.chmod(0o755)
            calls = root / "calls"
            (matrix_dir / "check-json-feature-matrix.py").write_text(
                "#!/usr/bin/env python3\n"
                "import os\n"
                'with open(os.environ["CALLS"], "a", encoding="utf-8") as calls:\n'
                '    calls.write("matrix:12-groups\\n")\n'
                'raise SystemExit(int(os.environ.get("MATRIX_EXIT_STATUS", "0")))\n',
                encoding="utf-8",
            )
            bootstrap = project / ".infra/bootstrap.sh"
            bootstrap.write_text(
                "#!/usr/bin/env bash\n"
                'printf "bootstrap:%s\\n" "$*" >> "$CALLS"\n',
                encoding="utf-8",
            )
            bootstrap.chmod(0o755)

            result = subprocess.run(
                ["bash", str(script)], env=os.environ | {
                    "RUNNER_ENVIRONMENT": "local",
                    "CALLS": str(calls),
                }, capture_output=True, text=True, timeout=5,
            )

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                calls.read_text(encoding="utf-8").splitlines(),
                ["matrix:12-groups", "bootstrap:.infra/bin/ci-check.sh"],
            )

            calls.unlink()
            failed_matrix = subprocess.run(
                ["bash", str(script)], env=os.environ | {
                    "RUNNER_ENVIRONMENT": "local",
                    "CALLS": str(calls),
                    "MATRIX_EXIT_STATUS": "23",
                }, capture_output=True, text=True, timeout=5,
            )

            self.assertEqual(failed_matrix.returncode, 23, failed_matrix.stdout + failed_matrix.stderr)
            self.assertEqual(calls.read_text(encoding="utf-8").splitlines(), ["matrix:12-groups"])

    def test_ci_check_lock_does_not_follow_background_descendants(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-ci-lock-child-") as temp:
            root = Path(temp)
            project = root / "project"
            script_dir = project / ".infra/bin"
            script_dir.mkdir(parents=True)
            script = script_dir / "ci-check.sh"
            shutil.copyfile(REPO / "assets/project-bootstrap/files/.infra/bin/ci-check.sh", script)
            script.chmod(0o755)
            ready = root / "child-ready"
            release = root / "child-release"
            entry_release = root / "entry-release"
            child_done = root / "child-done"
            inherited = root / "child-inherited-lock"
            bootstrap = project / ".infra/bootstrap.sh"
            bootstrap.write_text(
                "#!/usr/bin/env bash\n"
                'if [[ "${SPAWN_BLOCKED_DESCENDANT:-0}" == 1 ]]; then\n'
                '  ( if [[ -e "/proc/$$/fd/9" && "$(readlink "/proc/$$/fd/9")" == "$LOCK_PATH" ]]; then touch "$INHERITED_MARKER"; fi;\n'
                '    touch "$CHILD_READY"; while [[ ! -e "$CHILD_RELEASE" ]]; do sleep 0.02; done; touch "$CHILD_DONE"\n'
                '  ) >/dev/null 2>&1 &\n'
                'fi\n'
                'if [[ "${SPAWN_BLOCKED_DESCENDANT:-0}" == 1 ]]; then while [[ ! -e "$ENTRY_RELEASE" ]]; do sleep 0.02; done; fi\n'
                'exit "${BOOTSTRAP_EXIT_STATUS:-0}"\n',
                encoding="utf-8",
            )
            bootstrap.chmod(0o755)
            lock_path = project / ".infra/ci-check.pid.lock"
            env = os.environ | {
                "CHILD_READY": str(ready),
                "CHILD_RELEASE": str(release),
                "ENTRY_RELEASE": str(entry_release),
                "CHILD_DONE": str(child_done),
                "INHERITED_MARKER": str(inherited),
                "LOCK_PATH": str(lock_path),
                "RUNNER_ENVIRONMENT": "local",
            }
            output = root / "first-output"
            for failure_status in (0, 23):
                with self.subTest(failure_status=failure_status):
                    ready.unlink(missing_ok=True)
                    release.unlink(missing_ok=True)
                    entry_release.unlink(missing_ok=True)
                    child_done.unlink(missing_ok=True)
                    inherited.unlink(missing_ok=True)
                    first_env = env | {
                        "SPAWN_BLOCKED_DESCENDANT": "1",
                        "BOOTSTRAP_EXIT_STATUS": str(failure_status),
                    }
                    with output.open("w+") as stdout:
                        first = subprocess.Popen(
                            ["bash", str(script), "--fixture-arg"], env=first_env,
                            stdout=stdout, stderr=subprocess.STDOUT, text=True,
                        )
                        try:
                            deadline = time.monotonic() + 5
                            while not ready.exists() and time.monotonic() < deadline:
                                time.sleep(0.02)
                            self.assertTrue(ready.exists(), "bootstrap descendant did not become ready")
                            blocked = subprocess.run(
                                ["bash", str(script), "--competing"], env=env,
                                capture_output=True, text=True, timeout=3,
                            )
                            self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
                            self.assertIn("CI is already running for this crate", blocked.stderr)
                            entry_release.touch()
                            self.assertEqual(first.wait(timeout=5), failure_status, output.read_text())
                            self.assertFalse(inherited.exists(), "background descendant inherited the local lock FD")
                            self.assertFalse(child_done.exists(), "background descendant should still be alive")
                            retry = subprocess.run(
                                ["bash", str(script), "--retry"], env=env,
                                capture_output=True, text=True, timeout=3,
                            )
                            self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                            self.assertFalse(child_done.exists(), "descendant should remain alive until explicit release")
                        finally:
                            entry_release.touch()
                            release.touch()
                            if first.poll() is None:
                                first.wait(timeout=3)
                            if ready.exists():
                                deadline = time.monotonic() + 3
                                while not child_done.exists() and time.monotonic() < deadline:
                                    time.sleep(0.02)
                                self.assertTrue(child_done.exists(), "background descendant did not stop after release")

    def test_ci_check_managed_runner_skips_local_lock_and_uses_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-ci-managed-") as temp:
            root = Path(temp)
            project = root / "project"
            script_dir = project / ".infra/bin"
            script_dir.mkdir(parents=True)
            script = script_dir / "ci-check.sh"
            shutil.copyfile(REPO / "assets/project-bootstrap/files/.infra/bin/ci-check.sh", script)
            script.chmod(0o755)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            worker = project / "worker"
            worker.mkdir()
            (worker / "package.json").write_text('{"scripts":{"build:test-worker":"build fixture"}}\n', encoding="utf-8")
            for executable in ("node", "corepack"):
                stub = bin_dir / executable
                stub.write_text(
                    '#!/usr/bin/env bash\nprintf "' + executable + ':%s:%s\\n" "$PWD" "$*" >> "$CALLS"\n',
                    encoding="utf-8",
                )
                stub.chmod(0o755)
            calls = root / "calls"
            bootstrap = project / ".infra/bootstrap.sh"
            bootstrap.write_text(
                '#!/usr/bin/env bash\nprintf "bootstrap:%s\\n" "$*" >> "$CALLS"\n',
                encoding="utf-8",
            )
            bootstrap.chmod(0o755)
            env = os.environ | {
                "RUNNER_ENVIRONMENT": "github-hosted",
                "CALLS": str(calls),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            }

            result = subprocess.run(
                ["bash", str(script), "--managed-arg"], env=env,
                capture_output=True, text=True, timeout=3,
            )

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                calls.read_text().splitlines(),
                ["bootstrap:.infra/bin/ci-check.sh --managed-arg"],
            )
            self.assertFalse((project / ".infra/ci-check.pid.lock").exists())

    def test_alignment_runs_strict_clippy_and_propagates_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-align-clippy-") as temp:
            root = Path(temp)
            project = root / "project"
            shared = root / "shared"
            project.mkdir()
            shared.mkdir()
            call_log = root / "calls"
            manager = root / "manager"
            manager.write_text(
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" >> "$CALL_LOG"\n'
                'case "$*" in\n'
                '  *rs-infra-ci*) exit "${CLIPPY_STATUS:-0}" ;;\n'
                '  *) exit "${STYLE_STATUS:-0}" ;;\n'
                'esac\n'
            )
            manager.chmod(0o755)
            env = os.environ | {
                "RS_INFRA_PROJECT_ROOT": str(project),
                "RS_INFRA_SHARED_ROOT": str(shared),
                "RS_INFRA_TOOLS_BIN": str(manager),
                "RS_INFRA_CACHE_DIR": str(root / "cache"),
                "CALL_LOG": str(call_log),
            }
            scripts = (BOOTSTRAP, REPO / ".infra/bootstrap.sh", REPO / "assets/bootstrap.sh")
            for bootstrap in scripts:
                for style_status, clippy_status, args in (
                    (0, 0, []), (0, 23, []), (17, 0, []),
                    (0, 23, ["--dry-run"]), (0, 23, ["--help"]),
                ):
                    with self.subTest(script=bootstrap, style=style_status, clippy=clippy_status, args=args):
                        call_log.write_text("")
                        result = subprocess.run(
                            ["bash", str(bootstrap), ".infra/bin/align-ci.sh", *args],
                            env=env | {"STYLE_STATUS": str(style_status), "CLIPPY_STATUS": str(clippy_status)},
                            capture_output=True, text=True, timeout=3,
                        )
                        expected_status = style_status or (0 if args else clippy_status)
                        self.assertEqual(result.returncode, expected_status, result.stderr)
                        calls = call_log.read_text().splitlines()
                        self.assertIn("rs-infra-style", calls[0])
                        if style_status or args:
                            self.assertEqual(len(calls), 1)
                        else:
                            self.assertEqual(len(calls), 2)
                            self.assertEqual(
                                calls[1],
                                f"latest --project {project} --tool rs-infra-ci -- "
                                f"--project {project} --only clippy check",
                            )

    def test_entrypoints_dispatch_without_reentering_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bootstrap-dispatch-") as temp:
            root = Path(temp)
            project = root / "project"
            shared = root / "shared"
            manager = root / "manager"
            call_log = root / "manager-args.txt"

            project_bootstrap = project / ".infra/bootstrap.sh"
            shared_bootstrap = shared / ".infra/bootstrap.sh"
            project_bootstrap.parent.mkdir(parents=True)
            shared_bootstrap.parent.mkdir(parents=True)
            shutil.copyfile(BOOTSTRAP, project_bootstrap)
            shutil.copyfile(BOOTSTRAP, shared_bootstrap)
            project_bootstrap.chmod(0o755)
            shared_bootstrap.chmod(0o755)

            shared_bin = shared / ".infra/bin"
            shared_bin.mkdir(parents=True)
            for entrypoint in (
                "align-ci", "ci-check", "coverage", "dependency-update",
                "infra-tool", "prepare-local-path-dependencies", "update-dependencies-by-prefix",
                "style-check",
            ):
                shared_entrypoint = shared_bin / f"{entrypoint}.sh"
                shared_entrypoint.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    'root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)\n'
                    f'exec "$root/.infra/bootstrap.sh" .infra/bin/{entrypoint}.sh "$@"\n'
                )
                shared_entrypoint.chmod(0o755)

            shared_lib = shared / ".infra/lib"
            shared_lib.mkdir(parents=True)
            for name in (
                "infra-tool",
                "prepare-local-path-dependencies",
                "dependency-update",
                "coverage-report",
            ):
                helper = shared_lib / f"{name}.sh"
                helper.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    f'printf \'{name}\\n\' >> "$CALL_LOG"\n'
                    'if [ "$#" -gt 0 ]; then printf \'%s\\n\' "$@" >> "$CALL_LOG"; fi\n'
                )
                helper.chmod(0o755)

            (shared_lib / "cleanup-build-artifacts.sh").write_text(
                "cleanup_build_artifacts() {\n"
                "  local task_status=$?\n"
                "  rm -f -- \"$project_root/target/ci-artifact\"\n"
                "  printf 'cleanup:%s\\n' \"$task_status\" >> \"$CALL_LOG\"\n"
                "  return \"$task_status\"\n"
                "}\n"
                "if [ -z \"${RS_INFRA_CLEANUP_OWNER_PID:-}\" ]; then\n"
                "  export RS_INFRA_CLEANUP_OWNER_PID=$$\n"
                "  trap cleanup_build_artifacts EXIT\n"
                "fi\n"
            )

            manager.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                'printf \'%s\\n\' "$@" >> "$CALL_LOG"\n'
                'exit "${MANAGER_EXIT_STATUS:-0}"\n'
            )
            manager.chmod(0o755)

            env = os.environ.copy()
            env.update(
                RS_INFRA_PROJECT_ROOT=str(project),
                RS_INFRA_SHARED_ROOT=str(shared),
                RS_INFRA_TOOLS_BIN=str(manager),
                RS_INFRA_CACHE_DIR=str(root / "cache"),
                CALL_LOG=str(call_log),
            )
            cases = {
                "align-ci": [
                    "latest",
                    "--project",
                    str(project),
                    "--tool",
                    "rs-infra-style",
                    "--",
                    "--project",
                    str(project),
                    "fix",
                    "--dry-run",
                ],
                "ci-check": ["latest", "--project", str(project), "--tool", "rs-infra-ci", "--", "--project", str(project), "--dry-run", "check"],
                "coverage": ["latest", "--project", str(project), "--tool", "rs-infra-coverage", "--", "--project", str(project), "collect", "--dry-run"],
                "style-check": ["latest", "--project", str(project), "--tool", "rs-infra-style", "--", "--project", str(project), "check", "--dry-run"],
                "update-dependencies-by-prefix": [
                    "latest", "--project", str(project), "--tool", "rs-infra-dependency", "--",
                    "--project", str(project), "update-prefix", "--prefix", "qubit-", "--dry-run",
                ],
            }
            for entrypoint, expected in cases.items():
                call_log.unlink(missing_ok=True)
                if entrypoint == "ci-check":
                    (project / "target").mkdir(parents=True, exist_ok=True)
                    (project / "target/ci-artifact").touch()
                arguments = ["--prefix", "qubit-", "--dry-run"] if entrypoint == "update-dependencies-by-prefix" else ["--dry-run"]
                result = subprocess.run(
                    ["bash", str(project_bootstrap), f".infra/bin/{entrypoint}.sh", *arguments],
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=3,
                )
                self.assertEqual(result.returncode, 0, f"{entrypoint}: {result.stdout}{result.stderr}")
                expected_log = expected
                if entrypoint in {"align-ci", "ci-check", "coverage", "style-check", "update-dependencies-by-prefix"}:
                    expected_log = ["prepare-local-path-dependencies", *expected]
                if entrypoint == "coverage":
                    expected_log.append("coverage-report")
                if entrypoint == "ci-check":
                    expected_log.append("cleanup:0")
                    self.assertFalse((project / "target/ci-artifact").exists())
                self.assertEqual(call_log.read_text().splitlines(), expected_log, entrypoint)

            call_log.unlink(missing_ok=True)
            (project / "target").mkdir(parents=True, exist_ok=True)
            failed_artifact = project / "target/ci-artifact"
            failed_artifact.touch()
            failed_env = env | {"MANAGER_EXIT_STATUS": "23"}
            failed_result = subprocess.run(
                ["bash", str(project_bootstrap), ".infra/bin/ci-check.sh"],
                env=failed_env,
                text=True,
                capture_output=True,
                timeout=3,
            )
            self.assertEqual(failed_result.returncode, 23, failed_result.stdout + failed_result.stderr)
            self.assertFalse(failed_artifact.exists())
            self.assertEqual(call_log.read_text().splitlines()[-1], "cleanup:23")

            call_log.unlink(missing_ok=True)
            result = subprocess.run(
                ["bash", str(project_bootstrap), ".infra/bin/dependency-update.sh", "--check"],
                env=env,
                text=True,
                capture_output=True,
                timeout=3,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(call_log.read_text().splitlines(), ["prepare-local-path-dependencies", "latest", "--project", str(project), "--tool", "rs-infra-dependency", "--", "--project", str(project), "--recursive", "check"])

            call_log.unlink(missing_ok=True)
            result = subprocess.run(
                ["bash", str(project_bootstrap), ".infra/bin/dependency-update.sh"],
                env=env,
                text=True,
                capture_output=True,
                timeout=3,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                call_log.read_text().splitlines(),
                [
                    "prepare-local-path-dependencies",
                    "latest", "--project", str(project), "--tool", "rs-infra-dependency", "--", "--project", str(project), "--recursive", "sync",
                    "latest", "--project", str(project), "--tool", "rs-infra-dependency", "--", "--project", str(project), "--recursive", "check",
                ],
            )

            local = shared / ".infra/lib"
            local_cases = {
                "infra-tool": ("infra-tool", ["rs-infra-style", "check"]),
                "prepare-local-path-dependencies": ("prepare-local-path-dependencies", ["--dry-run"]),
            }
            for entrypoint, (helper, args) in local_cases.items():
                call_log.unlink(missing_ok=True)
                result = subprocess.run(
                    ["bash", str(project_bootstrap), f".infra/bin/{entrypoint}.sh", *args],
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=3,
                )
                self.assertEqual(result.returncode, 0, f"{entrypoint}: {result.stdout}{result.stderr}")
                self.assertEqual(call_log.read_text().splitlines(), [helper, *args], entrypoint)

            call_log.unlink(missing_ok=True)
            result = subprocess.run(
                ["bash", str(project_bootstrap), ".infra/bin/project-ci-check.sh"],
                env=env,
                text=True,
                capture_output=True,
                timeout=3,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("unsupported infrastructure entrypoint", result.stderr)
            self.assertFalse(call_log.exists())

    def make_bootstrap_fixture(self, root: Path, bootstrap: Path) -> tuple[dict[str, str], str, Path]:
        """Build an isolated fake manager cache for exercising a bootstrap entrypoint."""
        revision = "0123456789abcdef0123456789abcdef01234567"
        project = root / "project"
        project.mkdir(parents=True)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "git").write_text(
            "#!/usr/bin/env bash\n"
            'printf "%s\\n" "$*" >> "$GIT_LOG"\n'
            'case "$1" in\n'
            f'  ls-remote) printf "%s\\trefs/heads/main\\n" "{revision}" ;;\n'
            '  init)\n'
            '    mkdir -p "$2/.git" "$2/.infra/lib"\n'
            "    printf '#!/usr/bin/env bash\\n"
            'printf "%%s\\n" "${CARGO_TARGET_DIR-<unset>}" >> "$DOWNSTREAM_ENV_LOG"\\n'
            "exit 0\\n' > \"$2/.infra/lib/infra-tool.sh\"\n"
            '    chmod +x "$2/.infra/lib/infra-tool.sh" ;;\n'
            '  -C)\n'
            '    case "$3" in\n'
            '      cat-file) exit 1 ;;\n'
            '      rev-parse) if [[ "${4:-}" == --show-toplevel ]]; then printf "%s\\n" "$2"; else printf "%s\\n" "$FAKE_REVISION"; fi ;;\n'
            '      remote) printf "%s\\n" "${FAKE_MANAGER_SOURCE:-https://github.com/qubit-ltd/rs-infra-tools.git}" ;;\n'
            '      status) if [[ "${FIXTURE_MANAGER_DIRTY:-}" == yes ]]; then printf " M dirty-file\\n"; fi ;;\n'
            '      *) exit 0 ;;\n'
            '    esac ;;\n'
            '  *) exit 0 ;;\n'
            'esac\n'
        )
        (bin_dir / "rustc").write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "${1:-}" == -vV ]]; then echo "host: x86_64-unknown-linux-gnu"; '
            'else echo "rustc 1.94.0 (fake)"; fi\n'
        )
        manager_stub = root / "manager-stub"
        manager_stub.write_text(
            "#!/usr/bin/env bash\n"
            'printf "%s\\n" "${CARGO_TARGET_DIR-<unset>}" >> "$DOWNSTREAM_ENV_LOG"\n'
            'exit 0\n'
        )
        manager_stub.chmod(0o755)
        (bin_dir / "cargo").write_text(
            "#!/usr/bin/env bash\n"
            'for arg in "$@"; do if [[ "$arg" == */Cargo.toml ]]; then [[ "$(cd "${arg%/*}" && pwd -P)" == "$(pwd -P)" ]] || exit 2; fi; done\n'
            'printf "%s|%s|%s\\n" "$*" "${CARGO_TARGET_DIR-<unset>}" "${PATH}" >> "$CARGO_LOG"\n'
            'if [[ "${1:-}" == run ]]; then printf "%s|%s|%s|%s|%s|%s|%s\\n" "${RUSTC-<unset>}" "${RUSTC_WRAPPER-<unset>}" "${RUSTC_WORKSPACE_WRAPPER-<unset>}" "${RUSTUP_TOOLCHAIN-<unset>}" "${RUSTFLAGS-<unset>}" "${CARGO_ENCODED_RUSTFLAGS-<unset>}" "${RUSTDOC-<unset>}" >> "$RUNTIME_ENV_LOG"; fi\n'
            'if [[ "$*" == *prewarm* ]]; then exit "${CARGO_PREWARM_EXIT_STATUS:-0}"; fi\n'
            'if [[ "${1:-}" == build ]]; then\n'
            '  mkdir -p "$FIXTURE_CARGO_TARGET_DIR/release"\n'
            '  cp "$MANAGER_STUB" "$FIXTURE_CARGO_TARGET_DIR/release/rs-infra-tools"\n'
            'fi\n'
        )
        for command in ("git", "rustc", "cargo"):
            (bin_dir / command).chmod(0o755)
        env = os.environ | {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(root),
            "XDG_CACHE_HOME": str(root / "cache-home"),
            "RS_INFRA_CACHE_DIR": str(root / "cache"),
            "RS_INFRA_PROJECT_ROOT": str(project),
            "RS_INFRA_NETWORK_MAX_ATTEMPTS": "1",
            "RS_INFRA_BOOTSTRAP_LOCK_TIMEOUT_SECONDS": "1",
            "FAKE_REVISION": revision,
            "FAKE_MANAGER_SOURCE": "https://github.com/qubit-ltd/rs-infra-tools.git",
            "GIT_LOG": str(root / "cache" / "git.log"),
            "CARGO_LOG": str(root / "cache" / "cargo.log"),
            "RUNTIME_ENV_LOG": str(root / "cache" / "runtime-env.log"),
            "DOWNSTREAM_ENV_LOG": str(root / "cache" / "downstream-env.log"),
            "MANAGER_STUB": str(manager_stub),
            "FIXTURE_CARGO_TARGET_DIR": str(root / "cache" / "rs-infra" / "build" / "manager" / revision / "x86_64-unknown-linux-gnu/rustc_1.94.0_(fake)"),
        }
        for name in ("RS_INFRA_SHARED_ROOT", "RS_INFRA_TOOLS_BIN", "RS_INFRA_BIN_DIR"):
            env.pop(name, None)
        env.pop("CARGO_TARGET_DIR", None)
        cache_root = Path(env["RS_INFRA_CACHE_DIR"]) / "rs-infra"
        lock = cache_root / f"locks/manager-{revision}.lock"
        return env, revision, lock

    def run_bootstrap(self, bootstrap: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(bootstrap), ".infra/bin/infra-tool.sh"],
            env=env,
            capture_output=True,
            text=True,
            timeout=6,
        )

    def test_bootstrap_manager_build_keeps_target_environment_local(self) -> None:
        for bootstrap in (REPO / "assets/project-bootstrap/files/.infra/bootstrap.sh", REPO / ".infra/bootstrap.sh", REPO / "assets/bootstrap.sh"):
            for original_target in (None, "", "caller-target"):
                with self.subTest(bootstrap=bootstrap, original_target=original_target), tempfile.TemporaryDirectory(prefix="bootstrap-manager-env-") as temp:
                    root = Path(temp)
                    env, revision, _ = self.make_bootstrap_fixture(root, bootstrap)
                    if original_target is None:
                        env.pop("CARGO_TARGET_DIR", None)
                    else:
                        original_target = str(root / original_target) if original_target else original_target
                        env["CARGO_TARGET_DIR"] = original_target
                    env["FIXTURE_CARGO_TARGET_DIR"] = original_target or f"{root}/cache/rs-infra/build/manager/{revision}/x86_64-unknown-linux-gnu/rustc_1.94.0_(fake)"
                    sentinel = root / "caller-sentinel"
                    sentinel.write_bytes(b"caller-owned\x00bytes\n")
                    sentinel.chmod(0o751)
                    env["CALLER_SENTINEL"] = str(sentinel)
                    first = self.run_bootstrap(bootstrap, env)
                    self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
                    self.assertEqual(sentinel.read_bytes(), b"caller-owned\x00bytes\n")
                    self.assertEqual(sentinel.stat().st_mode & 0o777, 0o751)
                    cargo_lines = (root / "cache" / "cargo.log").read_text().splitlines()
                    self.assertEqual(len(cargo_lines), 2)
                    manager_target = original_target or f"{root}/cache/rs-infra/build/manager/{revision}/x86_64-unknown-linux-gnu/rustc_1.94.0_(fake)"
                    self.assertTrue(cargo_lines[-1].startswith("build "))
                    self.assertEqual(cargo_lines[-1].split("|", 1)[1].split("|", 1)[0], manager_target)
                    installed = root / "cache" / "rs-infra/tools/rs-infra-tools" / revision / "x86_64-unknown-linux-gnu/rustc_1.94.0_(fake)/bin/rs-infra-tools"
                    self.assertEqual(installed.read_bytes(), Path(env["MANAGER_STUB"]).read_bytes())
                    expected = "<unset>" if original_target is None else original_target
                    self.assertEqual((root / "cache" / "downstream-env.log").read_text().splitlines(), [expected])
                    second = self.run_bootstrap(bootstrap, env)
                    self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
                    self.assertEqual(len((root / "cache" / "cargo.log").read_text().splitlines()), 2)
                    self.assertEqual((root / "cache" / "downstream-env.log").read_text().splitlines(), [expected, expected])

    def test_bootstrap_builds_and_caches_the_manager_with_its_pinned_compiler(self) -> None:
        for bootstrap in (BOOTSTRAP, REPO / ".infra/bootstrap.sh", REPO / "assets/bootstrap.sh"):
            with self.subTest(bootstrap=bootstrap), tempfile.TemporaryDirectory(prefix="bootstrap-manager-pin-") as temp:
                root = Path(temp)
                env, revision, _ = self.make_bootstrap_fixture(root, bootstrap)
                cache = Path(env["RS_INFRA_CACHE_DIR"]) / "rs-infra"
                manager = cache / "sources/rs-infra-tools" / revision
                manager.mkdir(parents=True)
                (manager / ".git").mkdir()
                (manager / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.100.1"\n')
                helper = manager / ".infra/lib/infra-tool.sh"
                helper.parent.mkdir(parents=True)
                helper.write_text('#!/usr/bin/env bash\n[[ "$RUSTUP_TOOLCHAIN" == consumer-toolchain ]]\n')
                helper.chmod(0o755)
                rustup = root / "bin/rustup"
                rustup.write_text(
                    "#!/usr/bin/env bash\n"
                    '[[ "$*" == "show active-toolchain" && -f rust-toolchain.toml && -z ${RUSTUP_TOOLCHAIN+x} ]] || exit 2\n'
                    'echo "1.100.1-fixture (overridden by manager)"\n'
                )
                rustup.chmod(0o755)
                rustc = root / "bin/rustc"
                rustc.write_text(
                    "#!/usr/bin/env bash\n"
                    '[[ "$RUSTUP_TOOLCHAIN" == "1.100.1-fixture" ]] || exit 2\n'
                    'if [[ "$1" == -vV ]]; then echo "host: fixture-host"; else echo "rustc 1.100.1"; fi\n'
                )
                cargo = root / "bin/cargo"
                cargo.rename(root / "bin/cargo-fixture")
                cargo.write_text(
                    "#!/usr/bin/env bash\n"
                    '[[ "$RUSTUP_TOOLCHAIN" == "1.100.1-fixture" && -z ${RUSTC+x}${CARGO_BUILD_RUSTC+x} ]] || exit 2\n'
                    'exec cargo-fixture "$@"\n'
                )
                cargo.chmod(0o755)
                env.update(
                    RUSTUP_TOOLCHAIN="consumer-toolchain",
                    RUSTC="consumer-rustc",
                    CARGO_BUILD_RUSTC="consumer-cargo-rustc",
                    FIXTURE_CARGO_TARGET_DIR=str(cache / "build/manager" / revision / "fixture-host/rustc_1.100.1"),
                )
                result = self.run_bootstrap(bootstrap, env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(
                    (cache / "tools/rs-infra-tools" / revision / "fixture-host/rustc_1.100.1/bin/rs-infra-tools").is_file()
                )

    def test_bootstrap_fixture_ignores_outer_cache_and_shared_manager(self) -> None:
        for bootstrap in (REPO / "assets/project-bootstrap/files/.infra/bootstrap.sh", REPO / ".infra/bootstrap.sh", REPO / "assets/bootstrap.sh"):
            for outer_target_kind in ("empty", "sentinel"):
                with self.subTest(bootstrap=bootstrap, outer_target_kind=outer_target_kind), tempfile.TemporaryDirectory(prefix="bootstrap-isolation-") as temp:
                    root = Path(temp)
                    outer_target = root / "outer-target"
                    outer_target.mkdir()
                    target_sentinel = outer_target / "do-not-touch"
                    if outer_target_kind == "sentinel":
                        target_sentinel.write_bytes(b"outer target sentinel\x00")
                        target_sentinel.chmod(0o751)
                    outer_cache = root / "outer-cache"
                    outer_cache.mkdir()
                    sentinel = root / "bypass-manager"
                    sentinel.write_text("#!/usr/bin/env bash\nprintf 'bypassed\\n' >> \"$BYPASS_LOG\"\n")
                    sentinel.chmod(0o755)
                    outer_env = {
                        "XDG_CACHE_HOME": str(outer_cache),
                        "RS_INFRA_CACHE_DIR": str(outer_cache),
                        "RS_INFRA_SHARED_ROOT": str(root / "outer-shared"),
                        "RS_INFRA_TOOLS_BIN": str(sentinel),
                        "RS_INFRA_BIN_DIR": str(root / "outer-bin"),
                        "CARGO_TARGET_DIR": str(outer_target),
                    }
                    with patch.dict(os.environ, outer_env):
                        env, _, lock = self.make_bootstrap_fixture(root, bootstrap)
                    self.assertTrue(all(name not in env for name in ("RS_INFRA_SHARED_ROOT", "RS_INFRA_TOOLS_BIN", "RS_INFRA_BIN_DIR", "CARGO_TARGET_DIR")))
                    self.assertEqual(env["RS_INFRA_CACHE_DIR"], str(root / "cache"))
                    env["BYPASS_LOG"] = str(root / "bypass.log")
                    env["FIXTURE_CARGO_TARGET_DIR"] = str(root / "cache" / "rs-infra/build/manager/0123456789abcdef0123456789abcdef01234567/x86_64-unknown-linux-gnu/rustc_1.94.0_(fake)")
                    result = self.run_bootstrap(bootstrap, env)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertFalse((root / "bypass.log").exists())
                    self.assertEqual(list(outer_cache.iterdir()), [])
                    cargo_lines = (root / "cache" / "cargo.log").read_text().splitlines()
                    self.assertEqual(len(cargo_lines), 2)
                    self.assertTrue(cargo_lines[-1].startswith("build "))
                    self.assertFalse(lock.exists())
                    if outer_target_kind == "empty":
                        self.assertEqual(list(outer_target.iterdir()), [])
                    else:
                        self.assertEqual(target_sentinel.read_bytes(), b"outer target sentinel\x00")
                        self.assertEqual(target_sentinel.stat().st_mode & 0o777, 0o751)

    def test_bootstrap_rejects_invalid_manager_overrides_before_querying_upstream(self) -> None:
        bootstraps = (BOOTSTRAP, REPO / ".infra/bootstrap.sh", REPO / "assets/bootstrap.sh")
        for bootstrap in bootstraps:
            for invalid_kind in ("missing-bin", "missing-root", "bad-root", "bad-bin"):
                with self.subTest(bootstrap=bootstrap, invalid_kind=invalid_kind), tempfile.TemporaryDirectory(prefix="bootstrap-invalid-override-") as temp:
                    root = Path(temp)
                    env, _, _ = self.make_bootstrap_fixture(root, bootstrap)
                    shared = root / "shared"
                    shared.mkdir()
                    manager = root / "manager"
                    manager.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
                    manager.chmod(0o755)
                    env["RS_INFRA_SHARED_ROOT"] = str(shared)
                    env["RS_INFRA_TOOLS_BIN"] = str(manager)
                    if invalid_kind == "missing-bin":
                        env.pop("RS_INFRA_TOOLS_BIN")
                    elif invalid_kind == "missing-root":
                        env.pop("RS_INFRA_SHARED_ROOT")
                    elif invalid_kind == "bad-root":
                        env["RS_INFRA_SHARED_ROOT"] = str(root / "absent")
                    else:
                        manager.chmod(0o644)

                    result = self.run_bootstrap(bootstrap, env)

                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("RS_INFRA_", result.stderr)
                    self.assertFalse(Path(env["GIT_LOG"]).exists())

    def test_bootstrap_uses_valid_manager_overrides_without_upstream_query(self) -> None:
        for bootstrap in (BOOTSTRAP, REPO / ".infra/bootstrap.sh", REPO / "assets/bootstrap.sh"):
            with self.subTest(bootstrap=bootstrap), tempfile.TemporaryDirectory(prefix="bootstrap-valid-override-") as temp:
                root = Path(temp)
                env, _, _ = self.make_bootstrap_fixture(root, bootstrap)
                shared = root / "shared"
                helper = shared / ".infra/lib/infra-tool.sh"
                helper.parent.mkdir(parents=True)
                call_log = root / "manager-call"
                manager = root / "manager"
                manager.write_text(
                    "#!/usr/bin/env bash\n"
                    'printf "%s\\n" "$@" > "$MANAGER_CALL_LOG"\n',
                    encoding="utf-8",
                )
                manager.chmod(0o755)
                helper.write_text(
                    '#!/usr/bin/env bash\nexec "$RS_INFRA_TOOLS_BIN" latest --project "$RS_INFRA_PROJECT_ROOT" --tool rs-infra-style -- fix "$@"\n',
                    encoding="utf-8",
                )
                helper.chmod(0o755)
                env.update(
                    RS_INFRA_SHARED_ROOT=str(shared),
                    RS_INFRA_TOOLS_BIN=str(manager),
                    MANAGER_CALL_LOG=str(call_log),
                )

                result = self.run_bootstrap(bootstrap, env)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("rs-infra-style", call_log.read_text(encoding="utf-8"))
                self.assertFalse(Path(env["GIT_LOG"]).exists())

    def test_bootstrap_lock_timeout_requires_a_bounded_decimal_value(self) -> None:
        for bootstrap in (REPO / "assets/project-bootstrap/files/.infra/bootstrap.sh", REPO / ".infra/bootstrap.sh", REPO / "assets/bootstrap.sh"):
            for timeout in ("", "0", "86401", "not-a-number", "999999999999999999999"):
                with self.subTest(bootstrap=bootstrap, timeout=timeout), tempfile.TemporaryDirectory(prefix="bootstrap-lock-timeout-") as temp:
                    root = Path(temp)
                    env, _, lock = self.make_bootstrap_fixture(root, bootstrap)
                    env["RS_INFRA_BOOTSTRAP_LOCK_TIMEOUT_SECONDS"] = timeout
                    result = self.run_bootstrap(bootstrap, env)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("invalid bootstrap lock timeout", result.stderr)
                    self.assertIn(str(lock), result.stderr)
                    self.assertFalse(lock.exists())

    def test_bootstrap_lock_rejects_stale_or_malformed_owners_without_removing_lock(self) -> None:
        for bootstrap in (REPO / "assets/project-bootstrap/files/.infra/bootstrap.sh", REPO / ".infra/bootstrap.sh", REPO / "assets/bootstrap.sh"):
            for pid_state in ("missing", "empty", "invalid", "dead", "fifo", "symlink"):
                with self.subTest(bootstrap=bootstrap, pid_state=pid_state), tempfile.TemporaryDirectory(prefix="bootstrap-stale-lock-") as temp:
                    root = Path(temp)
                    env, _, lock = self.make_bootstrap_fixture(root, bootstrap)
                    lock.mkdir(parents=True)
                    pid_file = lock / "pid"
                    if pid_state == "empty":
                        pid_file.write_text("")
                    elif pid_state == "invalid":
                        pid_file.write_text("not-a-pid\n")
                    elif pid_state == "dead":
                        pid_file.write_text("2147483647\n")
                    elif pid_state == "fifo":
                        os.mkfifo(pid_file)
                    elif pid_state == "symlink":
                        pid_file.symlink_to(root / "missing-target")
                    result = self.run_bootstrap(bootstrap, env)
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(str(lock), result.stderr)
                    self.assertIn("owner:", result.stderr)
                    self.assertIn(
                        "Before removing this lock and retrying, confirm that the original bootstrap and its cache-writing child processes have stopped.",
                        result.stderr,
                    )
                    self.assertTrue(lock.is_dir())
                    self.assertEqual(pid_file.exists() or pid_file.is_symlink(), pid_state != "missing")
                    if pid_state in {"fifo", "symlink"}:
                        self.assertIn("pid is not a regular file", result.stderr)

    def test_bootstrap_lock_reports_path_failures_and_cleans_failed_owner_write(self) -> None:
        bootstraps = (REPO / "assets/project-bootstrap/files/.infra/bootstrap.sh", REPO / ".infra/bootstrap.sh", REPO / "assets/bootstrap.sh")
        for bootstrap in bootstraps:
            with self.subTest(bootstrap=bootstrap, failure="file"), tempfile.TemporaryDirectory(prefix="bootstrap-lock-file-") as temp:
                root = Path(temp)
                env, _, lock = self.make_bootstrap_fixture(root, bootstrap)
                lock.parent.mkdir(parents=True)
                lock.write_text("not a directory")
                result = self.run_bootstrap(bootstrap, env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(lock), result.stderr)
                self.assertIn("not a directory", result.stderr)
                self.assertTrue(lock.is_file())

            with self.subTest(bootstrap=bootstrap, failure="mkdir"), tempfile.TemporaryDirectory(prefix="bootstrap-lock-mkdir-") as temp:
                root = Path(temp)
                env, _, lock = self.make_bootstrap_fixture(root, bootstrap)
                fake_bin = Path(env["PATH"].split(":", 1)[0])
                real_mkdir = shutil.which("mkdir")
                (fake_bin / "mkdir").write_text(
                    "#!/usr/bin/env bash\n"
                    f'if [[ "$1" == "{lock}" ]]; then echo "controlled mkdir failure" >&2; exit 73; fi\n'
                    f'exec "{real_mkdir}" "$@"\n'
                )
                (fake_bin / "mkdir").chmod(0o755)
                result = self.run_bootstrap(bootstrap, env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(lock), result.stderr)
                self.assertIn("controlled mkdir failure", result.stderr)
                self.assertIn("last mkdir error:", result.stderr)
                self.assertFalse(lock.exists())

            with self.subTest(bootstrap=bootstrap, failure="pid-write"), tempfile.TemporaryDirectory(prefix="bootstrap-lock-pid-") as temp:
                root = Path(temp)
                env, _, lock = self.make_bootstrap_fixture(root, bootstrap)
                fake_bin = Path(env["PATH"].split(":", 1)[0])
                real_mkdir = shutil.which("mkdir")
                (fake_bin / "mkdir").write_text(
                    "#!/usr/bin/env bash\n"
                    f'if [[ "$1" == "{lock}" ]]; then\n'
                    f'  "{real_mkdir}" "$@" || exit $?\n'
                    f'  "{real_mkdir}" "$1/pid"\n'
                    '  exit 0\n'
                    'fi\n'
                    f'exec "{real_mkdir}" "$@"\n'
                )
                (fake_bin / "mkdir").chmod(0o755)
                result = self.run_bootstrap(bootstrap, env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(lock), result.stderr)
                self.assertIn("unable to write bootstrap lock owner", result.stderr)
                self.assertFalse(lock.exists(), "the owner must clean the lock directory it acquired")

    def test_bootstrap_lock_waits_for_holder_and_acquires_after_holder_exits(self) -> None:
        for bootstrap in (REPO / "assets/project-bootstrap/files/.infra/bootstrap.sh", REPO / ".infra/bootstrap.sh", REPO / "assets/bootstrap.sh"):
            with self.subTest(bootstrap=bootstrap), tempfile.TemporaryDirectory(prefix="bootstrap-lock-contention-") as temp:
                root = Path(temp)
                env, _, lock = self.make_bootstrap_fixture(root, bootstrap)
                env["RS_INFRA_BOOTSTRAP_LOCK_TIMEOUT_SECONDS"] = "5"
                signal = root / "first-mkdir-failed"
                attempts = root / "mkdir-attempts"
                fake_bin = root / "fake-bin"
                fake_bin.mkdir()
                real_mkdir = shutil.which("mkdir")
                self.assertIsNotNone(real_mkdir)
                (fake_bin / "mkdir").write_text(
                    "#!/usr/bin/env bash\n"
                    f'if [[ "${{1:-}}" == "{lock}" ]]; then\n'
                    f'  if "{real_mkdir}" "$@"; then printf "success\\n" >> "{attempts}"; exit 0; '
                    f'else status=$?; printf "failed\\n" >> "{attempts}"; touch "{signal}"; exit "$status"; fi\n'
                    "fi\n"
                    f'exec "{real_mkdir}" "$@"\n'
                )
                (fake_bin / "mkdir").chmod(0o755)
                env["PATH"] = f"{fake_bin}:{env['PATH']}"
                lock.parent.mkdir(parents=True, exist_ok=True)
                lock.mkdir()
                (lock / "pid").write_text(f"{os.getpid()}\n")
                output_path = root / "bootstrap-output.log"
                output_file = output_path.open("w", encoding="utf-8")
                child = subprocess.Popen(
                    ["bash", str(bootstrap), ".infra/bin/infra-tool.sh"],
                    env=env,
                    stdout=output_file,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )

                def kill_child_group() -> None:
                    try:
                        os.killpg(child.pid, signal_module.SIGKILL)
                    except ProcessLookupError:
                        pass

                def child_output() -> str:
                    output_file.flush()
                    return output_path.read_text(encoding="utf-8")

                try:
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        if child.poll() is not None:
                            child.wait(timeout=2)
                            self.fail(f"bootstrap exited before observing held lock: {child_output()}")
                        if attempts.exists() and len(attempts.read_text().splitlines()) >= 2:
                            break
                        time.sleep(0.01)
                    self.assertTrue(signal.exists(), "bootstrap did not observe mkdir failure while the test held lock")
                    failed_before_release = attempts.read_text().splitlines()
                    self.assertGreaterEqual(len(failed_before_release), 2)
                    self.assertTrue(all(attempt == "failed" for attempt in failed_before_release))
                    self.assertTrue(lock.exists(), "test lock must remain held until the failure observation")
                    shutil.rmtree(lock)
                    try:
                        child.wait(timeout=6)
                    except subprocess.TimeoutExpired:
                        kill_child_group()
                        try:
                            child.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            self.fail(f"bootstrap did not stop after lock release: {child_output()}")
                        self.fail(f"bootstrap did not finish after lock release: {child_output()}")
                    output = child_output()
                    result = subprocess.CompletedProcess(child.args, child.returncode, output, "")
                    self.assertEqual(result.returncode, 0, result.stdout)
                    self.assertNotIn("timed out", result.stdout)
                    self.assertFalse(lock.exists(), "the acquired lock should be cleaned on normal exit")
                    recorded_attempts = attempts.read_text().splitlines()
                    self.assertGreaterEqual(len(recorded_attempts), 3)
                    self.assertTrue(all(attempt == "failed" for attempt in recorded_attempts[:-1]))
                    self.assertEqual(recorded_attempts[-1], "success")
                    self.assertEqual(len((root / "cache" / "cargo.log").read_text().splitlines()), 2)
                finally:
                    kill_child_group()
                    try:
                        child.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        kill_child_group()
                        try:
                            child.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
                    output_file.close()

    def test_bootstrap_term_releases_lock_after_cache_writer_exits(self) -> None:
        bootstraps = (
            REPO / "assets/project-bootstrap/files/.infra/bootstrap.sh",
            REPO / ".infra/bootstrap.sh",
            REPO / "assets/bootstrap.sh",
        )
        for bootstrap in bootstraps:
            with self.subTest(bootstrap=bootstrap), tempfile.TemporaryDirectory(prefix="bootstrap-term-lock-") as temp:
                root = Path(temp)
                env, _, lock = self.make_bootstrap_fixture(root, bootstrap)
                env["RS_INFRA_BOOTSTRAP_LOCK_TIMEOUT_SECONDS"] = "1"
                gate = root / "release-cache-writer"
                started = root / "cache-writer-started"
                signal_sent = root / "term-signal-sent"
                child_finished = root / "cache-writer-finished"
                attempts = root / "mkdir-attempts"
                cargo_log = root / "cargo-invocations"
                env.update({
                    "CACHE_WRITER_GATE": str(gate),
                    "CACHE_WRITER_STARTED": str(started),
                    "TERM_SIGNAL_SENT": str(signal_sent),
                    "CACHE_WRITER_FINISHED": str(child_finished),
                    "LOCK_ATTEMPTS": str(attempts),
                    "CARGO_INVOCATIONS": str(cargo_log),
                    "TEST_LOCK": str(lock),
                })
                fake_bin = root / "signal-bin"
                fake_bin.mkdir()
                real_mkdir = shutil.which("mkdir")
                self.assertIsNotNone(real_mkdir)
                (fake_bin / "mkdir").write_text(
                    "#!/usr/bin/env bash\n"
                    'if [[ "${1:-}" == "$TEST_LOCK" ]]; then\n'
                    f'  if "{real_mkdir}" "$@"; then printf "success\\n" >> "$LOCK_ATTEMPTS"; exit 0; '
                    'else status=$?; printf "failed\\n" >> "$LOCK_ATTEMPTS"; exit "$status"; fi\n'
                    "fi\n"
                    f'exec "{real_mkdir}" "$@"\n'
                )
                (fake_bin / "mkdir").chmod(0o755)
                cargo = Path(env["PATH"].split(":", 1)[0]) / "cargo"
                cargo.write_text(
                    "#!/usr/bin/env bash\n"
                    'printf "%s\\n" "$*" >> "$CARGO_INVOCATIONS"\n'
                    'case " $* " in\n'
                    '  *" build "*)\n'
                    '    touch "$CACHE_WRITER_STARTED"\n'
                    '    kill -TERM "$(cat "$TEST_LOCK/pid")"\n'
                    '    touch "$TERM_SIGNAL_SENT"\n'
                    '    while [[ ! -e "$CACHE_WRITER_GATE" ]]; do sleep 0.02; done\n'
                    '    touch "$CACHE_WRITER_FINISHED"\n'
                    '    mkdir -p "$FIXTURE_CARGO_TARGET_DIR/release"\n'
                    '    cp "$MANAGER_STUB" "$FIXTURE_CARGO_TARGET_DIR/release/rs-infra-tools"\n'
                    '    ;;\n'
                    'esac\n'
                )
                cargo.chmod(0o755)
                env["PATH"] = f"{fake_bin}:{env['PATH']}"
                output_path = root / "bootstrap-output.log"
                output_file = output_path.open("w", encoding="utf-8")
                parent = subprocess.Popen(
                    ["bash", str(bootstrap), ".infra/bin/infra-tool.sh"],
                    env=env,
                    stdout=output_file,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )

                def kill_parent_group() -> None:
                    try:
                        os.killpg(parent.pid, signal_module.SIGKILL)
                    except ProcessLookupError:
                        pass

                def parent_output() -> str:
                    output_file.flush()
                    return output_path.read_text(encoding="utf-8")

                try:
                    deadline = time.monotonic() + 4
                    while not signal_sent.exists() and time.monotonic() < deadline:
                        if parent.poll() is not None:
                            self.fail(f"bootstrap exited before cache writer started: {parent_output()}")
                        time.sleep(0.01)
                    self.assertTrue(started.exists(), f"fake cargo did not begin its build: {parent_output()}")
                    self.assertTrue(signal_sent.exists(), "fake cargo did not send TERM to its bootstrap parent")
                    self.assertIsNone(parent.poll(), "Bash must wait for its signaled cache writer")
                    self.assertTrue(lock.is_dir(), "the parent lock must remain while its child is gated")
                    self.assertEqual((lock / "pid").read_text().strip(), str(parent.pid))

                    competitor = self.run_bootstrap(bootstrap, env)
                    self.assertNotEqual(competitor.returncode, 0, competitor.stdout + competitor.stderr)
                    self.assertIn("timed out waiting for bootstrap lock", competitor.stderr)
                    self.assertIn(str(lock), competitor.stderr)
                    self.assertIn(
                        "Before removing this lock and retrying, confirm that the original bootstrap and its cache-writing child processes have stopped.",
                        competitor.stderr,
                    )
                    self.assertTrue(lock.is_dir(), "a competing bootstrap must not remove the parent's lock")
                    cargo_calls = cargo_log.read_text().splitlines()
                    self.assertEqual(len(cargo_calls), 2)
                    self.assertTrue(cargo_calls[0].startswith("fetch "))
                    self.assertTrue(cargo_calls[1].startswith("build "))

                    gate.touch()
                    try:
                        parent.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        self.fail(f"bootstrap did not exit after cache writer completed: {parent_output()}")
                    self.assertTrue(child_finished.exists(), "the cache writer must finish before Bash exits")
                    self.assertEqual(parent.returncode, 143, parent_output())
                    self.assertIn("received TERM", parent_output())
                    self.assertIn(str(lock), parent_output())
                    self.assertIn("waiting for cache-writing child processes", parent_output())
                    self.assertFalse(lock.exists(), "TERM must release the lock after the writer exits")
                    self.assertEqual(attempts.read_text().splitlines()[0], "success")
                    self.assertTrue(all(value == "failed" for value in attempts.read_text().splitlines()[1:]))
                finally:
                    gate.touch(exist_ok=True)
                    kill_parent_group()
                    try:
                        parent.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        kill_parent_group()
                        try:
                            parent.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
                    output_file.close()

    def test_bootstrap_supports_one_hundred_concurrent_callers(self) -> None:
        bootstrap = REPO / "assets/project-bootstrap/files/.infra/bootstrap.sh"
        with tempfile.TemporaryDirectory(prefix="bootstrap-100-callers-") as temp:
            root = Path(temp)
            env, _, lock = self.make_bootstrap_fixture(root, bootstrap)
            env["RS_INFRA_BOOTSTRAP_LOCK_TIMEOUT_SECONDS"] = "60"
            cargo = Path(env["PATH"].split(os.pathsep, 1)[0]) / "cargo"
            cargo.write_text(
                cargo.read_text(encoding="utf-8").replace(
                    'if [[ "${1:-}" == build ]]; then\n',
                    'if [[ "${1:-}" == build ]]; then\n'
                    '  sleep 1\n',
                ),
                encoding="utf-8",
            )
            processes = [
                subprocess.Popen(
                    ["bash", str(bootstrap), ".infra/bin/infra-tool.sh"],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for _ in range(100)
            ]
            results: list[tuple[int, str]] = []
            for process in processes:
                _, stderr = process.communicate(timeout=90)
                results.append((process.returncode, stderr))

            failures = [(code, stderr) for code, stderr in results if code != 0]
            self.assertEqual(failures, [])
            cargo_calls = (root / "cache" / "cargo.log").read_text().splitlines()
            self.assertEqual(len(cargo_calls), 2, cargo_calls)
            self.assertTrue(cargo_calls[0].startswith("fetch "))
            self.assertTrue(cargo_calls[1].startswith("build "))
            self.assertEqual(len((root / "cache" / "downstream-env.log").read_text().splitlines()), 100)
            self.assertFalse(lock.exists())


class CargoPathBranchDispatchTests(unittest.TestCase):
    def make_fixture(
        self,
        root: Path,
        branch: str | None = "dev-starfish",
        dependency_path: str = "../dependency",
    ) -> tuple[Path, Path, str, str]:
        project = root / "project"
        project.mkdir()
        remote = root / "remote"
        remote.mkdir()
        (remote / "Cargo.toml").write_text(
            '[package]\nname = "fixture-dependency"\nversion = "0.1.0"\n', encoding="utf-8"
        )
        (remote / "marker.txt").write_text("default branch\n", encoding="utf-8")
        self.git(remote, "init", "-b", "main")
        self.git(remote, "add", ".")
        self.git(
            remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "default"
        )
        default_sha = self.git(remote, "rev-parse", "HEAD")
        self.git(remote, "switch", "-c", "dev-starfish")
        (remote / "marker.txt").write_text("dev-starfish branch\n", encoding="utf-8")
        self.git(remote, "add", "marker.txt")
        self.git(
            remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "dev-starfish"
        )
        branch_sha = self.git(remote, "rev-parse", "HEAD")
        bare = root / "origin.git"
        subprocess.run(["git", "clone", "--bare", str(remote), str(bare)], capture_output=True, text=True, check=True)
        self.git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
        metadata = f'\n[workspace.metadata.rs-infra.path-dependencies."../dependency"]\ngit = "{bare.as_uri()}"\n'
        if branch is not None:
            metadata += f'branch = "{branch}"\n'
        (project / "Cargo.toml").write_text(
            f'[workspace]\nmembers = []\n\n[dependencies]\nfixture-dependency = {{ path = "{dependency_path}" }}\n' + metadata,
            encoding="utf-8",
        )
        return project, bare, default_sha, branch_sha

    def add_nested_package_to_branch(self, remote: Path) -> str:
        work = remote.parent / "branch-update"
        subprocess.run(["git", "clone", "--branch", "dev-starfish", str(remote), str(work)], capture_output=True, text=True, check=True)
        nested = work / "nested"
        nested.mkdir()
        (nested / "Cargo.toml").write_text(
            '[package]\nname = "fixture-dependency"\nversion = "0.1.0"\n', encoding="utf-8"
        )
        self.git(work, "add", "nested/Cargo.toml")
        self.git(work, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "add nested package")
        self.git(work, "push", "origin", "dev-starfish")
        return self.git(work, "rev-parse", "HEAD")

    @staticmethod
    def git(directory: Path, *args: str) -> str:
        result = subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def prepare(self, project: Path, branch: str | None = "dev-starfish") -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(RS_INFRA_PROJECT_ROOT=str(project), RS_INFRA_NETWORK_MAX_ATTEMPTS="1")
        if branch == "unknown-branch":
            manifest = project / "Cargo.toml"
            manifest.write_text(
                manifest.read_text(encoding="utf-8").replace('branch = "dev-starfish"', 'branch = "unknown-branch"'),
                encoding="utf-8",
            )
        return subprocess.run(
            ["bash", str(REPO / ".infra/lib/prepare-local-path-dependencies.sh")],
            env=env, capture_output=True, text=True, timeout=20,
        )

    def test_missing_checkout_uses_configured_branch_sha(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cargo-path-branch-") as temp:
            root = Path(temp)
            project, _, default_sha, branch_sha = self.make_fixture(root)
            result = self.prepare(project)
            checkout = root / "dependency"
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotEqual(default_sha, branch_sha)
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), branch_sha)
            self.assertEqual(self.git(checkout, "branch", "--show-current"), "dev-starfish")
            self.assertEqual((checkout / "marker.txt").read_text(encoding="utf-8"), "dev-starfish branch\n")
            self.assertIn(branch_sha, result.stdout)
            self.assertIn(str(checkout.resolve()), result.stdout)

    def test_unknown_branch_fails_and_cleans_staging_without_final_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cargo-path-unknown-branch-") as temp:
            root = Path(temp)
            project, _, _, _ = self.make_fixture(root)
            result = self.prepare(project, branch="unknown-branch")
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((root / "dependency").exists())
            self.assertEqual(list(root.glob(".dependency.prepare.*")), [])
            self.assertFalse((root / ".dependency.prepare-publish.lock").exists())

    def test_missing_branch_configuration_keeps_default_checkout_behavior(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cargo-path-default-branch-") as temp:
            root = Path(temp)
            project, _, default_sha, branch_sha = self.make_fixture(root, branch=None)
            result = self.prepare(project, branch=None)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            checkout = root / "dependency"
            self.assertNotEqual(default_sha, branch_sha)
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), default_sha)
            self.assertEqual((checkout / "marker.txt").read_text(encoding="utf-8"), "default branch\n")

    def test_existing_checkout_on_different_branch_fails_without_changes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cargo-path-existing-") as temp:
            root = Path(temp)
            project, remote, default_sha, branch_sha = self.make_fixture(root)
            checkout = root / "dependency"
            subprocess.run(
                ["git", "clone", "--branch", "main", str(remote), str(checkout)],
                capture_output=True,
                text=True,
                check=True,
            )
            result = self.prepare(project)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), default_sha)
            self.assertEqual(self.git(checkout, "branch", "--show-current"), "main")
            self.assertEqual((checkout / "marker.txt").read_text(encoding="utf-8"), "default branch\n")
            self.assertNotEqual(default_sha, branch_sha)

    def test_existing_checkout_on_different_branch_at_configured_tip_is_reused(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cargo-path-existing-same-tip-") as temp:
            root = Path(temp)
            project, _, _, branch_sha = self.make_fixture(root)
            checkout = root / "dependency"
            result = self.prepare(project)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.git(checkout, "switch", "-c", "local-development")
            marker = checkout / "marker.txt"
            marker.write_text("local edit\n", encoding="utf-8")

            result = self.prepare(project)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), branch_sha)
            self.assertEqual(self.git(checkout, "branch", "--show-current"), "local-development")
            self.assertEqual(marker.read_text(encoding="utf-8"), "local edit\n")

    def test_existing_checkout_with_wrong_source_fails_without_changes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cargo-path-existing-source-") as temp:
            root = Path(temp)
            project, remote, _, branch_sha = self.make_fixture(root)
            checkout = root / "dependency"
            subprocess.run(
                ["git", "clone", "--branch", "dev-starfish", str(remote), str(checkout)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.git(checkout, "remote", "set-url", "origin", (root / "different-origin.git").as_uri())

            result = self.prepare(project)

            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), branch_sha)
            self.assertEqual(self.git(checkout, "branch", "--show-current"), "dev-starfish")
            self.assertEqual(
                self.git(checkout, "remote", "get-url", "origin"), (root / "different-origin.git").as_uri()
            )

    def test_existing_detached_checkout_is_accepted_when_commit_is_in_branch_ref(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cargo-path-existing-detached-") as temp:
            root = Path(temp)
            project, remote, _, branch_sha = self.make_fixture(root)
            checkout = root / "dependency"
            subprocess.run(
                ["git", "clone", "--branch", "dev-starfish", str(remote), str(checkout)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.git(checkout, "checkout", "--detach", branch_sha)

            result = self.prepare(project)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), branch_sha)
            self.assertEqual(self.git(checkout, "branch", "--show-current"), "")

    def test_existing_detached_checkout_outside_branch_ref_fails_without_changes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cargo-path-existing-unrelated-detached-") as temp:
            root = Path(temp)
            project, remote, _, _ = self.make_fixture(root)
            checkout = root / "dependency"
            subprocess.run(
                ["git", "clone", "--branch", "dev-starfish", str(remote), str(checkout)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.git(checkout, "checkout", "--orphan", "unrelated")
            (checkout / "marker.txt").write_text("unrelated commit\n", encoding="utf-8")
            self.git(checkout, "add", "marker.txt")
            self.git(
                checkout,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-m",
                "unrelated",
            )
            unrelated_sha = self.git(checkout, "rev-parse", "HEAD")
            self.git(checkout, "checkout", "--detach", unrelated_sha)

            result = self.prepare(project)

            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), unrelated_sha)
            self.assertEqual(self.git(checkout, "branch", "--show-current"), "")
            self.assertEqual((checkout / "marker.txt").read_text(encoding="utf-8"), "unrelated commit\n")

    def test_existing_checkout_without_branch_configuration_keeps_old_behavior(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cargo-path-existing-default-") as temp:
            root = Path(temp)
            project, remote, default_sha, _ = self.make_fixture(root, branch=None)
            checkout = root / "dependency"
            subprocess.run(
                ["git", "clone", "--branch", "main", str(remote), str(checkout)],
                capture_output=True,
                text=True,
                check=True,
            )

            result = self.prepare(project, branch=None)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), default_sha)
            self.assertEqual(self.git(checkout, "branch", "--show-current"), "main")

    def test_missing_nested_package_fails_before_publish_and_retry_succeeds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cargo-path-missing-package-") as temp:
            root = Path(temp)
            project, remote, _, _ = self.make_fixture(root, dependency_path="../dependency/nested")
            result = self.prepare(project)
            checkout = root / "dependency"
            self.assertNotEqual(result.returncode, 0, "the requested nested package is absent from the branch")
            self.assertFalse(checkout.exists(), "invalid repository snapshot must not be published")
            self.assertEqual(list(root.glob(".dependency.prepare.*")), [])
            self.assertFalse((root / ".dependency.prepare-publish.lock").exists())

            expected_sha = self.add_nested_package_to_branch(remote)
            retried = self.prepare(project)
            self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), expected_sha)
            self.assertTrue((checkout / "nested/Cargo.toml").is_file())


if __name__ == "__main__":
    unittest.main()
