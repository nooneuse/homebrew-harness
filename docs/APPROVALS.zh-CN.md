# 自动审批审核

当前预算默认值与迁移见[运行预算](LIMITS.zh-CN.md)。

[English](APPROVALS.md) | **简体中文** · [README](../README.zh-CN.md)

工具权限先判断为 `allow`、`deny` 或 `ask`。默认审批模式为 `manual`。可选的 `auto_review` 使用独立模型上下文，将每个 `ask` 请求与原始任务、已接受修订及宿主政策比对。规则直接允许或拒绝的调用不会额外发起审核。

依据充分的动作自动批准，明确超出授权范围的动作自动拒绝，拿不准的请求交给部署者。审核器可读取有限的项目证据。决定保留原始参数，继续经过已有审批提交和执行校验。

## 配置

在默认交互入口或 Service 使用的外部宿主配置中加入：

```json
{
  "approval_review": {"mode": "auto_review", "model_source": "lead"}
}
```

```sh
homebrew-harness --host-config ~/.config/homebrew-harness/host.json
homebrew-harness session --approval-review '{"mode":"auto_review"}'
homebrew-harness run --approval-review '{"mode":"auto_review"}' start --spec run.json
```

Run 规格接受同一个 `approval_review` 对象；非空 Run 配置优先于宿主配置。

| 配置 | 默认值 | 含义 |
| --- | --- | --- |
| `mode` | `manual` | `manual` 或 `auto_review` |
| `model_source` | `lead` | 当前 Lead、实际 `requester` 或宿主指定 `profile` |
| `model_profile` | 未设置 | `profile` 来源必须提供的模型目录别名 |
| `requester_fallback` | 未设置 | 缺少可信请求者绑定时显式回退 `lead` |
| `kinds` | `["tool", "test_grant"]` | 委托审核器处理的审批种类 |
| `timeout_seconds` | `null` | 显式审核总期限；默认仅在 500 秒后提醒 |
| `max_turns` | `null` | 显式调用预算；默认仅在 6 次调用后提醒 |

所有来源都使用独立上下文，并通过 ModelGateway 使用完整模型绑定，包括协议、参数、输出额度和上下文窗口。调用次数和用量进入已有观察记录。`requester` 在可用时捕获实际 subagent／teammate 的绑定。缺少可信来源时默认转人工，宿主可明确设置 `requester_fallback: "lead"`。模型连接失败同样转人工。

专用审核模型配置为 `model_source: "profile"`、`model_profile: "safety"`。`safety` 需在外部模型目录中定义，连接凭据仍由宿主环境提供，参见[模型接入](MODELS.zh-CN.md)。

审核器通过 `read_review_file(path, offset=0, limit=10000)` 读取 UTF-8 文件，偏移以 Unicode 字符计数。返回结果描述文件版本、已读范围与下一页偏移。路径缺失和普通查询错误作为结构化工具反馈，由模型决定证据是否相关、是否继续读取；证据变更回到当前对话重新判断。不同内容和单文件读取窗口默认分别为 16 MiB、8 MiB；文件和页数默认无硬限，均可通过 runtime_limits 调整。

最终结果包含 `decision` 和 `reason`，`risk` 可选，不再单独返回 `authorization` 决定。供应商明确拒答时立即转交人工。连续三次输出无效也会转交人工，成功读取或检索证据会重置纠错计数。瞬态模型服务错误在同一截止和调用轮次内最多连续尝试三次，历史失败不会禁用后续模型请求。

上次审核中断、原请求仍待处理且没有活跃审核者时，会向模型说明中断并重新审核。已提交决定和提交确认未知的记录继续保留。失败尝试不会在每次 Service 轮询时无限重启。显式重试一个待处理的 Service 请求而不批准它：

```python
service.retry_approval_review(request, request_id="review-retry-1")
```

CLI 和 Text UI 提供相同重试入口：

```sh
homebrew-harness service review-retry SERVICE_ID REQUEST_ID REVISION --retry-id retry-1
```


原请求的参数、政策、执行归属及动作绑定继续有效。文件是否读完是供模型判断的信息，不要求所有查阅文件都完整读取。

最终结果可用 `evidence_paths` 选择决定所依赖的已观察路径，空列表表示不需要文件证据。即时工具执行前复核这些证据与实际请求绑定，不把无关工作区变化当成审批失败。

## 运行方式

Session 审核包含原始约束、输入版本、执行角色、工作区和工具的宿主信息。不确定时回到审批 broker。无 broker 的一次性调用保留终端提示；非交互调用返回 `approval_required`。Session broker 请求受当前轮次和 deadline 约束。

Run 在持久请求受理后审核。工具请求批准后仍需 `execute_approved`，原操作受理时只消费一次。成员测试续期保留任务范围和注册次数／时间上限。Attention 问题及成员与 Lead 的边界保留原有语义。

Service 异步审核业务请求，其原生 Run 自行审核工具请求。启用 `approval_review.mode: auto_review` 后，需在 `approval_review.kinds` 中显式选择要委托的业务种类：`work_authority`、`delivery_authority`、`communication_authority`、`discussion_requirements`（接受需求）或 `ci_repair`（范围内的修复）。审核器读取固定提案、发布计划或消息及当前政策。Service 业务请求没有模型请求者绑定，使用 `requester` 时需要显式回退到 Lead 或转人工审核。

超出已配置硬上限的 CI 修复（`repair_attempts.extra_required=true`）仍需操作者明确批准一次额外尝试。即使委托了 `communication_authority`，PR 的 `APPROVE` 和 `REQUEST_CHANGES` 审查仍需操作者显式决定。平台 PR 审查与合并权限仍取决于所配置的账户和项目政策。

人工兜底使用原有终端、HTTP/Text UI 和 Python API。Run、Service 的持久请求可跨 worker 重启继续等待。

## Python API 与记录

```python
from homebrew_harness import Harness, HostConfig

config = HostConfig.from_files(
    approval_review={"mode": "auto_review", "model_source": "lead"},
)
with Harness(workdir="project", config=config) as harness:
    session = harness.sessions.open()
    turn = session.submit("Run the registered checks and report the result")
    report = turn.wait(60)
    pending = turn.requests()
```

调用方可通过 `harness.requests` 回答剩余请求，决定绑定精确引用和版本。参见[Python API](PYTHON_API.zh-CN.md)。

运行时将审核模型绑定、请求与上下文版本、结论、简短理由和证据引用保存在 `approval_reviews`。请求改变或人工先决定时，自动审核作废。被中断的审核及提交确认未知的记录不会自动重复调用或发布，原审批记录仍是执行依据。Session 审核记录随 checkpoint 一起退休和恢复。

审核尝试触及边界时，记录会保留 `error_info`，展示生效的截止时间或文件／页数／内容限额。原因描述具体执行边界；普通文件查询错误仍作为工具反馈交给审核模型。


## 证据导航与读取观察

`find_review_files(pattern="**/*", cursor=0, limit=50)` 查找可见文件；`search_review_text(text, pattern="**/*", cursor=0, limit=50)` 返回每个文件的首个匹配行。结果提供续查游标或缩小查询范围的原因。每次导航最多访问 10,000 个条目；字面搜索共享 8 MiB 内容余量，单文件上限为 2 MiB。导航与文件读取共用原页数限制。搜索命中和旧路径版本仅用于导航，相关内容通过读取工具取得后才可选择为判断证据。

Service 审核提供先前观察的路径与版本小目录。有固定 PR 快照时使用该快照，交付审核使用候选工作区。模型自行判断证据是否相关，宿主查证最终选中的当前版本。

审核模型收到剩余轮次和已观察路径，可以继续读取或提交判断。记录中的有界 `observations` 保留成功与失败查询的路径、范围、版本和结果码；即使审核中断也保留 `observed_evidence`。这些观察与最终 verdict 的 `evidence` 分开，不能授权执行。
