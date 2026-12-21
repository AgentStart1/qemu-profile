# 工作客户机准备

命令以兼容运行时目录为基准。将配置文件、SSH 密钥和安装介质存放在本机私有目录。

## 优先复用

1. 从私有配置解析实际 `state_dir`，与注册信息核对。用 `scripts/guest-vm.py status <profile>` 查看实时状态、专用标记和测试租约，再核对磁盘、`installation.json`、`installed.json`、运行需求和实际进程。状态目录相同的改名配置仍指向同一台客户机。缺少验收回执时先调查未完成安装，不能当作空闲成品。
2. 检查 `dedicated.json`、`running.json`、`session.lock`、`test-environment.lock`、待处理停止请求以及磁盘和端口占用。专用标记由操作者放在私有状态目录，格式为 `{"scope":"example"}`，仅允许已有匹配的 `QEMU_GUEST_SCOPE` 使用。不要从标记推导授权、自行设置作用域或删除标记。没有专用标记的匹配环境默认共享。
3. 已停机、兼容且无占用时用 `run` 启动。`session.lock` 保护安装与启动。通过验收后命令自动返回，QEMU 独立运行。即使没有启动锁，也要核验 `running.json` 和实际进程。借用已就绪的共享客户机时先排除其他任务及人工占用。测试入口取得独占的 `test-environment.lock` 后再核实本轮 QEMU 身份、私有控制通道及 SSH 监听器。测试结束后保留原有虚拟机。
4. 区分磁盘兼容性和本次测试需求。核对 OS、x86_64 架构、介质摘要、图形后端及既有初始化。Appium 桌面尺寸、随包运行时、依赖清单或客户机初始化脚本不兼容时说明差异，另选环境。测试参数、宿主准备、单次命令的环境变量、独立 Xvfb 尺寸和可补齐的运行包无需重装。按[测试执行](test-execution.md)复验实际能力，不改旧回执。

5. 磁盘相容后还要检查运行实例。借用时核实本次启动的运行时和显式加速器，运行中的 vCPU 与内存应满足配置的最低要求。更大的实例可复用。配置中的 `memory` 单位是 MiB。新启动的实例记录实际启动参数，旧记录不能证明显式加速器。不能验证时选用其他合格实例，或在获准的停机后用目标配置重新启动。
6. 记录 `run` 或 `install` 验收成功时最后一行 JSON 的 `launch`。自动清理只用 `stop <profile> --if-launch <原标识> --wait`，不能从后续 `status` 补领标识。手动明确要求停止当前实例才可省略 `--if-launch`。已有会话继续保留。

## 两层磁盘

- 优先借用兼容的空闲工作机。需要独立工作机时，从已审核的兼容模板克隆，没有模板则全新安装。命令与实例初始化脚本契约见[磁盘分层与克隆](../README.md#磁盘分层与克隆)。
- 新机验收并停机后，首次 `run` 自动固定私有只读底盘，后续写入独立的 `disk.qcow2`。首次分层中断时保留原目录，核实已停机且无占用后以相同配置重试 `run`。旧单盘继续原样使用。禁止手工接链、向底盘提交差异或替换其他机器的增量盘。
- 私有底盘可能包含本机身份及历史数据，禁止直接克隆。仅使用已获准共享、不含原机身份和用户数据的现成模板。
- 使用 `clone` 时提供独立的配置、名称、状态目录、接入与控制端口、必要的每机固件变量及身份初始化。不得继承原机主机密钥、测试租约、用户数据、凭据或验收状态。克隆后再用 `run` 验收。按任务实际需要检查并补齐运行依赖。

## 持锁进程退出后

`status` 只读查询 QEMU，暂停和恢复不会重新执行启动检查或安装。`launcher_owner` 和 `test_owner` 可能显示 `absent`、`active`、`owner-exited`、`cleanup-uncertain` 或 `unknown`。`ready` 且 `launcher_owner` 为 `absent` 是正常状态。进程退出后操作系统释放文件锁，遗留的 `owner.json` 用于核实工作。保留 `session.guard`、`test-environment.guard` 和 `stop.guard`，同一类操作需要锁定同一个文件。

- 在原有授权范围内使用正常入口。`run`、`install` 和 `stop` 核实已退出的启动命令和 QEMU。测试入口和停机操作还会核查遗留测试租约。无需定时清理、后台重试或保留启动终端。
- 自动回收要求记录属于本机和该状态目录，持有者及已登记的传输子进程均已退出。回收虚拟机记录时还须确认本轮 QEMU 已退出、端口空闲、没有冲突的测试和停机请求。启动中断留下的未验收实例不能借用。只有可核实的独立实例才允许显式停机，无法确认进程归属时保留现场。
- `stop` 在当前专用范围内核实测试租约、原生身份和私有套接字对端，禁止新借用后发送 ACPI 关机请求。`stopping` 表示尚未确认退出，按需用 `status` 检查。`stop --wait` 等待进程退出和本轮端口释放，共用 60 秒。容器内的工作客户机应在原容器退出前完成回收。确认允许强制停机后才使用 `stop --force`，同样受身份、范围和测试租约约束。升级前启动的客户机保留原会话，正常停机后再次启动才使用新通道。
- 若进程已退出但提示 `cleanup is pending`，保留记录。按报错核实端口用途、系统错误码和可见的监听进程。冲突解除后用原始 `launch` 重试 `stop <profile> --if-launch <原标识> --wait`。不要终止其他监听者、手工删除记录或改用新实例的标识。
- 只读预检中断可直接恢复。Ubuntu 运行包安装和原生测试另需[客户机完成证据](test-execution.md#中断后的完成核验)。脚本只核实上次工作，不代为续跑、重复安装或报告成功。报告待取回时借用与关机都会被阻止，按[指定租约恢复](test-execution.md#指定租约恢复)操作。
- 旧版或损坏的记录、`cleanup-uncertain`、尚未确认的进程创建或远端写入、Appium 会话和 macOS 桌面操作均保留待查。检查本轮日志、原生身份、SSH 转发和相关服务，仍无法确认时说明缺少的证据，保留现场。此流程仅适用于工作客户机，Alpine 后端和受管构建锁各自独立。

## 安装与连接

使用 `scripts/guest-vm.py <action> <guest.json>`，可选 `install`、`run`、`stop`、`status`、`plan`、`recover`、`clone`。客户机 JSON 配置与 Alpine `.profile` 不同。多个工作虚拟机可以同时运行，各自使用独立状态目录、磁盘、租约及宿主机 SSH 端口。不在工作客户机安装 Docker 代理或后端凭据；宿主机 Docker、Testcontainers 保持独立。

Ubuntu 使用经过验证的 cloud-init 镜像。Windows 使用适合兼容介质的 BIOS/MBR amd64 无人值守应答文件。介质、运行时归档及准确配置字段见[安装说明](../README.md#安装与运行)；不支持的安装器使用[自定义适配器](../README.md#自定义无人值守适配器)。Intel macOS 在规划或安装前先阅读 [macOS 准备](../README.md#intel-macos-无人值守安装)。

新建 Ubuntu（含 VirGL）、Windows、Intel macOS 及自定义客户机均可省略整个 `appium` 对象。按[桌面初始化](../README.md#自动桌面运行时初始化)独立准备会话、分辨率和运行包。VirGL 安装仍须提供 `--requirements`。Windows 自定义分辨率需要宿主构建的显示程序集。macOS 使用与所选模式匹配的私有安装包。自定义适配器提供自己的种子和验收。已有 Appium 客户机保留原配置，也可以运行原生测试。

需要 Appium 时，在与目标操作系统和 CPU 架构匹配的指定准备环境中，通过 `scripts/build-appium-runtime.py` 准备 Appium。显式固定项目所需驱动版本（Windows 桌面示例：`--driver appium-desktop-driver@2.8.0`）。在配置 `appium` 对象中提供归档、校验和和唯一宿主机端口。通过 `scripts/connect-appium.py` 连接，首次核对 SSH 主机密钥指纹。Windows 使用持久自动登录测试账户及交互登录任务，让应用只在客户机桌面打开。应用产物暂存和后端连通性由项目自身测试工具安排。不得将项目路径、应用包、测试命令、凭据或特定项目 SDK 固化到运行时中。

所有新启动的工作客户机通过本机私有 Unix 域套接字管理。准备时通过 JSON `graphical` 布尔值选择桌面组件（Ubuntu XFCE/LightDM，或 Windows Server Desktop Experience，相对于 Core）。图形客户机设置不同且仅监听回环的 `qmp_port`，供面板只读捕获。无显示的 macOS 也需要独立的回环 QMP 端口 执行 Recovery 自动化。捕获支持缺失时先调查，不要仅为填充面板就修改运行中客户机。

安装 Appium 前验证运行时平台和 x64 架构。不根据宿主机系统推断，也不接受缺失元数据。旧版钩子记录无法证明脚本一致时，使用独立状态目录。具体边界见[初始化兼容性](../README.md#初始化兼容性)。

## Windows 受管运行时

Windows 11 x64 上默认使用四个 vCPU 和 `qemu_runtime: "whpx-reset"`。`install`、`run` 构建或验证受管 QEMU 11.1.2 运行时，包括私有 DLL 和固件；只编译 WHPX。使用 Python 3.12+ 和 MSYS2 UCRT64（非标准宿主机位置通过 `QEMU_MSYS2_ROOT` 指定）。可提前用 `scripts/whpx_runtime.py` 准备。`plan`、`status`、`stop` 从不构建。受管运行时保留已测试的 `Westmere,-vmx,-svm` CPU 参数，不显式覆盖 `qemu`，也不配置 `install_reboots` 冷启动预算。Linux 宿主机配置必须显式选择系统运行时和 KVM。

受管运行时来源、构建恢复和验证见 DEVELOPMENT.md。随包本地分区重置补丁改编自上游提案；原版 11.1.2 在已测试宿主机上仍失败。CET/XSAVE 补丁还按所选模型及客户机 XSAVE/XSAVES 支持限制 WHPX CET 位；不得在 Westmere 重新启用宿主机 CET。除启动就绪外，也验证客户机实际标志；调查 init panic 时私下保留崩溃磁盘和 RAM。不隐式替换系统 QEMU。缓存运行时执行前检查哈希，构建配方变化使用独立缓存。

修改运行时实现或重启验证时，另读[维护与验证](../DEVELOPMENT.md)。运行时就绪与所请求的应用测试结果分别判断。

## Windows 上的 Ubuntu GPU

Windows 11 x64 上的 Ubuntu OpenGL 使用可选受管 `virgl-whpx` 运行时和 `profiles/ubuntu-virgl-whpx.json`。阅读所属 README 的 Ubuntu GPU 章节。通过 `scripts/virgl_runtime.py` 构建固定版本公开源码；不得用缓存的私有实验二进制替代或覆盖系统 QEMU。使用项目可移植 `--requirements` 在全新状态目录安装；不通过改配置把已有软件渲染磁盘转换为 GPU 环境，也不伪造初始化回执。

生成的 GPU 会话继承专用 Xorg 控制台，保留隔离的 D-Bus、AT-SPI 及临时解锁的原生密钥环。要求当前启动和会话回执、硬件 VirGL、实际渲染、所选原生或 Appium 接口的输入和截图，再验证未经修改的业务验收。即使 SDL 隐藏，也要求宿主机桌面已登录；会话 0、注销和宿主机开机自启动尚未验证。受管运行时通过按需扫描输出快照支持面板 QMP 捕获；对照所选测试接口的截图验证方向、颜色和当前尺寸。CUDA、Vulkan 和视频解码未验证。源码重建、失败回归和冷启动验证见 DEVELOPMENT.md。

## 实验性 Windows viogpu

仅提供源码的隐藏 SDL/VirGL 实验见 DEVELOPMENT.md 的 viogpu 实验章节。在准备隔离源码和运行时目录树前，通过 `scripts/verify-viogpu-bundle.py` 验证固定版本包。不提供新受管运行时名称或无人值守客户机驱动安装。

客户机 GPU 配置、签名选择、修补二进制和回滚状态留在使用项目外。不改变宿主机 Secure Boot。使用现有测试运行器管理的临时 Appium 传输；隐藏显示仍要求客户机桌面已登录。SSH 就绪、旧 DLL 的热重启或早先全套测试结果，都不等于当前 GPU 验收通过。
