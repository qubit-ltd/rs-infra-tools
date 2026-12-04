# Rust 基础设施接入指南

## 1. 接入和日常使用

在 Rust 项目根目录执行。首次接入需要 Bash、Git、Python 3.10+、Rust/Cargo，以及访问基础设施 GitHub 仓库的网络。工具会按需拉取、构建和缓存，首次运行通常比后续运行慢。

```bash
cp ~/working/qubit/rust-infra/rs-infra-tools/update-infra.sh .
chmod +x update-infra.sh
./update-infra.sh
```

这会创建 `.infra/`，同步脚本和共享配置，并准备工具。已有基础设施的项目也运行同一个命令更新。更新前可用 `./update-infra.sh --dry-run` 查看将变动的路径。更新后用 `./update-infra.sh --check` 校验已安装的受管文件与本地快照是否一致。若同步已成功但预热失败，快照仍已安装，命令会保留预热失败的非零退出码；根据运行输出补跑预热，或重新执行 `./update-infra.sh`。

新项目需要默认 CI 配置时，先完成上面的初始化，再在 `.infra/bootstrap-update.toml` 中加入下面一行，然后再运行一次 `./update-infra.sh`。已有该文件的项目按需调整现有的 `profiles` 数组。

```toml
profiles = ["ci-default", "cargo-matrix-default", "pages-default"]
```

这三项分别生成 `.infra/ci/ci.toml`、`.infra/ci/cargo-matrix.json` 和 `.infra/pages/pages.json`。启用的模板由上游管理。要定制某个文件，先移除对应 profile，再编辑文件并运行更新，刷新快照。例如 `rs-atomic` 自行维护 `ci.toml`，其余两份沿用模板。将 `update-infra.sh`、受管快照和项目所需的 `.infra/` 文件提交到 Git，保留脚本的可执行权限。

平时改完代码，先执行对齐，再跑检查。

```bash
./.infra/bin/align-ci.sh
./.infra/bin/ci-check.sh
```

- **`align-ci.sh`** 会运行 rustfmt 和可自动修复的风格规则，随后跑常规 Clippy。它会修改源码，运行后用 `git diff` 看改动。可用 `--dry-run` 预览风格修复。
- **`ci-check.sh`** 按 `.infra/ci/ci.toml` 的 `tasks` 跑项目的本地 CI 检查。调试单项时可以用 `./.infra/bin/ci-check.sh --only=style,clippy`，或用 `--only=feature-matrix` 只检查 feature 矩阵。覆盖率任务需要 `cargo-llvm-cov`、`llvm-tools-preview` 和 `jq`，其他任务按需准备对应工具链或外部工具。

## 2. 配置 GitHub Actions

在项目中创建 `.github/workflows/ci.yml`。下面沿用 `rs-atomic` 的共享工作流入口。其他默认分支需相应调整触发分支。

```yaml
name: Rust CI

on:
  push:
    branches: [main]
  pull_request:
  workflow_dispatch:

permissions:
  contents: read
  pull-requests: write
  pages: write
  id-token: write

jobs:
  rust-ci:
    uses: qubit-ltd/rs-infra-ci/.github/workflows/github-ci.yml@main
```

共享工作流会先检查提交的基础设施快照，然后按 job 运行依赖基线、构建与验证、feature 矩阵、覆盖率及 Pages 等步骤。GitHub 上的 job 和平台由共享工作流及其 `with:` 输入控制。本地 `ci.toml` 用于编排器的本地检查，不能用它关闭共享工作流的独立 job。

- **项目差异**可以通过 `jobs.rust-ci.with` 配置。例如 `rs-datatype` 设置 `fuzz-max-len: "16384"`。平台矩阵可以用 `verify-os: '["ubuntu-latest", "windows-latest", "macos-latest"]'`。已有项目专用 job 可以和 `rust-ci` 一起保留。
- **本地路径依赖**由 `Cargo.toml` 的 `path` 指定。依赖准备需要 Python 3.11+。已有目录直接使用。缺少目录时，`../rs-operation` 这样的仓库根路径默认从 `https://github.com/qubit-ltd/rs-operation.git` 的远端默认分支检出。仓库位于其他位置时，在工作区清单中声明实际地址。

  ```toml
  [workspace.metadata.rs-infra.path-dependencies]
  "../rs-operation" = { git = "https://github.com/example/rs-operation.git" }
  ```

  运行 `./update-infra.sh` 会清理旧的本地路径依赖表和对应 profile。
- **GitHub Pages** 的模板默认 `deploy: true`。需要发布时，在仓库 **Settings → Pages → Build and deployment** 将 **Source** 设为 **GitHub Actions**。只需要 CI 检查时，移除 `pages-default` profile 并将 `.infra/pages/pages.json` 中的 `deploy` 改为 `false`，保留该文件供工作流读取。[GitHub Pages 发布源设置](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site)

## 3. 其他脚本

以下路径均相对于项目根目录。

| 脚本 | 何时用 |
| --- | --- |
| `.infra/bin/style-check.sh` | 只检查 rustfmt 和机械风格规则。 |
| `.infra/bin/style-analyze.sh` | 只读分析源码风格，可用 `--format json` 输出诊断。 |
| `.infra/bin/coverage.sh` | 收集测试覆盖率，按项目设置检查阈值，生成 HTML、LCOV 和 CI 摘要等报告。 |
| `.infra/bin/dependency-update.sh --check` | 检查直接依赖声明和解析版本是否符合组织基线。去掉 `--check` 会先同步直接依赖声明，再检查。 |
| `.infra/bin/cargo-update.sh` | 对项目及适用的嵌套 Cargo 项目运行 `cargo update`，更新 Cargo 解析出来的锁定版本。 |
| `.infra/bin/prepare-local-path-dependencies.sh` | 从 Cargo 清单准备缺少的源码路径依赖。日常运行对齐、CI 检查或覆盖率时会先调用准备逻辑。 |
| `.infra/bin/project-ci-check.sh` | 转调项目可执行的 `.infra/project-ci-check.local.sh`，适合放项目专用检查。 |
| `.infra/bin/infra-tool.sh` | 直接调用某个基础设施工具，例如 `./.infra/bin/infra-tool.sh rs-infra-platform --project . check`。 |
| `.infra/bin/bootstrap-update.sh` | 已初始化项目的底层更新入口。日常用根目录的 `./update-infra.sh`。 |

当前引导清单还会安装 `.infra/bin/update-dependencies-by-prefix.sh`，但当前 `bootstrap.sh` 没有对应的分发分支，执行会报 `unsupported infrastructure entrypoint`。

## 4. 各项目解决什么问题

| 项目 | 解决的问题与接入位置 |
| --- | --- |
| `rs-infra-tools` | 统一分发和更新脚本、共享配置与工具，避免各仓库维护自己的安装流程。项目用 `update-infra.sh` 接入。 |
| `rs-infra-ci` | 将风格、Clippy、测试、文档、打包、feature 矩阵等检查编排起来，本地与 GitHub Actions 可复用同一套检查入口。本地看 `.infra/ci/ci.toml`，线上调用共享工作流。 |
| `rs-infra-style` | 统一 Rust 格式和可机械检查的规范，例如显式 import 与模块组织。日常用 `align-ci.sh` 修复，用 `style-check.sh` 检查。 |
| `rs-infra-verify` | 提供具体校验套件，例如检查发布包能否构建、README 的依赖版本是否和 Cargo 一致，以及按项目配置运行 Miri、AddressSanitizer、Loom 和 fuzz。由 CI 编排，项目按需声明高级检查。 |
| `rs-infra-coverage` | 统一如何收集和验收覆盖率。需要自定义统计范围、排除项或最低阈值时，编辑 `.infra/coverage/coverage.json`，例如 `rs-local-files`。 |
| `rs-infra-dependency` | 让不同仓库使用一致的第三方依赖声明，并能对特定已解析依赖设最低版本。规则在 `.infra/dependency/`，通过 `dependency-update.sh` 检查或同步。 |
| `rs-infra-pages` | 把 README、覆盖率报告和徽章组装成可发布的项目站点。项目用 `.infra/pages/pages.json` 配置，GitHub Actions 上传和部署。 |
| `rs-infra-platform` | 把当前工作区（含未提交修改和相对路径依赖）做成快照，在本机或已配置的环境中测试平台行为。项目的测试套件放在 `.infra/platform/platform.toml`，VM、SDK 等机器配置放在 `~/.config/rs-infra/platform.toml`。例如 `rs-local-files` 配置了原生平台测试，也可在本地 CI 的 `tasks` 中加入 `"platform"`。 |
