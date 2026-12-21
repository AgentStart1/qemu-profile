# 主机运行时迁移清单

基线为合并 #1 的 0.1。下表中的 Python 和 Shell 入口相对 `runtime/scripts`，Rust 模块相对 `crates/core/src`。除注明客户机外均在宿主执行。验收记录区分模拟验收、真实 QEMU 和完整系统验收。

| 原入口与职责 | 隐式依赖和共享数据 | Rust 边界 | 0.2 范围与进度 | 对照测试 |
| --- | --- | --- | --- | --- |
| guest_config.py、guest_registry.py 解析、发现、编辑 | 相对配置目录、HOME、注册表、Windows 路径别名 | profile、catalog | 部分迁移，注册表合并已原生 | CLI catalog |
| lib.rs doctor、compat.rs → profile-bridge.py snapshot、screen | doctor 执行 python 和 bash，运行中查询和截图依赖 Python 与脚本树 | catalog、native、qmp | 待迁移工作机 | test-status、test-guest-panel |
| guest_process.py、process_identity.py | Win32 句柄、作业、TCP 表，Linux /proc、pidfd、ss | platform | 已拆分平台身份与监听器校验，信号仅限本次子进程 | test-guest-machine |
| guest_lease.py、guest_session.py、guest_machine.py | session/test-environment/stop.guard，owner.json、dedicated.json、QEMU_GUEST_SCOPE、running.json v2/v3 | lease、work | 待迁移 | test-guest-recovery、test-guest-reuse |
| guest_reconcile.py、guest_recovery.py 远端副作用和报告 | SSH、客户机 APT、systemd、报告清单 | 显式 guest recover | 保留，不能只按持有者退出清锁 | test-guest-recovery |
| guest-vm.py arguments、guest_hardware.py、guest_qmp.py | qemu、固件、路径占位符、私有 AF_UNIX、旧面板回环 QMP | plan、hardware、qmp | 已迁移参数和请求关联，待交叉验证 | test-work-guests、test-guest-machine |
| guest-vm.py run/stop、guest_reuse.py | installation.json、installed.json、runtime-requirements.json、known_hosts、SSH/ssh-keygen | work、services | 待迁移已安装的普通 Ubuntu 和 Windows | tests/compatibility.py |
| guest_layers.py、guest_clone.py | qemu-img、disk-layer.json、模板、seed、平台离线适配器 | storage、installation | 已迁移回执与分层，克隆待接入，禁止复制带身份的工作盘 | test-guest-layers |
| whpx_runtime.py | 既有缓存清单和配方，构建另需 Python → MSYS2 Bash、objdump | plan | 迁移已准备运行时的选择和验证，构建保留 | test-whpx-runtime |
| guest-vm.py install、guest_seed.py、windows_image.py | Python、pycdlib、平台介质工具、PowerShell | compat | 保留至 0.3 | test-work-guests |
| macos_*.py、reims_runtime.py、virgl_runtime.py、prepare-appium-runtime.py | Python、Shell、GPU 及外部构建工具 | compat | 保留特殊运行时与部署 | test-macos-desktop、test-virgl-runtime |
| create-vm.sh、start-vm.py、stop-vm.py → vm_lifecycle.py → vm-lifecycle-step.sh | Python、Bash、dirname 等 Unix 工具，gvproxy、Go 代理、全局 run 目录 | compat | 保留 Alpine，服务探测单列 | test-vm-lifecycle、test-vm-state |
| status-server.py、status.py、status_resources.py | uv、Python、psutil，Windows 指标另有 collect-resource-metrics.ps1 | CLI mcp | 保留至 0.6 | test-status-panel |
| templates/guests、安装应答和验收脚本 | 客户机 PowerShell、cloud-init、Python、Shell | 客户机内部 | 计划保留 | 真实系统验收 |

## 路径和交接

- 配置、注册表、Alpine 根分别由 `QEMU_PROFILE_HOME`、`QEMU_GUESTS_REGISTRY_DIR`、`QEMU_ALPINE_BASE_DIR` 覆盖。稳定 ID 源于规范化状态目录。缺失完整配置只能只读发现。
- 兼容入口从可执行文件旁或 `QEMU_PROFILE_RUNTIME` 定位，开发构建还搜索源码树。`QEMU_PROFILE_PYTHON`、`QEMU_BASH_BINARY`、Git Bash 的 usr/bin 和工作目录仅能影响相应兼容程序。原插件安装位置不应成为依赖。
- 启动、测试和停机互斥须按此顺序获取。文件锁随进程退出释放，目录凭据必须独立验证。停机前核对启动代次和对端，先关闭借用，正常关机超时保留状态。
- 旧脚本仍供安装、特殊平台、测试编排及显式兼容命令使用。迁移后禁止因原生入口出错而自动改走脚本。
