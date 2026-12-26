# 仿真调度与版本适配

## 先确定哪些进程共享配额

审批软件、MCP 和后台执行进程默认读写同一个 `AEDT_MCP_STATE_DIR/resources`。同一状态目录下的任务共享名额，CPU 和内存则采样整台机器。不同 Windows 账户或不同状态目录默认分开记账。要在多个可信账户之间统一记账，给对应进程设置同一个本机绝对目录 `AEDT_RESOURCE_DIR`，并仅授予需要协作的账户读写权限。该目录含进程号、任务标签与策略，不要把各账户的审批名单、项目或会话注册表合并到一起。

调度约束作用于本项目接入的求解和已批准 Builder。外部手动求解、其他 MCP 与脚本不会登记在本队列里，但它们消耗的 CPU 和内存会减少可用余量。已有任务不会被暂停、终止或修改。切换策略无需重启 AEDT。新部署后，请让客户端重新加载 MCP，并在已有后台进程空闲后切换到新版。

## 在审批软件中配置

![仿真调度界面，使用模拟数据展示两项运行、一项排队](resource-scheduling-demo.png)

图中为模拟队列，实际数值以本机面板为准。

按 **Ctrl+4** 打开「仿真调度」。面板约每两秒刷新一次，显示 CPU、可用内存、近一分钟变化、预留量、队列和当前还能容纳的默认任务数。填写数值，勾选「允许并发」，点击「应用设置」。建议从两个独立任务开始，按实际求解器、HPC 许可与历史内存峰值调整。程序不会自动取得额外许可。

| 设置 | 作用 |
|---|---|
| 允许并发 | 默认关闭，最多接收一个任务。关闭时等已接收的任务自行结束。 |
| 暂停新任务 | 阻止新任务开始，已在运行的任务继续。 |
| 最大并发数 | 并发开启后默认 2，取值 1 至 64。 |
| 默认核数 | 自动分配的上限，默认最多 4 个物理核。允许并发时，余量不足可降低自动分配的核数。 |
| CPU 阈值 | 默认 90%。同时检查实际负载和已预留的核数。 |
| 系统保留 GiB | 默认为物理内存的 10%，最多 32 GiB。 |
| 每项内存 GiB | 默认为物理内存的 20%，最多 32 GiB。求解规格的 `execution_policy.estimated_memory_gb` 可以提高预留量。 |

这些数值用于启动前判断。实际内存可能超过估算，程序不会更改进程优先级或强制限速。模型在自适应网格阶段可能出现峰值，应按已知峰值留余量。自带求解代码的 Builder 仍执行已批准的参数；要让调度器直接分配核数，使用分离的受控求解，省略 `num_cores` 与 `num_tasks`。显式核数先按求解规格解析，在调度阶段不会被静默缩小。

## 串行扫频时自动分配核数

「允许并发」控制同时运行的作业数。`frequency_distribution="serial"` 控制单个 HFSS 作业如何处理频点。HFSS 逐个计算频点时，每个频点仍可使用多个 CPU 核。

在受控求解规格的 `execution_policy` 中加入下列设置，或在 `submit_guarded_run` 中传入 `frequency_distribution="serial"`。请保留规格中的其他预算和限制。

```json
{
  "execution_policy": {
    "frequency_distribution": "serial"
  }
}
```

- **自动分配**。在规格和提交参数中都省略 `num_cores`。`num_tasks` 可以省略或设为 `1`。勾选「允许并发」后，调度器在启动前按 CPU 余量选择核数，受面板「默认核数」和规格 `max_total_cores` 限制。例如，上限为 4 核、当前仅余 2 核且其他条件满足时，求解使用 2 核。
- **固定分配**。显式指定 `num_cores` 时沿用规格解析后的核数。需要固定 4 核时填写 `num_cores=4`。如果解析后仍需 4 核而当前仅余 2 核，作业会等待。
- **关闭并发**。仅设置串行扫频时沿用单核默认值，同时最多运行一个作业。

以上三种情况均只使用一个 CPU 求解任务。请省略 `num_gpus`。显式填写 `num_tasks=1` 不影响自动分配。

## 从 Aster 启动并行粗筛

1. 使用定制 MCP 的 `get_resource_status` 读取 `policy`、`available_slots`、`jobs` 和 `reason`。AI 可以按余量减少派单，不能通过此工具更改操作员设置。
2. 通过定制 MCP 启动独立、空闲、无工程的托管会话。选择具体 PID，不借用用户手动打开的窗口。每次尝试使用独立路径。
3. 在 Builder 配置里将 `pid` 设为第一个 PID，设置设计名称、审批过的 Builder、独立目录和预先登记的物理约束文件。沿用正常的审批、收敛、证据和预算要求。
4. 如果 Builder 自己计算并返回指标，省略 `--solve-config`。如果它只建模并保存了本次尝试目录内的副本，附上独立求解设置。

```powershell
aster search screen --plan plan.json --config builder.json --parallel-pids 101 202 --solve-config solve.json --resource-wait-s 300
```

这里的 PID 仅供示例。并行粗筛会根据可用名额逐步派发；单窗口和精搜沿用原流程。守卫在每次启动前再次检查资源和目标冲突。独立求解使用 `one_shot_daemon`，同一请求由后台服务或备用线程中的一方领取。只在校验过本次副本的实际路径后，才通过 `close_projects(expected_project_paths=...)` 关闭该副本。

## 排队和恢复

- 队列下方默认显示首个等待原因。选择一行可查看本任务的原因，包括 CPU 或内存余量不足、同一会话或目录被占用、前方任务优先。调度器按到达顺序比较当前能启动的任务，自动分配核数的任务和固定核数的任务共用这套规则。
- 同一活动目录内重复提交相同目标、候选、参数和求解设置时，`reused=true` 表示沿用原任务。请继续查询该 `run_id`。`cached=true` 则表示复用了已完成的结果。新记录包含完整规格摘要。同一版本号下重建规格且内容变化时，新记录不会被误用。旧记录仍按原缓存规则匹配。
- `extra_setups` 只允许列出本次需要求解的其他 Setup 名称。所有名称必须明确且互不重复。运行授权只覆盖登记的工程、设计和 Setup。排队后规格发生变化会返回 `SPEC_MISMATCH`，请复核规格后再提交。
- 手动恢复和后台恢复互斥。尚未确认提交、仍由其他执行进程持有或需要人工核查的任务不会启动第二次收尾。恢复会沿用原有切面、扫频和频点设置。`solution_data_complete=null` 表示有 Setup 无法确认结果是否齐全，应结合导出和收敛证据核对。
- `RESOURCE_BUSY` 且 `executed=false` 表示该调用未执行。直接求解入口可立即返回，Builder 和受控求解可有限等待。粗筛会保存已完成结果及尚未执行的候选，资源恢复后按原配置续跑。
- 待核实的任务仍预留预算。遇到失联或超时，请先核实对应 PID、工程、求解日志和运行记录，避免重复提交。已绑定 PID 的失联预留在目标进程退出或进程号被复用后清理。不要手工删除正在使用的状态文件。
- 2023 R1 的 HFSS 普通命名 Setup 采用原生阻塞求解。返回后仍须核查结果与收敛证据。长求解应预设足够的 RPC 和 worker 超时。

## 独立部署官方组件

本项目使用 Python 3.12、MCP Python SDK 1.x 与 [PyAEDT 1.12.0](https://github.com/ansys/pyaedt/releases/tag/v1.12.0)。附加已有窗口时核对目标 PID、创建时间、端口与桌面实例，不主动抢焦点。变更 PyAEDT 时须复核附加保护涉及的上游文件。

[Ansys 官方 MCP 0.6.3](https://github.com/ansys/pyaedt-mcp/releases/tag/v0.6.3) 和本项目的分发名均为 `ansys-aedt-mcp`。使用[单独的依赖环境](https://github.com/ansys/pyaedt-mcp/blob/v0.6.3/pyproject.toml)安装官方组件。

```powershell
py -3.13 -m venv .venv-official
.\.venv-official\Scripts\python.exe -m pip install "ansys-aedt-mcp==0.6.3" "pyaedt==1.12.0"
.\.venv-official\Scripts\python.exe -m pip check
```

客户端可使用独立名称注册官方入口，指定 `--transport stdio --version 2023.1`（按实际安装版本调整），仅开放 `check_aedt_installed`、`check_aedt_status` 和 `find_api`。工程操作与求解继续使用定制入口，避免绕过审批和统一调度。
