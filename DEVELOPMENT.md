# 开发与验证

## 构建

安装稳定版 Rust、Node.js 24 或以上和 npm。Windows 使用 MSVC C++ 构建工具和 WebView2。Linux 需要 WebKitGTK 4.1、GTK 3、图标和系统托盘开发包，Ubuntu 依赖安装命令见 [CI](.github/workflows/check.yml)。构建旧 MCP 面板时才需要在 `runtime/ui` 另行安装依赖。

```sh
npm ci
cargo build --locked -p qemu-profile
npm run desktop
```

开发时 Vite 只监听回环地址，需从 Tauri 使用应用。CLI 的默认 Cargo 工作区不依赖前端。生产构建从仓库根目录执行以下命令，打包脚本需要 Python 3.10+ 和 Git。

```sh
cargo build --release --locked -p qemu-profile
npm run bundle
python scripts/package.py
```

`artifacts/` 下生成便携 ZIP 和摘要。脚本只收录两个 release 程序和限定目录中受 Git 跟踪的运行时文件。它会替换同版本同平台的本地生成包，不发布到网络。新增运行时输入需纳入 Git。Linux 解压时请保留执行权限。

## 持续集成与发布

[构建工作流](.github/workflows/build.yml) 仅在推送或合并到 `main`、向 `main` 提交或更新 PR、发布 GitHub Release 时运行。三种事件共用 [Check](.github/workflows/check.yml)。Windows 和 Linux 各生成一个 Actions 产物，包含便携 ZIP 和对应的 `.sha256` 文件。Go 代理在 Linux 上运行 `go test -race ./...`。

主分支构建填充 Cargo 依赖和编译缓存。PR 可恢复同平台、同工具链的主分支缓存。桌面和运行时前端按各自的 npm 锁文件缓存，pip、uv、Go 和 Playwright 也分别使用对应的依赖文件或测试脚本生成缓存键。

发布前更新项目版本并在目标提交上创建标签。正式版或预发布版发布后，工作流构建该标签。全部检查成功后，上传任务下载本次运行的产物，核对两个 ZIP 的校验值，再把这四个文件附到触发构建的 Release。重跑时跳过内容相同的附件，保留已有的同名文件。仅推送标签或保存草稿不会上传附件。

[Dependabot](.github/dependabot.yml) 每周按 GitHub Actions、Cargo、npm、pip、Go 模块和 Docker 分组检查版本更新。两个 npm 目录共用一组。启用安全更新后，各生态的安全修复单独成组。若更新 `runtime/ui` 后生成的面板有变化，运行 `npm ci --prefix runtime/ui` 和 `npm run build --prefix runtime/ui`，将更新的 `runtime/templates/status-panel.html` 一并提交。

## 结构与兼容性

- `crates/core` 负责配置读写、目录合并、状态与生命周期。以状态目录的规范路径计算兼容 ID，保存时使用目录锁、实例锁和同目录原子替换。编辑要求修订值一致且实例已停止。仅目录发现不产生控制权限。
- `native.rs` 和 `qmp.rs` 负责原生磁盘模式。私有 AF_UNIX 通道按启动 UUID 分配，连接上核验对端 PID、创建时间和 QEMU UUID。首次使用底盘会创建独立 qcow2 增量盘。启动记录发布后才恢复 CPU。遗留 starting 标志表示交接可能中断，需核实该次进程和磁盘归属后再恢复。长路径请缩短 QEMU_PROFILE_HOME。
- `crates/cli` 和 `apps/desktop` 共用核心。桌面命令把文件与进程工作交给阻塞线程池。`apps/web/src/host.ts` 管理生命周期、命令和画面状态。配置保存在用户私有目录，前端不直接执行命令。
- `runtime` 保留工作客户机和 Alpine 控制器的所有权校验、自动安装、加速运行时、Appium、Testcontainers、Docker 代理及 MCP Apps。兼容目录默认与可执行文件同级，开发构建也可从 target 目录定位。使用 `QEMU_PROFILE_RUNTIME` 覆盖。旧接口细节见[运行时开发说明](runtime/DEVELOPMENT.md)。

## 验证

```sh
npm test
npm run build
cargo fmt --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
npm ci --prefix runtime/ui
npm run build --prefix runtime/ui
npm test --prefix runtime/ui
```

Linux 和 Windows 上使用 QEMU、qemu-img、Python 及 uv 执行隔离验收。测试创建临时状态目录与小型测试盘，原生用例显式选择 TCG。无人值守安装没有包含在这些冒烟测试中。Windows 桌面测试还需要可交互会话和 WebView2。测试的本地调试端口仅用于本轮 WebView，使用独立用户数据目录。

```sh
cargo test --locked --test catalog -- --ignored
uv run --script tests/compatibility.py --bin target/release
uv run --script tests/desktop.py --bin target/release --output artifacts/screens
```

兼容层测试从 `runtime` 目录运行。依赖、离线和实际进程检查见 [CI](.github/workflows/check.yml)。Windows 中把 `BASH_TEST_BINARY` 和 `QEMU_BASH_BINARY` 指向 Git Bash，将其 `usr/bin` 追加到本次测试的 PATH。工作机镜像、安装、热重启、GPU 和 Docker 端到端验收需要另外准备隔离资源，参阅[平台验证记录](runtime/DEVELOPMENT.md)。
