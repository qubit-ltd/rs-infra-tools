// =============================================================================
//    Copyright (c) 2025 - 2026 Haixing Hu.
//
//    SPDX-License-Identifier: Apache-2.0
//
//    Licensed under the Apache License, Version 2.0.
// =============================================================================
//! Resolves and runs the latest upstream tool revisions from a shared cache.

use std::env;
use std::fs;
use std::path::Path;
use std::path::PathBuf;
use std::process::Command;
use std::thread;
use std::time::Duration;

use anyhow::Context;
use anyhow::Result;
use anyhow::bail;
use sha2::Digest;
use sha2::Sha256;

// Publishes an explicitly selected analyzer into a project.
#[path = "runtime/internal/cache_lock.rs"]
mod cache_lock;
mod resolved_tool;
#[path = "runtime/internal/sccache.rs"]
mod sccache;
#[path = "runtime/internal/style_install.rs"]
mod style_install;
mod tool;

use self::cache_lock::CacheLock;
use self::resolved_tool::ResolvedTool;
use self::tool::Tool;

const TOOLS: &[Tool] = &[
    Tool::new("rs-infra-ci", "rs-infra-ci", "qubit-infra-ci"),
    Tool::new("rs-infra-coverage", "rs-infra-coverage", "qubit-infra-coverage"),
    Tool::new("rs-infra-dependency", "rs-infra-dependency", "qubit-infra-dependency"),
    Tool::new("rs-infra-pages", "rs-infra-pages", "qubit-infra-pages"),
    Tool::new("rs-infra-platform", "rs-infra-platform", "qubit-infra-platform"),
    Tool::new("rs-infra-style", "rs-infra-style", "qubit-infra-style"),
    Tool::new("rs-infra-verify", "rs-infra-verify", "qubit-infra-verify"),
];
/// Local Cargo slot runner, resolved only for workloads that use it.
const CARGO_RUNNER: Tool = Tool::new("cargo-run", "rs-infra-cargo", "qubit-infra-cargo");
const MANAGER: Tool = Tool::new("rs-infra-tools", "rs-infra-tools", "qubit-infra-tools");

/// Resolves the latest main revision, builds it once in the user cache, and
/// runs it.
///
/// When `tool` is `rs-infra-ci`, all supported task tools are prepared and
/// exposed through `RS_INFRA_BIN_DIR` so the CI orchestrator uses the same
/// revision snapshot. Remote main lookup and Git/Cargo dependency fetches use
/// bounded retries.
///
/// # Parameters
///
/// - `project`: project directory used as the child process working directory.
/// - `tool`: supported infrastructure tool name.
/// - `args`: arguments forwarded to the selected executable.
///
/// # Returns
///
/// The child process exit code, or `1` when it exits without a numeric code.
///
/// # Errors
///
/// Returns an error if tool resolution, cache preparation, or process startup
/// fails.
pub fn run_latest(project: &Path, tool: &str, args: &[String]) -> Result<i32> {
    let selected = find_tool(tool)?;
    let use_runner = uses_cargo_runner(selected.name, args);
    let existing_runner = if use_runner { cargo_runner_on_path()? } else { None };
    let mut names = vec![selected.name];
    if selected.name == "rs-infra-ci" {
        names.extend(TOOLS.iter().map(|item| item.name).filter(|name| *name != selected.name));
    }

    if use_runner && existing_runner.is_none() {
        names.push(CARGO_RUNNER.name);
    }

    let cache = cache_root()?.join("rs-infra");
    // The stable project bootstrap uses this checkout for the dynamic shell
    // entrypoints and shared libraries invoked by infrastructure tools.
    let manager_source = manager_source(&cache)?;
    let toolchain = manager_toolchain(&manager_source)?;
    let host = host_target(toolchain.as_deref())?;
    let rustc_release = rustc_release(toolchain.as_deref())?;
    let mut resolved = Vec::with_capacity(names.len());
    for name in names {
        let selected = find_tool(name)?;
        let revision = resolve_main(selected)?;
        let tool_cache = cache
            .join("tools")
            .join(selected.name)
            .join(&revision)
            .join(&host)
            .join(&rustc_release);
        let lock_path = cache
            .join("locks")
            .join(format!("{}-{revision}-{host}-{rustc_release}.lock", selected.name));
        let _lock = CacheLock::acquire(&lock_path)?;
        let source_dir = cache.join("sources").join(selected.name).join(&revision);
        let executable = ensure_built(selected, &revision, &source_dir, &tool_cache, toolchain.as_deref())?;
        resolved.push(ResolvedTool {
            tool: selected,
            revision,
            executable,
        });
    }

    let bin_dir = invocation_bin_dir(&cache, &resolved)?;
    let selected_tool = resolved
        .iter()
        .find(|resolved_tool| resolved_tool.tool.name == selected.name)
        .context("selected tool was not resolved")?;
    let runner = existing_runner.or_else(|| {
        resolved
            .iter()
            .find(|item| item.tool.name == CARGO_RUNNER.name)
            .map(|item| item.executable.clone())
    });
    let mut command = if let Some(runner) = &runner
        && selected.name != "rs-infra-ci"
    {
        let mut wrapped = Command::new(runner);
        wrapped.args(["exec", "--"]).arg(&selected_tool.executable);
        wrapped
    } else {
        Command::new(&selected_tool.executable)
    };
    command.args(args).current_dir(project);
    command.env("RS_INFRA_PROJECT_ROOT", project);
    command.env("RS_INFRA_CACHE_DIR", cache.parent().unwrap_or(&cache));
    command.env("RS_INFRA_SHARED_ROOT", &manager_source);
    command.env("RS_INFRA_BIN_DIR", &bin_dir);
    command.env(
        "RS_INFRA_TOOLS_BIN",
        env::current_exe().context("failed to resolve current executable")?,
    );
    let compiler_cache =
        if selected.name == "rs-infra-ci" && args.iter().any(|arg| matches!(arg.as_str(), "check" | "run")) {
            sccache::prepare(&cache)
        } else {
            None
        };
    let paths = std::iter::once(bin_dir.as_path()).chain(compiler_cache.as_deref());
    command.env("PATH", prepend_paths(paths));
    for item in &resolved {
        eprintln!("rs-infra: {}@{} ({host})", item.tool.name, item.revision);
    }
    let status = command
        .status()
        .with_context(|| format!("failed to start {}", selected.name))?;
    Ok(status.code().unwrap_or(1))
}

/// Selects local project workloads that should acquire a Cargo slot.
///
/// # Parameters
///
/// - `tool`: Resolved infrastructure tool name.
/// - `args`: Arguments forwarded to the tool.
fn uses_cargo_runner(tool: &str, args: &[String]) -> bool {
    cfg!(target_os = "linux")
        && !env::var_os("GITHUB_ACTIONS").is_some_and(|value| value == "true")
        && !env::var_os("RS_INFRA_CARGO_RUN").is_some_and(|value| value == "0")
        && !env::var_os("RS_INFRA_REUSE_CARGO_TARGET_DIR").is_some_and(|value| value == "1")
        && env::var_os("CARGO_RUN_ACTIVE").is_none()
        && tool != CARGO_RUNNER.name
        && !args
            .iter()
            .any(|arg| matches!(arg.as_str(), "--help" | "-h" | "--version" | "-V"))
        && if tool == "rs-infra-ci" {
            args.iter().any(|arg| matches!(arg.as_str(), "check" | "run"))
        } else {
            !args.iter().any(|arg| arg == "plan")
        }
}

/// Locates a preinstalled runner before changing the command's directory.
fn cargo_runner_on_path() -> Result<Option<PathBuf>> {
    #[cfg(unix)]
    use std::os::unix::fs::PermissionsExt;

    let Some(path) = env::var_os("PATH") else {
        return Ok(None);
    };
    let cwd = env::current_dir()?;
    Ok(env::split_paths(&path)
        .map(|part| cwd.join(part).join(CARGO_RUNNER.name))
        .find(|candidate| {
            let executable = candidate.metadata().is_ok_and(|metadata| {
                #[cfg(unix)]
                let executable = metadata.permissions().mode() & 0o111 != 0;
                #[cfg(not(unix))]
                let executable = true;
                metadata.is_file() && executable
            });
            executable
                && Command::new(candidate).arg("--help").output().is_ok_and(|output| {
                    output.status.success()
                        && String::from_utf8_lossy(&output.stdout).contains("cargo-run exec -- COMMAND")
                })
        }))
}

/// Resolves and builds every supported tool without changing the project tree.
///
/// # Parameters
///
/// - `_project`: retained for compatibility; the cache operation does not use
///   the project path.
///
/// # Returns
///
/// `Ok(())` after all supported tools are available in the cache.
///
/// # Errors
///
/// Returns an error if revision lookup, cache preparation, or tool building
/// fails.
pub fn prewarm(_project: &Path) -> Result<()> {
    prepare_tools()?;
    Ok(())
}

/// Prepares the shared cache and installs its selected analyzer into a project.
///
/// # Parameters
///
/// * `project` - Existing project root receiving ignored analyzer artifacts.
///
/// # Returns
///
/// Returns `Ok(())` after the selected analyzer and matching identity metadata
/// are published; the prepared tool set remains reusable in the shared cache.
///
/// # Errors
///
/// Returns an error when tool preparation, analyzer capability validation or
/// safe project installation fails. Ordinary [`prewarm`] does not install
/// files.
pub fn prewarm_with_style_analyzer(project: &Path) -> Result<()> {
    let resolved = prepare_tools()?;
    let style = resolved
        .iter()
        .find(|item| item.tool.name == "rs-infra-style")
        .context("prewarm did not resolve rs-infra-style")?;
    style_install::install(project, &style.executable, &style.revision)
}

/// Resolves every supported tool and binds the complete invocation snapshot.
///
/// # Returns
///
/// Returns exact revisions and their shared-cache executables.
///
/// # Errors
///
/// Returns an error for lookup, cache, installation, or snapshot failures.
fn prepare_tools() -> Result<Vec<ResolvedTool>> {
    let cache = cache_root()?.join("rs-infra");
    let manager_source = manager_source(&cache)?;
    let toolchain = manager_toolchain(&manager_source)?;
    let host = host_target(toolchain.as_deref())?;
    let rustc_release = rustc_release(toolchain.as_deref())?;
    let mut resolved = Vec::with_capacity(TOOLS.len());
    for tool in TOOLS {
        let revision = resolve_main(*tool)?;
        let tool_cache = cache
            .join("tools")
            .join(tool.name)
            .join(&revision)
            .join(&host)
            .join(&rustc_release);
        let lock_path = cache
            .join("locks")
            .join(format!("{}-{revision}-{host}-{rustc_release}.lock", tool.name));
        let _lock = CacheLock::acquire(&lock_path)?;
        let source_dir = cache.join("sources").join(tool.name).join(&revision);
        let executable = ensure_built(*tool, &revision, &source_dir, &tool_cache, toolchain.as_deref())?;
        resolved.push(ResolvedTool {
            tool: *tool,
            revision,
            executable,
        });
    }
    let _ = invocation_bin_dir(&cache, &resolved)?;
    Ok(resolved)
}

/// Locates the shared checkout or fetches the manager source into the tool
/// cache.
///
/// # Parameters
///
/// - `cache`: root directory for the shared infrastructure cache.
fn manager_source(cache: &Path) -> Result<PathBuf> {
    if let Some(source) = env::var_os("RS_INFRA_SHARED_ROOT") {
        let source = PathBuf::from(source);
        if is_git_checkout(&source) && source.join(".infra/bin").is_dir() {
            return Ok(source);
        }
        bail!("RS_INFRA_SHARED_ROOT does not contain an rs-infra-tools checkout");
    }
    let revision = resolve_main(MANAGER)?;
    let source = cache.join("sources").join(MANAGER.name).join(&revision);
    let lock_path = cache.join("locks").join(format!("manager-source-{revision}.lock"));
    let _lock = CacheLock::acquire(&lock_path)?;
    checkout_source(MANAGER, &revision, &source)?;
    Ok(source)
}

/// Checks whether `source` is a Git working tree rooted at its directory.
///
/// The check accepts linked worktrees, whose `.git` entry is a pointer file.
///
/// # Parameters
///
/// - `source`: candidate repository root to validate.
fn is_git_checkout(source: &Path) -> bool {
    let git_metadata = source.join(".git");
    if !(git_metadata.is_dir() || git_metadata.is_file()) {
        return false;
    }
    let Ok(expected_root) = source.canonicalize() else {
        return false;
    };
    let Ok(output) = Command::new("git")
        .arg("-C")
        .arg(source)
        .args(["rev-parse", "--show-toplevel"])
        .output()
    else {
        return false;
    };
    output.status.success()
        && Path::new(String::from_utf8_lossy(&output.stdout).trim())
            .canonicalize()
            .is_ok_and(|actual_root| actual_root == expected_root)
}

/// Finds a supported tool by its executable name.
///
/// # Parameters
///
/// - `name`: executable name registered in the supported tool list.
fn find_tool(name: &str) -> Result<Tool> {
    if name == CARGO_RUNNER.name {
        return Ok(CARGO_RUNNER);
    }
    TOOLS
        .iter()
        .copied()
        .find(|tool| tool.name == name)
        .with_context(|| format!("unknown infrastructure tool '{name}'"))
}

/// Resolves and validates the current `main` commit for a tool repository.
///
/// # Parameters
///
/// - `tool`: tool descriptor whose repository main revision is resolved.
fn resolve_main(tool: Tool) -> Result<String> {
    let source = tool.source();
    let output = retry("resolve main revision", || {
        Command::new("git")
            .args(["ls-remote", &source, "refs/heads/main"])
            .output()
            .context("failed to start git ls-remote")
    })?;
    if !output.status.success() {
        bail!(
            "failed to resolve {} main: {}",
            tool.name,
            String::from_utf8_lossy(&output.stderr).trim()
        );
    }
    let text = String::from_utf8(output.stdout).context("git ls-remote returned non-UTF-8 output")?;
    let revision = text
        .split_whitespace()
        .next()
        .context("main branch returned no revision")?;
    if revision.len() != 40 || !revision.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        bail!("{} main returned an invalid Git SHA '{revision}'", tool.name);
    }
    Ok(revision.to_ascii_lowercase())
}

/// Builds the requested tool revision and publishes its executable in the
/// cache.
///
/// # Parameters
///
/// - `tool`: tool descriptor to build.
/// - `revision`: immutable Git revision to build.
/// - `source_dir`: cached source checkout for that revision.
/// - `tool_cache`: cache directory for the executable and build artifacts.
/// - `toolchain`: manager-selected compiler used for the cache key and build.
fn ensure_built(
    tool: Tool,
    revision: &str,
    source_dir: &Path,
    tool_cache: &Path,
    toolchain: Option<&str>,
) -> Result<PathBuf> {
    let executable = tool_cache.join("bin").join(executable_file_name(tool.name));
    if executable.is_file() {
        return Ok(executable);
    }
    fs::create_dir_all(source_dir.parent().context("source cache has no parent")?)?;
    fs::create_dir_all(tool_cache)?;
    checkout_source(tool, revision, source_dir)?;

    let manifest = source_dir.join("Cargo.toml");
    if !manifest.is_file() {
        bail!("{} at {revision} has no Cargo.toml", tool.name);
    }
    let runner_home = (tool.name == CARGO_RUNNER.name).then(|| tool_cache.join("cargo-home"));
    let target_dir = if runner_home.is_some() {
        tool_cache.join("target")
    } else {
        match env::var_os("CARGO_TARGET_DIR").map(PathBuf::from) {
            Some(path) if path.is_absolute() => path,
            Some(path) => env::current_dir()?.join(path),
            None => tool_cache.join("target"),
        }
    };
    let cargo = || {
        let mut command = toolchain_command("cargo", toolchain);
        command.current_dir(source_dir).env("CARGO_TARGET_DIR", &target_dir);
        if let Some(home) = &runner_home {
            command
                .env("CARGO_HOME", home)
                .env("CARGO_BUILD_BUILD_DIR", &target_dir);
        }
        command
    };
    retry("fetch Cargo dependencies", || {
        cargo()
            .args(["fetch", "--locked", "--manifest-path"])
            .arg(&manifest)
            .output()
            .context("failed to start cargo fetch")
    })?;
    let output = cargo()
        .args(["build", "--release", "--locked", "--offline", "--manifest-path"])
        .arg(&manifest)
        .args(["--package", tool.package, "--bin", tool.name])
        .output()
        .context("failed to start cargo build")?;
    if !output.status.success() {
        bail!(
            "failed to build {}@{revision}:\n{}{}",
            tool.name,
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
    }
    let built = target_dir.join("release").join(executable_file_name(tool.name));
    if !built.is_file() {
        bail!("cargo build succeeded but {} is missing", built.display());
    }
    let bin_dir = executable.parent().context("tool executable has no parent")?;
    fs::create_dir_all(bin_dir)?;
    let temporary = bin_dir.join(format!(".{}.tmp-{}", tool.name, std::process::id()));
    fs::copy(&built, &temporary).with_context(|| format!("failed to publish {}", tool.name))?;
    fs::rename(&temporary, &executable).with_context(|| format!("failed to install {}", tool.name))?;
    Ok(executable)
}

/// Checks out one immutable tool revision into its shared source-cache
/// directory.
///
/// # Parameters
///
/// - `tool`: tool descriptor to check out.
/// - `revision`: immutable Git revision to fetch and check out.
/// - `source_dir`: destination directory in the shared source cache.
fn checkout_source(tool: Tool, revision: &str, source_dir: &Path) -> Result<()> {
    let source = tool.source();
    if !source_dir.join(".git").exists() {
        fs::create_dir_all(source_dir)?;
        let init = Command::new("git").arg("init").arg(source_dir).output()?;
        if !init.status.success() {
            bail!("failed to initialize source cache for {}", tool.name);
        }
        let remote = Command::new("git")
            .args(["-C"])
            .arg(source_dir)
            .args(["remote", "add", "origin", &source])
            .output()?;
        if !remote.status.success() {
            bail!("failed to configure source cache for {}", tool.name);
        }
    }
    let fetch = retry("fetch tool source", || {
        Command::new("git")
            .args(["-C"])
            .arg(source_dir)
            .args(["fetch", "--force", "--depth", "1", "origin", revision])
            .output()
            .context("failed to start git fetch")
    })?;
    if !fetch.status.success() {
        bail!(
            "failed to fetch {}@{revision}: {}",
            tool.name,
            String::from_utf8_lossy(&fetch.stderr).trim()
        );
    }
    let checkout = Command::new("git")
        .args(["-C"])
        .arg(source_dir)
        .args(["checkout", "--detach", "--force", "FETCH_HEAD"])
        .output()?;
    if !checkout.status.success() {
        bail!(
            "failed to check out {}@{revision}: {}",
            tool.name,
            String::from_utf8_lossy(&checkout.stderr).trim()
        );
    }
    let head = Command::new("git")
        .args(["-C"])
        .arg(source_dir)
        .args(["rev-parse", "HEAD"])
        .output()?;
    let actual = String::from_utf8(head.stdout)?.trim().to_owned();
    if !head.status.success() || actual != revision {
        bail!(
            "source cache for {} resolved to {actual}, expected {revision}",
            tool.name
        );
    }
    Ok(())
}

/// Retries a process operation with bounded exponential delay until it
/// succeeds.
///
/// # Type Parameters
///
/// - `F`: closure type that starts one process operation.
///
/// # Parameters
///
/// - `description`: operation description included in retry diagnostics.
/// - `operation`: closure that runs the operation and returns its process
///   result.
fn retry<F>(description: &str, mut operation: F) -> Result<std::process::Output>
where
    F: FnMut() -> Result<std::process::Output>,
{
    let attempts = env::var("RS_INFRA_NETWORK_MAX_ATTEMPTS")
        .ok()
        .and_then(|value| value.parse::<u32>().ok())
        .filter(|value| *value > 0)
        .unwrap_or(4);
    let mut delay = env::var("RS_INFRA_NETWORK_RETRY_DELAY_SECONDS")
        .ok()
        .and_then(|value| value.parse::<u64>().ok())
        .unwrap_or(2);
    for attempt in 1..=attempts {
        let output = operation()?;
        if output.status.success() {
            return Ok(output);
        }
        if attempt == attempts {
            bail!(
                "{description} failed after {attempt}/{attempts} attempts: {}",
                String::from_utf8_lossy(&output.stderr).trim()
            );
        }
        eprintln!("warning: {description} failed (attempt {attempt}/{attempts}); retrying in {delay}s");
        thread::sleep(Duration::from_secs(delay));
        delay = delay.saturating_mul(2);
    }
    bail!("{description} failed without an attempt")
}

/// Creates or reuses a bin directory representing one resolved tool snapshot.
///
/// # Parameters
///
/// - `cache`: root directory for shared cache entries.
/// - `tools`: resolved tools whose revisions define the invocation snapshot.
fn invocation_bin_dir(cache: &Path, tools: &[ResolvedTool]) -> Result<PathBuf> {
    let mut manifest = String::new();
    for tool in tools {
        manifest.push_str(tool.tool.name);
        manifest.push('@');
        manifest.push_str(&tool.revision);
        manifest.push('\n');
    }
    let key: String = Sha256::digest(manifest.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    let invocation_dir = cache.join("invocations").join(&key);
    let bin_dir = invocation_dir.join("bin");
    let lock_path = cache.join("locks").join(format!("invocation-{key}.lock"));
    let _lock = CacheLock::acquire(&lock_path)?;
    let manifest_path = invocation_dir.join("manifest.txt");
    if bin_dir.is_dir()
        && fs::read_to_string(&manifest_path).is_ok_and(|cached| cached == manifest)
        && tools
            .iter()
            .all(|tool| bin_dir.join(executable_file_name(tool.tool.name)).is_file())
    {
        return Ok(bin_dir);
    }
    if invocation_dir.exists() {
        fs::remove_dir_all(&invocation_dir)?;
    }
    let parent = invocation_dir.parent().context("invocation path has no parent")?;
    fs::create_dir_all(parent)?;
    let temporary = parent.join(format!(".tmp-{key}-{}", std::process::id()));
    if temporary.exists() {
        fs::remove_dir_all(&temporary)?;
    }
    fs::create_dir_all(temporary.join("bin"))?;
    for tool in tools {
        let destination = temporary.join("bin").join(executable_file_name(tool.tool.name));
        if fs::hard_link(&tool.executable, &destination).is_err() {
            fs::copy(&tool.executable, &destination)?;
        }
    }
    fs::write(temporary.join("manifest.txt"), manifest.as_bytes())?;
    fs::rename(&temporary, &invocation_dir)?;
    Ok(bin_dir)
}

/// Adds the host executable suffix to a tool name.
///
/// # Parameters
///
/// - `name`: executable name without a platform-specific suffix.
fn executable_file_name(name: &str) -> String {
    format!("{name}{}", env::consts::EXE_SUFFIX)
}

/// Selects the cache root from the supported environment variables.
fn cache_root() -> Result<PathBuf> {
    env::var_os("RS_INFRA_CACHE_DIR")
        .map(PathBuf::from)
        .or_else(|| env::var_os("XDG_CACHE_HOME").map(|path| PathBuf::from(path).join("qubit")))
        .or_else(|| env::var_os("HOME").map(|path| PathBuf::from(path).join(".cache/qubit")))
        .context("RS_INFRA_CACHE_DIR, XDG_CACHE_HOME, or HOME must be set")
}

/// Resolves the manager checkout's pinned compiler without consulting the
/// project's toolchain override. Older manager revisions retain caller
/// defaults.
/// # Parameters
/// - `source`: manager checkout containing the toolchain pin.
fn manager_toolchain(source: &Path) -> Result<Option<String>> {
    if !source.join("rust-toolchain.toml").is_file() {
        return Ok(None);
    }
    let output = Command::new("rustup")
        .args(["show", "active-toolchain"])
        .env_remove("RUSTUP_TOOLCHAIN")
        .current_dir(source)
        .output()
        .context("failed to start rustup in the manager checkout")?;
    if !output.status.success() {
        bail!(
            "failed to resolve the manager toolchain: {}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
    let text = String::from_utf8(output.stdout)?;
    let toolchain = text
        .split_whitespace()
        .next()
        .context("rustup did not report the manager toolchain")?;
    Ok(Some(toolchain.to_owned()))
}

/// Applies the manager's compiler selection only to infrastructure build
/// commands.
/// # Parameters
/// - `program`: executable to invoke.
/// - `toolchain`: manager compiler selection, if the manager pins one.
fn toolchain_command(program: &str, toolchain: Option<&str>) -> Command {
    let mut command = Command::new(program);
    if let Some(toolchain) = toolchain {
        command
            .env_remove("RUSTC")
            .env_remove("CARGO_BUILD_RUSTC")
            .env("RUSTUP_TOOLCHAIN", toolchain);
    }
    command
}

/// Returns the host target reported by the selected Rust compiler.
/// # Parameters
/// - `toolchain`: manager compiler selection, if the manager pins one.
fn host_target(toolchain: Option<&str>) -> Result<String> {
    let output = toolchain_command("rustc", toolchain)
        .arg("-vV")
        .output()
        .context("failed to start rustc")?;
    if !output.status.success() {
        bail!("rustc -vV failed");
    }
    let text = String::from_utf8(output.stdout)?;
    text.lines()
        .find_map(|line| line.strip_prefix("host: "))
        .map(str::to_owned)
        .context("rustc -vV did not report the host target")
}

/// Returns a filesystem-safe representation of the selected Rust compiler
/// version.
/// # Parameters
/// - `toolchain`: manager compiler selection, if the manager pins one.
fn rustc_release(toolchain: Option<&str>) -> Result<String> {
    let output = toolchain_command("rustc", toolchain)
        .arg("--version")
        .output()
        .context("failed to start rustc")?;
    if !output.status.success() {
        bail!("rustc --version failed");
    }
    let version = String::from_utf8(output.stdout)?;
    let version = version.trim().replace(' ', "-");
    Ok(version.replace('/', "-"))
}

/// Prepends the invocation bin directory to the current process search path.
///
/// # Parameters
///
/// - `directories`: managed bin directories to prepend in priority order.
fn prepend_paths<'a>(directories: impl IntoIterator<Item = &'a Path>) -> std::ffi::OsString {
    let mut paths: Vec<_> = directories.into_iter().map(Path::to_path_buf).collect();
    if let Some(existing) = env::var_os("PATH") {
        paths.extend(env::split_paths(&existing));
    }
    env::join_paths(paths).unwrap_or_else(|_| env::var_os("PATH").unwrap_or_default())
}

#[cfg(test)]
mod tests {
    use super::ResolvedTool;
    use super::Tool;
    use super::executable_file_name;
    use super::find_tool;
    use super::invocation_bin_dir;
    use super::is_git_checkout;

    #[cfg(target_os = "linux")]
    #[test]
    fn test_cargo_slot_policy_disables_installation_under_github_actions() {
        const CHILD: &str = "RS_INFRA_TEST_CARGO_RUNNER_POLICY";
        if let Some(mode) = std::env::var_os(CHILD) {
            let tool = super::find_tool("cargo-run").expect("runner descriptor");
            assert_eq!(tool.package, "qubit-infra-cargo");
            assert_eq!(tool.repository, "rs-infra-cargo");
            let command = ["collect".to_owned()];
            assert_eq!(super::uses_cargo_runner("rs-infra-coverage", &command), mode == "local");
            if mode == "local" {
                assert!(super::uses_cargo_runner("rs-infra-ci", &["check".to_owned()]));
                assert!(!super::uses_cargo_runner("rs-infra-ci", &["plan".to_owned()]));
                assert!(!super::uses_cargo_runner("cargo-run", &command));
                assert!(!super::uses_cargo_runner("rs-infra-coverage", &["--help".to_owned()]));
                assert!(super::cargo_runner_on_path().expect("find runner").is_none());
            }
            return;
        }
        for (mode, github) in [("local", "false"), ("github", "true")] {
            let output = std::process::Command::new(std::env::current_exe().expect("test executable"))
                .args([
                    "--exact",
                    "runtime::tests::test_cargo_slot_policy_disables_installation_under_github_actions",
                ])
                .env(CHILD, mode)
                .env("GITHUB_ACTIONS", github)
                .env_remove("PATH")
                .env_remove("RS_INFRA_CARGO_RUN")
                .env_remove("RS_INFRA_REUSE_CARGO_TARGET_DIR")
                .env_remove("CARGO_RUN_ACTIVE")
                .output()
                .expect("run policy test");
            assert!(output.status.success(), "{}", String::from_utf8_lossy(&output.stdout));
        }
    }

    #[test]
    fn test_find_tool_identifies_platform_source_package_and_binary() {
        let tool = find_tool("rs-infra-platform").expect("platform tool must be registered");
        assert_eq!(tool.name, "rs-infra-platform");
        assert_eq!(tool.repository, "rs-infra-platform");
        assert_eq!(tool.package, "qubit-infra-platform");
        assert_eq!(tool.source(), "https://github.com/qubit-ltd/rs-infra-platform.git");
        assert_eq!(
            executable_file_name(tool.name),
            if cfg!(windows) {
                "rs-infra-platform.exe"
            } else {
                "rs-infra-platform"
            }
        );
    }

    #[test]
    fn test_find_tool_rejects_unknown_name() {
        let error = find_tool("rs-infra-unknown")
            .err()
            .expect("unknown tool must be rejected");
        assert_eq!(error.to_string(), "unknown infrastructure tool 'rs-infra-unknown'");
    }

    #[test]
    fn test_invocation_bin_dir_adds_platform_without_changing_existing_snapshot() {
        let directory = tempfile::tempdir().expect("temporary cache must be available");
        let mut tools = Vec::new();
        for name in ["rs-infra-ci", "rs-infra-platform"] {
            let tool = find_tool(name).expect("tool must be registered");
            let executable = directory.path().join(executable_file_name(name));
            std::fs::write(&executable, name).expect("fixture executable must be written");
            tools.push(ResolvedTool {
                tool,
                revision: "0123456789abcdef0123456789abcdef01234567".to_owned(),
                executable,
            });
        }
        let previous = invocation_bin_dir(directory.path(), &tools[..1]).expect("existing snapshot must be created");
        let combined = invocation_bin_dir(directory.path(), &tools).expect("platform snapshot must be created");
        assert_ne!(previous, combined);
        for name in ["rs-infra-ci", "rs-infra-platform"] {
            assert_eq!(
                std::fs::read(combined.join(executable_file_name(name)))
                    .expect("snapshot must contain each executable"),
                name.as_bytes()
            );
        }
        assert_eq!(
            std::fs::read(previous.join(executable_file_name("rs-infra-ci")))
                .expect("existing snapshot must remain available"),
            b"rs-infra-ci"
        );
        assert_eq!(
            invocation_bin_dir(directory.path(), &tools[..1]).expect("existing snapshot must remain reusable"),
            previous
        );
    }

    #[test]
    fn test_invocation_bin_dir_contains_tools_and_repairs_incomplete_cache() {
        let directory = tempfile::tempdir().unwrap();
        let executable = directory
            .path()
            .join("source")
            .join(executable_file_name("rs-infra-verify"));
        std::fs::create_dir_all(executable.parent().unwrap()).unwrap();
        std::fs::write(&executable, b"tool binary").unwrap();
        let tools = [ResolvedTool {
            tool: Tool::new("rs-infra-verify", "rs-infra-verify", "qubit-infra-verify"),
            revision: "0123456789abcdef0123456789abcdef01234567".to_owned(),
            executable,
        }];

        let bin_dir = invocation_bin_dir(directory.path(), &tools).unwrap();
        let installed = bin_dir.join(executable_file_name("rs-infra-verify"));
        assert_eq!(std::fs::read(&installed).unwrap(), b"tool binary");

        std::fs::remove_file(&installed).unwrap();
        let repaired = invocation_bin_dir(directory.path(), &tools).unwrap();
        assert_eq!(
            std::fs::read(repaired.join(executable_file_name("rs-infra-verify"))).unwrap(),
            b"tool binary"
        );
    }

    #[test]
    fn test_manager_source_validation_accepts_a_registered_linked_worktree() {
        let source = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
        assert!(source.join(".git").exists(), "worktree metadata is present");
        assert!(source.join(".infra/bin").is_dir(), "bootstrap entrypoints are present");
        assert!(is_git_checkout(source));
    }
}
