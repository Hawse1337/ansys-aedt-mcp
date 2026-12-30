# Ansys AEDT MCP

该模块通过 PyAEDT 让 Codex 等 MCP 客户端控制 Ansys Electronics Desktop。默认并经过实机验收的目标版本是 AEDT 2026 R1。

**[下载 Windows 版 AEDT Builder Approver 1.8.9](https://github.com/Hawse1337/ansys-aedt-mcp/releases/download/v1.8.9/AEDT.Builder.Approver.exe)** · [并行仿真](#并行仿真) · [版本说明与校验值](https://github.com/Hawse1337/ansys-aedt-mcp/releases/tag/v1.8.9)

按 Ctrl+F 搜索 Builder、申请原因或来源。双击待审批项进入审查，点击“展开”阅读完整说明。在审批历史中可按处理状态筛选。按 F1 查看全部快捷键。更新桌面端时，先退出旧版审批程序，再打开新版。AEDT 窗口可以保持打开。

“优化运行”中的“完成门槛”会显示 Aster 当前的“等待审批”“预检受阻”或“运行中”状态，可以直接搜索这些文字。预检受阻时可保留原工程窗口，改用符合要求的空窗口重试。恢复后按 F5 刷新。“记录时状态”保留当时的结果。

![新版审批工作台显示模拟申请和自动审批跳过原因](docs/approver.png)

通过[接管已打开的 AEDT 窗口](#接管已打开的-aedt-窗口)功能，配合 Aster 2.0.2，确认目标窗口后即可读取当前设计的报告，无需关闭工程。

## 导出与审批

读取已有结果时，直接调用下列工具即可，无需登记 Builder、开启低风险自动审批或启用调试模式。

| 需求 | 工具 |
|---|---|
| 在任意坐标提取 HFSS 复数 E/H 场 | `export_saved_fields`，传入毫米坐标或 `.pts` 文件 |
| 批量导出 CAD、配置、截图、场图、报告、复数曲线、S 参数、远场及求解记录 | `export_saved_results`，一次可请求 1 至 32 项 |
| 从已打开的设计导出 | `export_results`、`export_config`、`screenshot`、`export_farfield_report`、`export_report_image` |

前两个工具使用空闲且未打开工程的受管实例。提供已关闭工程的绝对路径和全新的输出目录。工具只打开副本，不保存工程、不补算缺失的频率。请预留副本空间，以生成的完整清单为准。参见[批量导出示例](README.md#batch-export-without-builder-approval)。

新 Builder 申请若返回 `use_export_tool`，按 `next_tool` 改用指定接口。原脚本没有被批准或执行。需要额外操作的自定义脚本仍走原审批流程。

本版还支持 AEDT 2023 R1 的阻塞式 HFSS 求解与可选串行扫频。独立的[调试模式](docs/CLIENTS.md)按用户开启，关闭时不会中断已提交的求解。

## 接管已打开的 AEDT 窗口

保留当前窗口和工程，在常规 MCP 连接中操作。接管只针对用户选定的窗口，无需打开调试模式。

1. 调用 `guard_status`。如果目标已登记，按 PID 连接。如果在 `scan.unmanaged` 中找到目标，复制该行的 `pid` 和完整的 `create_time`。
2. 调用 `adopt_aedt_session(pid=所选PID, expected_create_time=原始创建时间)`。用户在 Windows 弹窗核对 PID，确认窗口空闲后再同意。取消、正在求解或身份核验失败时，停止操作并保留窗口。
3. 成功后调用 `read_existing_report(pid=所选PID)` 列出当前设计已有的报告。要导出指定报告，再传入准确的 `report_name`、全新输出目录的绝对路径 `output_dir` 和 `format="csv"` 或 `format="jpg"`。读取过程不切换设计、不保存工程、不发起求解。
4. 调用 `release_adopted_session(pid=所选PID, expected_create_time=原始创建时间)` 解除授权。窗口和工程保持打开，已有求解继续运行。

接管返回 `access=read_only` 时，只可查询工程、读取已有报告等。通过 gRPC 核验且确认空闲的窗口可返回 `access=guarded`，仍须遵守原有建模和求解审批规则。共用同一守卫状态目录的同一 Windows 用户会话可复用授权，直到解除接管或该 AEDT 进程退出。

接管窗口时还有两点需要注意。

- **导出报表图片**。窗口空闲且授权为 `guarded` 时，`export_report_image` 可以在当前 HFSS 设计上使用 `report_specs` 或 `plots`。请使用未占用的报表名和新的本地输出路径。默认导出后移除临时报表，`keep_report=True` 可保留成功导出的主报表。已有报表请直接传 `report_name`。
- **运行 Builder**。加载脚本前会检查窗口中的所有工程。若有工程位于本次工作目录和输出目录之外，或无法核实路径，会返回 `BUILDER_PROJECT_PREFLIGHT` 和 `executed=false`。保留原窗口，改用空闲的空窗口，或省略 `pid` 和 `port` 让 MCP 启动独立会话即可。

配套 Aster 支持 `aster session list`、`aster session adopt --pid <PID>` 和 `aster session release --pid <PID>`。请把 `<PID>` 替换为用户选中的进程号。

## 架构

```text
Codex -> FastMCP stdio server -> 外部 PyAEDT broker -> 明确的 AEDT PID 或 gRPC port
```

AEDT 内部不运行 MCP 脚本、socket server、扩展或后台线程。MCP 为每个明确目标建立一个外部 broker。使用 gRPC 时，broker 复用 PyAEDT 连接，分离时调用 `release_desktop(close_projects=False, close_on_exit=False)`。没有 gRPC 的窗口可通过已注册的 Windows COM 对象只读访问。

AEDT 2026 R1 的 gRPC 会话要求客户端持续存在；如果每条命令后都结束 PyAEDT 客户端，对应 gRPC 监听也会消失。外部 broker 既避免每次工具调用重建 AEDT，也不会在 AEDT 内留下 Toolkit/Automation 脚本状态。

在 Windows 上，接管用户窗口时禁用关闭监视器。由守卫启动的窗口仍由对应的 broker 监视。如果出现 busy 弹窗，或主窗口从可见变为关闭，broker 会把它视为用户明确发出的关闭请求，通过现有 PyAEDT 会话调用 AEDT `QuitApplication()`，随后退出 broker，避免留下无窗口的 AEDT 进程。

## 安装

使用 Python 3.12 或更高版本：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -e .
```

项目固定使用 [PyAEDT 1.12.0](https://github.com/ansys/pyaedt/releases/tag/v1.12.0)。使用 `launch_aedt` 时，`AEDT_INSTALL_DIR` 必须指向包含 `ansysedt.exe` 的目录。[官方 MCP](https://github.com/ansys/pyaedt-mcp/releases/tag/v0.6.3) 与本项目的 Python 包同名，请安装到独立环境。审批、优化和求解继续使用本项目入口。

## 并行仿真

在审批软件按 **Ctrl+4** 打开「仿真调度」。初始为串行。根据许可和历史峰值填写并发上限、默认核数、CPU 阈值、系统预留内存和单任务内存，勾选「允许并发」并点击「应用设置」。勾选「暂停新任务」可以停止派单，已启动的求解继续运行。

受控 HFSS 求解可设置 `frequency_distribution="serial"`，并在 `execution_policy` 和提交参数中都省略 `num_cores` 和 `num_gpus`。`num_tasks` 可以省略或设为 `1`。开启并发后，调度器按启动时的 CPU 余量分配核数。HFSS 仍用一个求解任务逐个计算频点，只使用 CPU。关闭并发时，此配置沿用单核默认值。需要固定核数时，填写 `num_cores`。

AI 通过 `get_resource_status` 查看可用名额、当前内存压力和五秒后的预计余量。Windows 下取可用物理内存和系统剩余提交额度中的较小值，无法读取提交额度时用可用物理内存。余量偏低时限制派单，预计余量触及保留量时暂停派单。AI 还可调用 `protect_resources(reason)` 临时暂停派单 30 至 600 秒，默认 120 秒。点击「仅解除 AI 暂停」可提前解除该次暂停，内存保护和人工暂停仍然有效。

危险线取物理内存的 4% 和 16 GiB 中的较小值。只有实测余量不高于危险线，且 `eligible_stop` 指向预期任务时，AI 才能将当前票据作为 `stop_ticket` 传给 `protect_resources`，申请安全停算。目标仅限同一 Windows 用户、同一登录会话中最新符合条件的求解，且必须在由常规 MCP 启动的专用无界面实例上运行。后台监测不会自行停算。返回 `requested` 后仍需核实求解是否结束。AEDT 2023 R1 等版本若无法核验原生求解状态或不支持安全停算，只能限制新任务。

每个任务使用独立的空闲托管窗口和工程副本。Aster 粗筛可用 `search screen ... --parallel-pids PID1 PID2`。具体阈值、版本限制和多用户配置见[调度说明](docs/RESOURCE_SCHEDULING.md)。

## MCP 配置

参考 `examples/mcp_config.example.json`，把 `<repo>` 替换为本目录的绝对路径。

## 明确指定目标

系统没有隐式默认 AEDT 会话。

1. 调用 `check_aedt_installed` 和 `check_aedt_status`。
2. 用 `guard_status` 查看登记状态，按需连接已登记目标、接管已有窗口或启动新会话。
3. 明确选择一个 PID 或一个 gRPC port。
4. 每个目标工具必须且只能传入 `pid` 或 `port` 之一。

服务器不会自动选择最近启动或前台窗口。探测成功后，返回的 PID 和 port 会登记为同一个 broker 的别名，因此后续可以继续使用任一明确标识访问同一会话。

## 生命周期

- `connect_to_aedt` 或 `check_aedt_connection` 在首次使用时创建 broker，并探测选定窗口的连接状态。
- 工程和仿真工具复用该 broker。
- `disconnect_from_aedt` 可选择关闭守卫启动的窗口。`release_connection` 始终保留窗口，接管授权仍有效。
- MCP 正常退出或 broker stdin 关闭时也会释放全部连接。
- 直接关闭受监视的守卫启动窗口会触发 `QuitApplication()`，并结束该目标的 broker。
- broker 超时只会结束 broker，不会强制结束 AEDT。

通过 MCP 启动的会话优先使用 `launch_aedt` 返回的 port。用户手动打开的窗口请按上文的接管流程处理。

## 工具

与官方 PyAEDT MCP 同名的工具：

- 生命周期与诊断：`check_aedt_installed`、`check_aedt_status`、`launch_aedt`、`connect_to_aedt`、`disconnect_from_aedt`、`clear_aedt`、`get_pyaedt_logs`。
- 工程与设计：`list_projects`、`list_designs`、`open_project`、`save_project`、`create_design`。
- 自动化：`run_python_code`、`run_python_script`。
- 仿真与证据：`validate_design`、`analyze_design`、`export_results`、`export_config`、`get_model_info`、`screenshot`、`get_guidelines_for`。

`create_design` 支持 `Hfss`、`Maxwell2d`、`Maxwell3d`、`Q3d`、`Q2d`、`Icepak`、`Circuit`、`TwinBuilder`、`Mechanical`、`Emit`、`RMXprt` 和 `Hfss3dLayout`。

保留的本地扩展：

- `list_aedt_sessions`、`check_aedt_connection`、`release_connection`：明确目标的 broker 控制。
- `get_project_info`、`close_projects`：结构化工程检查和限定范围的清理。
- `create_hfss_design`、`start_analysis`、`get_analysis_status`：原有 HFSS 工作流。
- `build_wr90_waveguide`：专用 WR-90 TE10 建模、校验、求解与导出流程。

## Maxwell 专用工具

常规 MCP 服务注册了 76 个工具，其中 15 个 `maxwell_*` 工具覆盖线圈端子、绕组、端子关联、电流激励、旋转/平移运动带、力/转矩、涡流、求解设置、局部网格、设置读回、状态、数值结果及场图。每个工具要求明确 `project_name`、`design_name` 和 `pid`/`port`。

详见 [Maxwell 工具、参数、示例及验证边界](MAXWELL_TOOLS.md) 和 [离线及实机验证记录](MAXWELL_VALIDATION.md)。更新后重启 MCP 服务并刷新客户端工具清单，已有 AEDT 窗口可以保持打开。运动工具分配已有 band，不自动创建或验证包围几何；真实电机瞬态、网格/时间步收敛及工程结论仍需专门验证。

## Icepak 示例

1. 用明确的 `pid` 或 `port` 连接。
2. 调用 `create_design(app_type="Icepak", project_name="Cooling", design_name="BoardThermal")`。
3. 使用 `run_python_code` 创建 Icepak 几何、材料、热源、开口、风扇、网格操作、监视器和 setup。
4. 先调用 `validate_design`，再调用 `analyze_design`。
5. 确认求解状态，并复核日志、监视量稳定性、最高温度、质量流量守恒、热平衡、网格/收敛数据和云图。

设计级 `analyze_design` 是非阻塞调用。返回 `started=true` 只证明任务已提交，不能证明求解完成或工程结论有效。

对于 Icepak，未提供自定义 ACF 文件时，`analyze_design` 默认启用 `icepak_safe_mode=true`。此可靠性模式使用单核、禁用 GPU 分配与自动 DSO 设置，并在返回值中同时给出 `requested_resources` 和 `effective_resources`。只有在目标 AEDT 安装上验证过并行配置后，才建议显式设置 `icepak_safe_mode=false`；调用方提供的 `acf_file` 也会优先于安全模式。

对于已求解的 Icepak 设计，`export_results(export_type="convergence")` 会从原生 `.sd` 结果文件提取残差监控历史并写入 CSV；`export_results(export_type="mesh")` 会先导出 solution profile，再把节点数、面数、单元数及正常完成标记写入 CSV。返回值会记录 `export_method`、源文件和解析明细。这两条 Icepak 专用路径绕开了部分 AEDT 版本中不可用的通用 `ExportConvergence` 与 `ExportMeshStats` 调用。

资源 `aedt://status` 与 `aedt://agent-instructions` 不会隐式连接 AEDT。

## 清理旧工具栏

旧版的 `Start AEDT MCP Bridge` 和 `Stop AEDT MCP Bridge` 按钮不再使用。只清理这些已知条目：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\remove_legacy_aedt_mcp_toolbar.ps1" -AedtRoot "G:\ANSYS206\ANSYS Inc\v261\AnsysEM"
```

## 验证

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\scripts\run_live_acceptance.ps1 -Mode both
```

实机验收覆盖明确 PID/port、同一 broker 连续命令、一次性 HFSS 工程保存，以及 broker 仍连接时正常关闭 AEDT。若出现“being used by another application, script or extension wizard”弹窗，测试会失败。
