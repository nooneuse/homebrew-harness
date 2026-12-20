# Service 运维

[English](SERVICE_OPERATIONS.md)

Service 运维提供健康事实、写入者停靠、跨工作区保留引用、备份集合、仓库审查和兼容版本升级。它复用 Service、Run、TestRunner 和现有存储控制器；长操作返回持久编号，CLI、Text UI 与 Python 共用认证控制 API。

## 宿主配置

在仓库外 ServiceSpec 中增加 `operations`，完整示例见[英文文档](SERVICE_OPERATIONS.md#host-policy)。主要设置包括固定 Git 程序、外部备份目录、操作期限、磁盘阈值、审查范围/模型、保留参数及升级候选目录。

备份目录需仅属主可访问，并位于项目和控制目录之外。升级候选的验证源码和安装 package 同样使用外部宿主目录。`mode="isolated"` 要求候选运行版本测试使用真实 ContainerBackend；显式 local 模式用于可信、无发布凭据的原生测试场景。费用继续由提供商管理。

固定调度支持 `action="review_repository"`，例如 `every_seconds=43200` 表示每半天审查。该动作要求 repository_maintenance profile。模型不能指定执行程序、连接地址或任意清理目录。

## 仓库总览

用 `overview` 查看工作在等谁、哪里卡住、去哪里查证。CLI、Text UI（省略服务 ID）、Python 和远程客户端共用这一个只读查询。查询不调用模型、不轮询平台，也不授予权限。

```sh
homebrew-harness service overview SERVICE_ID
homebrew-harness service overview SERVICE_ID --section deliveries --json
homebrew-harness service overview SERVICE_ID --section blockers --limit 10
```

每页都包含服务状态、暂停范围、健康信息、各分区计数和共用的 `version`。默认的 `all` 先列阻塞，也可以直接选择一个分区。

| 分区 | 可以查到什么 |
| --- | --- |
| `blockers` | 健康问题、受影响的动作和工作区、暂停或失败的 Work、阻塞的 Run 和运维操作。仅在证据仍匹配时关联故障和恢复任务编号。 |
| `decisions` | 服务和活跃 Run 的请求。只有 `pending` 正等待决策。遇到 `expired` 或 `unavailable`，先回收件箱核对。 |
| `work` | 活跃及可恢复的 Work、需求版本、Run、进展和当前候选引用。 |
| `deliveries` | 当前候选和关联 PR。等待外部 CI 的 PR 可以处于健康状态。 |
| `discussions` | 活跃讨论、输入版本和关联 Work。 |
| `changes` | 按写入倒序展示最近 100 条活动、来源事件及已受理的提交、暂停、继续、重试或取消回执。`history_has_more` 表示还有更早记录。同一次变化可能留下多条记录，适合回看近期上下文。 |

`waiting_on` 标明当前依赖的维护者（`maintainer`）、参与者（`participant`）、审查者（`reviewer`）、运行时（`runtime`）或外部 CI（`external_ci`）。证据不足时显示 `unknown`。服务的暂停范围单独显示。要核对原始记录，可凭编号调用 `service.work.get(id)`、`service.delivery(id)`、`service.discussion(id)`、`service.record("incidents", id)` 或 `service.operation(id)`。简短预览仍可能包含私有信息。

各对象分别说明自己在等谁。手动暂停的 Work 等待维护者，关联的自动审批仍可等待运行时。如果当前恢复任务已排队或正在运行，Work 等待运行时。关联记录缺失或归属错误时，Work 显示 `unknown`，并用 `delivery_unavailable`、`progress_unavailable` 或 `recovery_unavailable` 标明无法核实的部分。其他记录仍可查阅。共享数据库故障仍会使查询失败。

健康检查、故障巡检和总览都会忽略旧需求或旧交接对应的候选故障。交付策略变更、请求取消或授权撤销时，可在 Work 的 `delivery_inactive_reason` 中查看原因。查询保留历史候选和原有审批。

```python
page = service.overview(section="blockers")
version = page["version"]
items = list(page["items"])
while page["next_cursor"] is not None:
    page = service.overview(section="blockers", cursor=page["next_cursor"],
                            expected_version=version)
    items.extend(page["items"])
```

翻页时保持分区不变，非零游标必须带上首页版本。CLI 会打印续读参数。每页默认 20 条，最多 100 条，受响应大小限制时可能更少。`details_omitted` 表示该条记录已精简。版本不匹配时丢弃已读部分，从零重新读取，服务重启后也一样。每次查询读取一个 Service 数据库快照，独立采样各子 Run 存储。版本覆盖所有分区展示的事实和服务启动代次，仅观察时间变化不会让版本失效。

## Supervisor 唤醒与值班记忆

Supervisor 默认关闭。新建 `repository_maintenance` 服务时，可在外部 ServiceSpec 中合入下面的配置来启用它。按 ID 重启已有服务会沿用已保存的配置。默认沿用维护模型，也可以把 `operations.supervisor_model` 设为已配置的模型别名。

```json
{"operations": {"supervisor": true}}
```

服务运行时，本地健康巡检按 `operations.health_seconds` 检查活跃工作、交付、待决事项、讨论和阻塞的变化。巡检也会从持久记录中补捞维护者消息、工作控制回执和外部新事件，不受总览最近 100 条记录的限制。尚未确认的回执即使落在游标之前，也会继续核对。心跳、重试时间、服务自身的消息回显和总览翻页版本变化不会单独触发唤醒。空仓库启动时保持安静。积压处理完后，若 24 小时内没有新证据或到期复查，Supervisor 模型调用为零。

巡检分批处理积压。每批最多检查 100 条输入记录，`service_page_rows` 较小时取更小值。事件列表的序列化预算取 64 KiB 和 `storage_record_bytes` 四分之一中的较小值，为总览、推理检查点和结果留出空间。完整任务仍受宿主单条记录大小限制。待确认的回执另存位置，确认后再处理。只有待确认记录或无效输入时，不为它们调用模型。

推理期间纯追加的消息留给下一班。巡检发现本班已读的事件被替换、撤回，或仓库事实发生变化时，旧结果失效。例如，追加一条维护者消息可以稍后处理，关联工作从等待评审变为已合入则需要重新判断。

每次值班都能看到上次的关注列表和本次冻结的快照。预览优先展示关注对象。模型可用 `service_read(kind="overview", identity=...)` 分页读取完整事实 `facts`、新增或变化的事实 `changed`、离开视图的引用 `removed` 和新输入 `events`。离开视图本身不能证明任务成功。预览和笔记可能含有私密内容，应视为不可信数据。

模型通过 `service_propose` 整体替换关注列表，最多保留 12 条。每条记录关注对象 `target`、原因 `reason`、证据引用 `evidence` 和复查条件 `check_when`，每项最多 240 个字符。对象和证据 ID 必须来自当前事实或新输入。`next_check_at` 可留空或填写未来的 Unix 时间戳（秒），到期后首次有效巡检可排入一次复查。B1 只允许记录记忆和预约复查，不能审批、派工、修改工作或对外发布。

```sh
homebrew-harness service supervisor SERVICE_ID
homebrew-harness service job SERVICE_ID JOB_ID
```

第一条命令和 `service.supervisor_status()` 可查看已接受的记忆、复查时间、事件位置，以及最新任务的 ID、状态和触发原因。`cursor` 小于 `epoch` 表示最新观察尚未处理完。记忆和游标在同一事务里提交。重启后的首次采样完成前，待核对的值班任务不占用其他工作的调度机会。中断的尝试可能按维护任务重试策略重新调用模型。

- `job_state="unavailable"` 表示关联任务不可用。上次记忆仍可查看。巡检只重建尚未完成的值班任务。
- `job_state="failed"` 时保留上次记忆。排查后可用 `service.retry_job(job_id)` 重试当前任务。单纯追加消息不会绕过失败重试策略。
- `last_invalid_event` 记录最近一次跳过的异常输入的来源、编号和位置，方便核对原始记录。其余输入继续处理。

## Supervisor 受控协调

新建仓库维护服务时，可在外部 ServiceSpec 中单独开启协调。只开启 `supervisor` 会保留 B1 的观察和值班记忆能力。要启用 B2，请合入以下配置。

```json
{
  "operations": {
    "supervisor": true,
    "supervisor_coordination": true,
    "supervisor_max_delay_seconds": 3600
  }
}
```

模型可以在最终的 `service_propose` 中，与 `memory` 和 `next_check_at` 一起提交可选的 `actions` 列表。查询和拟定建议不会触发动作。提交时，运行时重新核对服务状态、目标版本及适用授权。内部请求、回执、记忆和游标在同一事务内落盘。其他已授权工作照常推进，无需等待 Supervisor 答复。

| 动作 | 范围与效果 |
| --- | --- |
| `diagnose` | 通过现有运维队列为未解决的故障请求内部诊断。已有诊断任务或结论时跳过。 |
| `plan_recovery` | 为已暂停且完成执行清理的工作请求恢复规划。规划模型能识别建议来自 Supervisor。保留现有规划和用户暂停状态，不授予执行权限。 |
| `prefer` | 让就绪工作在同优先级中靠前，保留原优先级和并发上限。 |
| `defer` | 暂缓符合条件的工作启动。其他工作仍可使用空出的执行机会。不会打断运行中的任务或改写暂停、审批状态。 |
| `release` | 凭准确的指令 ID 撤销 Supervisor 自己仍然有效的优先或暂缓建议。 |
| `brief` | 将 2–12 项不同的维护者待决事项归并为本地简报，逐项保留收件箱原始引用的目标、ID 和修订号。任一引用变化时，整份简报跳过。 |

每次值班最多提交 12 项动作，同一工作或故障最多一项，简报最多一份。优先和暂缓建议都记录原因、来源任务和到期时间（Unix 秒）。宿主指定从观察时刻起算的最长期限，默认一小时。启动对象或授权改变后，原建议失效。到期时运行时自行解除限制，无需模型调用。

阻塞概览会显示针对当前故障证据排队或执行中的人工诊断。同一故障涉及多行时，结算会逐行复核。已暂停的工作即使上次执行失败，只要完成了清理，也可以申请恢复规划。如果工作区已退役或必要证据无法读取，运行时会跳过这项规划，其他动作仍可结算。

Supervisor 自己派发诊断或规划、规划被认领、工作修订号单独递增，都不会触发新班次。结果、失败以及推理期间出现的其他变化仍会唤醒 Supervisor。下一班通过 `prior_receipts` 收到精简回执。重试或班次被替换时继续传递，直到有一班成功结算。维护者仍可随时查看最近一组回执。

通过 `homebrew-harness service overview SERVICE_ID --section work` 查看生效中的建议。暂缓工作显示 `waiting_on=supervisor`。通过 `homebrew-harness service supervisor SERVICE_ID` 或 `service.supervisor_status()` 查看最近一组动作回执和 `last_brief`。诊断或规划回执中的 `applied` 表示已派发，结果需按操作或任务 ID 追踪。`stale` 表示该动作未执行。简报保留生成时的引用，做决定前请重新核对收件箱。所有协调动作均无法发送消息、对外发布、授权或代答问题。

## Supervisor 试运行

在运行中的 `repository_maintenance` 服务上，可先预览 Supervisor 的建议。创建服务时，即使 `supervisor` 和 `supervisor_coordination` 都关闭，也可以把 `operations.supervisor_model` 设为已注册的模型别名来试用候选模型。省略时沿用维护模型。发起试运行需要控制权限，占用常规模型队列的执行机会并消耗 token。即使仓库处于空闲期，每个新请求也会主动发起一次预览。

```sh
homebrew-harness service supervisor SERVICE_ID --dry-run --request-id trial-1
homebrew-harness service supervisor SERVICE_ID --preview JOB_ID
```

第一条命令默认最多等待 30 秒，使用 `--wait 0` 可立即返回。若任务还在排队或运行，将返回的 `job_id` 传给第二条命令即可查看进度和结果。显式指定的 `--request-id` 最多 256 个字符，它和 `--preview` 的值都不能为空或全为空白。查看预览或重复提交同一个请求 ID 会沿用原始快照，不会额外调用模型。要重新采样，请换用新请求 ID 或省略 `--request-id` 让系统自动生成。一次尝试可以包含多轮模型推理，也可以在保存检查点后让出执行机会。试运行失败后需要显式重试。

```python
receipt = service.supervisor_dry_run(request_id="trial-1")
report = service.supervisor_preview(receipt["job_id"])
```

报告和模型输入中的 `event_window` 说明本次如何选取事件。

- `recent` 表示正式 Supervisor 已关闭且没有历史进度。优先保留最新的事件，再按时间正序呈现。已确认或待确认的回声、尚未接受或已拒绝的控制命令都不占名额。
- `pending` 表示正式 Supervisor 已开启或已有历史进度。按正式值班的顺序，从已提交的进度读取一批待处理输入。正在执行的班次有自己的快照，两者可能不同。

`event_count` 是快照中的事件总数，报告的 `events` 最多摘录末尾 5 条。`events_truncated` 表示采样触及行数或字节上限而省略了输入。每批行数取 100 和服务分页行数中的较小值。事件字节预算取 64 KiB 和单条存储记录字节上限的四分之一中的较小值。

完成后查看 `result.actions` 中的动作、理由或简报，以及取自当时快照的 `evidence` 和 `events` 摘录。`would_apply` 表示动作在预览结算时通过了协调检查，`stale` 表示复核未通过，例如授权已经变化。两者都不授予后续执行权限。若响应较大，服务可能省略摘录或结果。可用 `service.record("jobs", job_id, offset=..., limit=...)` 或 `service record SERVICE_ID jobs JOB_ID` 分页读取完整任务，包括冻结的输入和提案。

试运行会留下独立任务、检查点和用量记录。它不会执行提案、发送通知、消费正式事件或交班回执，也不会更改正式记忆或设置提议的 `next_check_at`。服务的其他工作和已开启的正式 Supervisor 会继续独立运行。

在项目根目录运行 `python -m unittest tests.services.test_supervisor_dry_run` 即可本地回放。测试用 Git 验证合并结果，通过脚本模拟模型回复，验证服务边界，无需访问在线模型或远端仓库。

## 健康与操作记录

```sh
homebrew-harness service ops SERVICE_ID health
homebrew-harness service ops SERVICE_ID list
homebrew-harness service ops SERVICE_ID show OPERATION_ID
homebrew-harness service ops SERVICE_ID read OPERATION_ID --offset 0 --limit 4000
```

健康区分存活、执行就绪、等待操作者和进展事实，提供 worker 错误、来源采集位置、工作/请求/动作计数、心跳时龄、磁盘空间，以及未确定交付或工作区同步。健康查询不调用模型。

沟通进度每组最多展示十条示例，内部巡检检查全部故障。对外的 `health` 查询返回总数 `issue_count` 和一页 `issues`，默认每页 20 条，最多 100 条。受响应字节上限影响，实际条数可能更少。`issues_truncated` 表示本页未包含所有故障。`summary_truncated` 为真时，部分示例和来源详情已省略。

沿 `next_cursor` 继续读取，直到它为 null。用首页的 `issues_version` 作为 `expected_version`，可检测翻页期间故障列表的变化。版本不匹配时从零开始重新读取。心跳时龄等摘要字段独立刷新。

```python
page = service.health()
version = page["issues_version"]
issues = list(page["issues"])
while page["next_cursor"] is not None:
    page = service.health(cursor=page["next_cursor"], expected_version=version)
    issues.extend(page["issues"])
```

命令行支持 `health --cursor N --limit 20 --expected-version VERSION`，使用上一页返回的游标和版本。

### 故障诊断

同一次故障在巡检确认恢复前保留 ID，复发时分配新 ID。重试次数和时间戳变化会更新记录版本，仍允许在途诊断提交。错误信息或候选版本等证据变化时，最近一次结论连同证据和任务引用移入 `previous_assessment`。旧证据对应的迟到结果标记为 `stale`。

自动诊断默认关闭。启用仓库维护和 `diagnose_incidents` 时，每版证据在记录故障的事务中派发一次诊断。对仍未恢复、尚无诊断且缺少派发回执的故障，巡检会补派。重启后可继续执行。维护任务重试期间，操作保持 `running`，由 `waiting_job_id` 指向该任务。最终结果更新同一操作，使用诊断结论前可通过 `result.state` 检查是否过期。诊断使用既有模型接入和 `service-incident-triage` Skill，模型文字不会授权恢复。

操作使用 queued、running、completed、blocked 状态和稳定 request_id。准备操作的完成可能只表示已产生独立审查任务，需要继续查询对应 job/audit。列表提供摘要，长计划通过分页记录读取。

失败提供简短原因，必要时通过 `error_info` 标明组件、阶段及已观察到的根因。交付动作区分准备、执行和查证失败；准备重试显示 `next_attempt`。详情继续使用原有 action、job 或 operation 记录。

`waiting_for_operator` 统计当前可操作的 Service 决定。`decisions.unavailable` 及其有界示例说明依据已变更或授权已到期的 pending 记录。来源健康条目提供短原因及已保存来源记录的引用。查询不会修改决定。

Service 快照中的 `runtime_failures` 保留组件故障、发生次数与恢复时间。成功阶段只解除自身的暂态故障。收尾状态保留资源归属、具体原因及重复次数，直到确认真实关闭。

## 停靠与恢复业务

```sh
homebrew-harness service ops SERVICE_ID park --request-id maintenance-1
homebrew-harness service ops SERVICE_ID resume --request-id resume-1
```

停靠停止新的业务执行，关闭来源/交付 worker，并暂停及收尾所属原生 Run，保留 HTTP 控制服务。draining 表示资源仍在结束；parked 确认本地写入边界。普通业务变更需要显式恢复后受理，查询和宿主运维仍可使用。

停靠和重启保留原生工作身份及待决定请求。恢复先检查运行版本、模型和 Skill 绑定，再重建业务 worker。任意 Python 扩展线程仍需合作式取消，未结束时继续保留归属。`stop` 则关闭控制服务及整个 Service。

## 保留、备份和恢复

```sh
homebrew-harness service ops SERVICE_ID retention-preview --request-id retention-1
homebrew-harness service ops SERVICE_ID retention-apply PLAN_OPERATION_ID --request-id prune-1
homebrew-harness service ops SERVICE_ID backup --request-id backup-1
homebrew-harness service ops SERVICE_ID verify-backup BACKUP_ID --request-id verify-1
homebrew-harness service ops SERVICE_ID restore-backup BACKUP_ID --request-id restore-1
```

未结束工作、适用决定、未读报告、外部结果未知和待工作区同步会保护相应会话与证据。关闭 Service 不解除这些引用。checkpoint 退休沿用“完成收尾超过 15 天，且不在最近 10 个会话中”的政策。旧的无引用候选可以释放重产物，工作、提交身份和确认交付事实仍可查询。

预览与执行绑定业务事实、保留根和文件版本；执行时重新检查并记录进度。宿主显式应用计划，模型不能选择任意目录进行删除。

备份集合包含控制库、所属执行库及必要附件的 SQLite 一致副本和完整 hash 清单，排除连接凭据、HTTP token/endpoint、锁和外部宿主文件。备份验证可以在业务运行时执行，创建和恢复则要求实际停靠并取得执行边界。

恢复保留当前运维回执和控制连接，通过 journal 记录跨工作区进度。首版恢复原目录关系，要求业务事实未变化；后来受理的新工作、输入或交付不会被旧备份覆盖。无法确认当前事实的灾难恢复和跨主机迁移由宿主结合完整备份进行明确调查。

## 周期审查与持续开发

```sh
homebrew-harness service ops SERVICE_ID audit --request-id review-1
homebrew-harness service ops SERVICE_ID audit --force --request-id full-review-1
```

审查固定工作快照及观察到的 Git HEAD，在独立模型上下文中复用 code-review，提交结构化发现。发现进入已有需求研判和授权流程，重复的未解决发现关联原工作。相同内容和范围复用已成功审查，force 可以显式重查。HEAD 未变化但工作内容发生变化时仍需新证据。

每轮普通开发使用独立审查分支，CI 修复继续使用本轮分支和变更请求。工作新版本重新捕获输入基线。CI 修复交付后，仅在其他写入者停止且原内容符合前置条件时把变更回写主工作区；发生冲突时保留新改动并在健康/工作状态中显示。

## 兼容版本升级

在 operations.upgrade_candidates 中登记候选 alias，包括外部 `workspace`、已安装 `package`、固定 `recipe` 和 `version`。验证源码使用项目的 src/homebrew_harness 布局，测试配方需要覆盖所有安装 Python 和 Skill 文件。准备时检查源码与安装包一致、测试证据新鲜；isolated 模式使用 ContainerBackend，候选测试不接收发布凭据。

```sh
homebrew-harness service ops SERVICE_ID upgrade-prepare candidate --request-id upgrade-1
homebrew-harness service ops SERVICE_ID upgrade-arm PLAN_ID --request-id authorize-1
homebrew-harness service stop SERVICE_ID
```

宿主安装或选择批准的版本，用该环境启动已保存的服务。允许接替的绑定必须与计划完全匹配，新实例保持停靠并进入 probation：

```sh
homebrew-harness service ops SERVICE_ID upgrade-confirm PLAN_ID --request-id confirm-1
homebrew-harness service ops SERVICE_ID resume --request-id resume-new-1
```

首版保留当前状态 schema 和执行配置合同；解释器及测试命令身份需要与已保存执行绑定兼容。版本及 Skill 绑定显式更新，安装和进程切换由宿主完成。service-upgrade-assessment Skill 在授权前解释证据和兼容边界。

未确认接替且业务事实未变化时，进程结束后可通过明确的宿主维护入口回滚：

```sh
homebrew-harness service ops SERVICE_ID upgrade-rollback PLAN_ID --request-id rollback-1 --cwd CONTROL_DIR
```

之后启动记录的旧安装版本，它仍保持停靠。已确认升级或产生新业务效果的情况需要新的恢复决定，保留已有 journal 和回执。

## Python 与演示

Service 视图提供 health、operations/operation/operation_record、quiesce/resume_operations、audit、diagnose、retention、backup/verify/restore、upgrade prepare/arm/confirm。AsyncHarness 提供对应可等待方法；离线回滚使用 `host.admin.service_upgrade_rollback` 和稳定 request_id。

```sh
python examples/service_operations_demo.py --output /tmp/harness-service-operations-demo
```

使用不存在的输出目录。场景扩展真实本地 Git/Run/CI 交付，验证第二轮审查开发、无变化跳过、持久讨论、HTTP 停靠、保留、备份验证/恢复及升级准备、授权和回滚。实际新版本进程的 probation、原生执行和回滚另有进程测试。确定性模型/平台服务不调用付费模型。

仓库审查在写入者活跃时保留排队意图，claim 后才开始执行时限；重复周期合并为一个待审查操作。测试清理使用独立、有界的尝试，资源未释放时保留租约与待收尾状态，后续尝试确认后才完成关闭。
