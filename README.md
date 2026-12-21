# QEMU Profile

在本机用桌面应用或命令行管理 QEMU 虚拟机。0.1 提供 Windows 和 Linux x86_64 构建入口，桌面使用 Tauri 2 和 React，配置、实例发现、磁盘模式和生命周期入口由 Rust 实现。

## 开始使用

解压完整的便携包，保留两个可执行文件和同级的 `runtime/`。在 Windows 上打开 `qemu-profile-gui.exe`，或在终端运行 `qemu-profile ui`。命令示例假设已将解压目录加入 PATH。使用当前目录时，PowerShell 加 `.\` 前缀，Linux 加 `./` 前缀。源码构建见[开发指南](DEVELOPMENT.md)。

- Windows 桌面需要 WebView2，Linux 桌面需要 WebKitGTK 4.1。使用命令行时无需图形依赖。
- 启动虚拟机需要可执行的 `qemu-system-x86_64` 与 `qemu-img`。原生磁盘模式要求 QEMU 支持本地 Unix 套接字和 PNG 截图。先运行 `qemu-profile doctor` 查看本机环境。后端列表代表编译选项，实际可用性还取决于宿主虚拟化设置。
- 管理已有工作客户机或 Alpine 后端需要 Python 3.10+。建议用 Python 3.12 在独立环境执行 `python -m pip install -r runtime/scripts/requirements-guests.txt`，将 `QEMU_PROFILE_PYTHON` 设为该解释器的绝对路径。Alpine 还需要 Bash、gvproxy 和其他[后端依赖](runtime/README.md#前提条件)。Windows 可设置 `QEMU_BASH_BINARY` 指向 Git Bash。
- 镜像、固件、密钥、QEMU 及平台运行库由使用者准备。安装时可能需要下载或构建配套运行时。开发指南列出验证方式和平台限制。

## 创建或接入虚拟机

**导入配置** 可选择工作机 JSON 或 Alpine 的 `.profile`。导入会解析相对于源文件的路径，保存独立配置副本，保留原文件和磁盘。导入不会执行脚本。工作机的自定义参数、验收程序和镜像在启动时可访问宿主资源，请先审查完整配置。JSON 扩展字段会保留，兼容启动器会拒绝不支持的字段。

**新建虚拟机** 按工作虚拟机和容器后端展示预设。先填写配置，再检查、保存，安装和启动需要单独确认。高级选项可以切换到 JSON 模式编辑。Alpine 使用键值表，编辑器内所有值均为字符串。

| 预设 | 输入与限制 |
| --- | --- |
| Ubuntu Server | 支持 cloud-init 的 amd64 云镜像、校验值和 SSH 密钥对 |
| Windows | 兼容 BIOS 的英文 x64 ISO、映像版本、校验值和 SSH 密钥对 |
| Ubuntu Desktop · VirGL | Windows WHPX 和配套桌面运行要求文件 |
| macOS · KVM / Reims | 分别面向 Linux 或 Windows，需自行配置固件、引导和 bootstrap |
| Alpine Docker | 独立的 Docker 与 Testcontainers 后端，沿用旧版全局运行锁 |
| QEMU · QCOW2 / RAW | 只读引用已有底盘，在独立 qcow2 增量盘记录修改。可挂载 ISO，也可以创建空白磁盘 |

原生磁盘模式显式默认为 TCG。使用已有底盘时，容量继承自原盘，需保持原盘路径与内容稳定。选择空白盘时，固件启动后可能显示无可启动设备。只读预览不能代替系统安装需要的键鼠。工作机预设默认不带 Appium，可在 JSON 中按[兼容运行时说明](runtime/README.md)添加。仅使用可信来源给出的校验值验证介质，计算本地文件摘要本身不能验证来源。

## 查看与操作

首页支持卡片、列表、搜索和状态筛选。图形客户机卡片可见时约每 8 秒刷新，详情页约每 1.6 秒刷新，可全屏、手动刷新或另存为新 PNG。抓图失败保留最近一帧并显示时间及错误。无图形设备的实例显示状态和服务。SSH 探测仅检查协议横幅，其他服务指示仅表示 TCP 可连接。

**容器后端** 在首页单独列出所有 Alpine Docker 配置。它们与工作虚拟机共用搜索和状态筛选，同时只能运行一个后端。选择后端可查看和复制本机 Docker API、SSH 地址，查看已关联配置的 Testcontainers 端口池与转发规则。自动发现的后端按默认端口探测，需导入原始 `.profile` 才能确认实际设置。关机或重启后端会中断依赖它的容器和测试。

```sh
qemu-profile preset list
qemu-profile create --preset disk --name demo --image /path/to/base.qcow2 --format qcow2
qemu-profile list --json
qemu-profile start demo
qemu-profile status demo
qemu-profile screenshot demo -o boot.png
qemu-profile stop demo --wait
```

```sh
qemu-profile validate /path/to/guest.json
qemu-profile import /path/to/guest.json
qemu-profile preset show ubuntu --name test-vm
qemu-profile install test-vm --requirements /path/to/requirements.json
```

`preset show` 只打印草稿。将输出保存并填写必需字段、导入后再安装。运行 `qemu-profile --help` 查看所有入口。命令支持名称和稳定 ID，重名时用 ID。`show` 包含原始配置，仅在私有终端查看。正常关机会请求客户机退出；重启等待关机成功，不会自动强制退出。只有原生磁盘模式允许 `stop --force`，这可能丢失未保存的数据。旧工作机克隆、恢复和安装计划使用 `qemu-profile guest clone|recover|plan` 对应的子命令或[兼容脚本](runtime/README.md)。执行时请指定其中一个子命令。

## 迁移与数据位置

| 位置 | 用途 |
| --- | --- |
| `~/.qemu-profile/profiles` | 已保存的私有配置，按状态目录生成稳定 ID |
| `~/.qemu-profile/machines` | 新工作机的默认状态目录 |
| `~/.qemu-profile/disks` | 原生增量盘、日志和启动记录 |
| `~/.qemu-guests/registry` | 既有工作机及兼容启动器的注册表 |
| `~/.qemu-alpine-docker` | Alpine 存储、服务和锁 |

`QEMU_PROFILE_HOME`、`QEMU_GUESTS_REGISTRY_DIR`、`QEMU_ALPINE_BASE_DIR` 分别覆盖上述目录。切换测试库时需同时设置三者。不要将私有目录放进源码树。

旧工作机及默认 Alpine 后端会自动发现。注册表不含完整安装配置，因此首次显示为只读。导入原配置后关联同一个状态目录，原有租约、专用范围、安装回执及启动代次继续生效。自定义 Alpine 后端需导入对应的 `.profile`。避免移动、复用其他实例的状态目录或直接删除锁。出现待恢复时先查阅[恢复指南](runtime/docs/work-guests.md#持锁进程退出后)。早期使用前台监督进程的工作机须用原监督进程完成停机。

已启动的虚拟机可以独立于窗口运行。安装、启动验收和重启尚未结束时请保持调用程序运行。第一版使用本地 IPC，不开放 Web 管理端口，不提供远程输入或常驻管理服务。

## 只读 MCP

在支持 MCP Apps 的宿主中，将 stdio 命令设为 `qemu-profile`，参数为 `["mcp"]`。需要安装 uv，首次运行会解析固定的 Python 依赖。面板读取本地目录和容器状态，画面工具只对应用开放。自定义 Docker 探测使用 `QEMU_STATUS_PROFILE` 指定 Alpine 配置。MCP 不提供安装、启停或修改配置的工具。

## 来源

兼容层迁自 [storytellerF/me 的 QEMU 实现](https://github.com/storytellerF/me/tree/1be5f131e3df68499f4207e1b51689f10b7278e6/plugins/qemu-guests)。保留运行时脚本、模板、预设、测试、平台补丁及驱动附带的许可证。新项目可以独立构建运行。
