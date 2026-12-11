# Infrastructure Bootstrap and Update Design

本文记录 `update-infra.sh` 的首次安装与后续更新架构，作为实现和维护约定。

## 入口与流程

项目根目录的 `update-infra.sh` 是稳定入口，按 `.infra` 是否存在分流：

- 首次安装时，入口从 `rs-infra-tools/main` 获取项目模板，使用 Python 同步受管理文件并创建 `.infra`。同步成功后，通过 `cargo run --locked` 从刚获取的 manager 源码构建并运行 `prewarm`。
- 后续更新时，入口调用 `.infra/bootstrap.sh` 的 `bootstrap-update` 路由。该路由从官方 `rs-infra-tools/main` 解析当次提交，再用该提交的 `sync.py` 同步托管文件。本地候选 checkout 和继承的 manager 环境变量不参与更新源选择。
- 同步成功后，更新入口用同一次获取的 manager 尝试预热工具。同步和本地快照已经安装完成；预热失败会保留原非零退出码，并提示工具可能仍需准备。可运行 `./update-infra.sh --check` 检查已安装快照，再按输出补跑预热或重新执行更新。工具二进制按源码提交、主机目标和 Rust 版本缓存。

首次运行环境需要 Git、Python 3.10 或更高版本、Rust 1.94 或更高版本以及 Cargo。Git/Python 用于首次安装；Cargo 从源码构建 manager 并准备工具。

如果旧 bootstrap 因本地 manager pin 无法进入更新路由，可以从已修复的上游提交直接运行 `assets/project-bootstrap/sync.py`，传入目标仓库的 `--project-root`、该提交的 `--package-root` 和 `--defer-style-analyzer-install`。批量迁移时可复用同一份上游 checkout。

## 更新模式

| 命令 | 行为 |
| --- | --- |
| `./update-infra.sh` | 无提示同步，随后尝试预热已登记工具 |
| `./update-infra.sh --dry-run` | 获取上游并列出计划，不修改项目文件、不预热登记工具 |
| `./update-infra.sh --status` | 获取上游并比较快照，不写项目文件、不预热登记工具 |
| `./update-infra.sh --check` | 只检查本地快照，不访问网络 |

`--yes` 为兼容旧调用保留，不改变冲突处理策略。

## 文件所有权与冲突

`assets/project-bootstrap/manifest.json` 声明的目标由上游管理；项目自有文件应放在 manifest 之外。同步器使用 `.infra/bootstrap-source.json` 记录文件 SHA-256 与可执行位。写入前会验证快照、目标路径和本次计划覆盖的文件：

- 更新会补齐缺失的受管理文件，并在覆盖内容或可执行位不同的受管理目标之前列出这些文件。
- 对已退役目标，只有内容与可执行位都符合旧快照时才会删除；已修改或未登记的文件会保留，已删除的文件会被忽略。退役目标都会从新快照中解除托管。
- `.infra/style/exceptions.toml` 是可选的项目自有配置，不由上游安装或更新。升级时，仍与旧快照一致的旧默认文件会被移除；项目自定义内容会被保留。
- CI 默认配置只运行上游登记的固定任务，不再安装或调用项目提供的 `project-hook` 脚本，也不会根据项目 `worker/package.json` 自动运行 `build:test-worker`。项目专用检查和构建应由项目自己的 CI 工作流显式调用。
- `--yes` 沿用默认更新行为。同步器保留临时文件原子替换和过期文件保护。
- `--configs-only` 只更新共享配置，不替换未触及的项目脚本。manager 仓库的稳定入口会自动使用此模式，以保留仓库专用的 bootstrap 行为。

## 扩展工具

新增基础设施工具时，应更新 manager 工具注册表与其调用包装入口。正常调用从官方仓库的 `main` 解析 manager 和所需工具。CI 启动时准备所需工具的提交和二进制，并将这些二进制提供给同一次运行中的检查。

`Cargo.toml` 中的 `path` 是项目源码依赖的路径来源。准备脚本复用已有源码目录，在缺少目录时按仓库命名约定或工作区清单中的显式 Git URL 检出远端默认分支。bootstrap 更新会删除旧的 `.infra/ci/local-path-dependencies.tsv` 和对应 profile。
