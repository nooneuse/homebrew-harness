# 社区讨论与外部 PR 审查

[English](COMMUNICATION.md) | **简体中文** · [Service](SERVICES.zh-CN.md)

可选沟通模块围绕 Issue 和变更请求进行多轮讨论，保存问题、事实、需求草案与审查发现，再独立授权和发布普通评论、线程回复或正式 review。它可以在开发前运行，无需 ChangeSet。

## 配置

在 repository_maintenance 的 ServiceSpec 中增加 communication。项目需已有 repository source，完整配置见[英文文档](COMMUNICATION.md#host-configuration)。projects 使用 provider/instance/project 和宿主环境变量引用；凭据与真实接入地址保存在两个工作区之外。remote 模式要求 owner-only 的独立 credentials_file，写凭据不进入模型或开发环境；local 只接受 synthetic 的本地协议服务。

普通讨论默认每半天轮询一次。`auto_intents` 默认为 `[]`，不预授权任何公开发言。可预授权配置项目内的 `acknowledge`、`clarify`、`followup`；`own_pr_reply` 允许在当前 Work 授权下对本 Service 已确认发布的 PR 发表普通评论或线程回复。加入 `review_feedback` 可预授权建议性反馈；对于 `submit_review`，仅允许自动发布 `COMMENT` 事件。`APPROVE` 和 `REQUEST_CHANGES` 即使启用独立审批审核也仍需操作者明确决定；项目路线承诺同样需要显式决定。提交审查不会合并或关闭 PR。

## 跟进自身 PR

Delivery 确认 PR 发布后立即建立跟踪。尚未完成 Work 的开放 PR 使用 poll_seconds 与 own_pr_poll_seconds 中较短的间隔，后者默认 120 秒；普通讨论保留原轮询周期。没有新的讨论输入或明确研判请求时，观察不会调用模型。

讨论模型可读取关联 Work、已接受范围、已发布 head 和修复状态，选择解释、具体澄清或提出 next_step="repair"，附带 repair={"plan":"修复计划","sources":["event_..."]}。修复保留需求、Work、分支和原 PR，沿用 Delivery 的 auto_ci_fix、修复次数策略及 Work 授权。真实的需求范围变化继续走需求接受流程。

尚未启动的修复遇到新反馈或候选变化时需要重新研判；Work 暂停或发布效果不确定时延后执行。新候选发布回执会唤醒讨论，让模型根据实际结果回应，不能把修复提案当作已发布事实。

Service 执行合并前检查未研判反馈、未解决问题／发现和待发送回复，并将合并授权绑定到已处理的反馈版本。开 PR 或开发 Run 结束都不表示 Work 完成；仍按配置的合并策略确认实际合入结果。

## 多轮讨论

`service_propose` 在缓存提案前，按本轮冻结的讨论记录做校验。选择 `develop` 需要包含工作描述、已配置的范围和验收条件的草案。省略草案可以沿用已有草案，提交替代草案时需要提供完整内容。回复讨论串只能引用本轮已经观察到的串。正式审查使用固定的 PR 快照和本轮提交的发现，省略发现列表时沿用原列表。

旧讨论缺少审查发现列表时，仍可正常评论。若要提交 `APPROVE`，需要在审查快照后明确提供 `findings`。空列表表示本次审查没有发现问题。覆盖范围和测试证据仍需满足原有要求。

校验错误会返回给能修正它的研判或起草阶段。复用缓存时重新检查已保存的结果，应用计划时再次核对发布条件。新评论、主动重新研判或审查快照更新使旧任务失效后，旧任务的失败仍可查，不会阻塞新一轮。新一轮也无需等待过期任务的重试间隔结束。

维护预算变更导致排队中的研判任务失效时，服务会在淘汰该任务时安排新一轮研判。即使恢复原预算，也不会复用已淘汰的任务。已暂停的讨论会保持暂停。

独立的 `service_propose` 通过校验后即完成对应推理阶段，不再追加模型确认回答。阶段准备结果保留输入、提示词、模型、Lead 投影和证据绑定，重启可复用仍有效的结果。普通源码变化回到模型重新判断，实际知识范围外的变化不会丢弃整轮 job；固定 PR 和 Git 候选继续绑定原版本。

冻结的 job 包含 `no_progress`，表示连续报告无进展的轮次数。这个计数供模型参考，运行时保留模型选择的下一步，不因固定次数强制交给操作者。

新回复推进讨论输入，不直接改变正式 Work 需求、Goal 或开发权限。没有新材料不调用模型，等待作者不占用开发 Run。问题、事实、草案、分歧和每轮结论持久保存；已授权发言进入发送队列，不等下一次半天巡检。

需求足够清晰且尚未获既有策略授权时，Service 会提出正式接受请求。接受后创建或更新 Work，通常仍需单独取得开发授权；启用 [`maintenance.grant_on_requirements_acceptance`](SERVICES.zh-CN.md#仓库维护p2) 后，接受即授予范围内的开发权限。替换活动工作的需求前，需要先让原 Run 收尾。模型可以把方向分歧或多轮无进展呈现给操作者，不按总轮数自动拒绝。

Lead 按谁掌握答案、谁有决定权选择 recipient=requester／maintainer。可以主动向参与者询问本人是否愿意贡献 PR 或测试，无需等其先提出；仓库事实自己查证，已有授权内的常规分工和文档位置由 agent 安排，实际尚未委托的方向、权限、凭据和资源决定才交维护者。

维护者问题处于 `open` 或 `needs_explanation` 时，即使同一轮还邀请了参与者贡献代码，也不能提交 `develop` 或 `repair`。研判模型会收到冲突的问题 ID，可以在本次尝试中修正提案。需要维护者决定时使用 `operator`，收件箱会预览具体问题。维护者回答后，模型重新研判，更新问题状态后可再次提出开发或修复。

这项检查也覆盖从上轮继承的问题和缓存的提案。服务启动时，仍待接受且存在冲突的旧需求会重新研判。尚未获准执行的 PR 修复如有同样的冲突，也会在执行前重新研判。已有授权保持有效。

贡献邀请是可选协作，不使已清晰需求退回不完整。开放的贡献问题可以和 develop 草案、验收条件同时提交，但不会接受需求或授予开发权限。意愿与预计时间是来源事实，沉默不是拒绝，模型决定等待或通过维护流程安排后续。已有对应开发权限才承诺 agent 实现。公开 question_ids 只能引用 Lead 已选择的开放 requester 问题，起草模型不能自行加问；必要维护者问题仍使用 operator。语义由模型判断，运行时只检查引用与授权合同。

Lead 可以提供简短 reply_brief，包含 scope、next_step 与可选 verification。起草阶段优先接收这个提要及开放的公开问题，不再自动收到完整验收清单；原研判仍保留完整需求、内部分析与来源，正式 Work 仍使用原完整草案。现有字段按读者分工：draft.text 描述供维护者确认的工作，reply_brief 选择参与者需要知道的关键范围与实际下一步；问题和贡献邀请只在 public_questions 中出现一次。提出 develop 候选表达模型建议，正式接受与交付表述由真实 Work 状态支持。没有提要的已保存研判沿用既有完整投影。

公开回复简要确认关键范围，区分准备性工作与功能里程碑，说明可行动的下一步，验证按实际环境与检查范围标注。内部人力、文档与资源决定留在维护通道；agent 的执行授权不阻止外部参与者自愿提交 PR。文案质量仍由模型判断，与权限批准分别处理。

正式接受会冻结完整草案、验收条件、排除项、来源引用和操作者澄清。Run 接收这些已接受条件及只读来源输入。方向问题与需求接受决定按讨论版本保持有效；公开发言许可单独计时，从批准时计算有效期。

发言计划固定对象、正文、intent 与讨论依据。新回答或代码更新可以使未发送计划及旧批准失效。平台确认发表和当前仍适用是不同事实；回执丢失的动作进入 unknown，显式 inspect 查证，不盲目重发。己方已确认发言会关联来源回流，避免自己回复自己。

Service 备份包含讨论记录、发布回执和已准备的 PR 快照。现有保留操作会保留这些沟通历史，不会退休审查快照或讨论记录。

## 发送恢复与健康检查

发送前刷新讨论遇到超时、临时网络故障或平台限流时，服务保留原消息和有效授权，按 2、4、8 秒逐步延长重试间隔，最长 60 秒。平台限流可能要求等待更久。重启后沿用已记录的重试时间。每次重试都会重新读取讨论并核实授权。讨论依据变化会使旧计划失效。即使仍在等待重试，授权到期也会触发新的审批请求。

操作员回答内部问题后，服务会开始新一轮研判，并清理该讨论中已失效的待办和未发送消息，包括等待重试的消息。替代回复需要单独授权。已完成的决策和结果不明的写入仍保留记录。

平台适配器在发送前还可能读取讨论串或查找已有回执。此时遇到临时故障，只有适配器能确认尚未尝试写入，服务才会自动重试。写入结果不明时需先查证。遇到权限错误或快照失效时，先处理原因。原消息仍适用时可调用 `service.request_communication_authority(action_id)` 重新申请授权，也可以另提修正后的计划。

同一仓库的 PR 正在轮询、获取快照或运行检查时，其他讨论中已获授权的回复可以独立发送。消息逐条发送，同一讨论的轮询、审查准备与发送按顺序执行。每次发送前仍会核实最新依据和授权，发送后记录结果。

如果发件线程异常退出，服务会立即请求取消正在运行的审查测试，确认清理完成后才释放执行租约。

每次开始派发，动作的 `attempts` 都会递增，即使随后在写入前读取失败也会保留这次计数。服务据此拒绝上一次尝试的迟到回执。核实消息是否已发布，请查看确认回执。重新排队或重新申请审批时会清空 `finished_at`，最终失败时会清除当前授权。

`service.health()["communication"]` 分别列出排队中 `queued`、自动重试中 `retrying`、等待参与者 `waiting_participant`、等待操作员 `waiting_operator` 和已阻塞 `blocked` 的事项。每组提供总数和最多 10 条带讨论 ID 的示例。同一讨论可以同时有轮询重试和待发消息。排队时长从任务入队、最近一次让出或消息获得授权时算起。让出后等待继续的任务归入 `queued`。上次推进时间记录模型报告有进展的研判或仍然适用的发送确认，旧记录可能没有该时间。

重试示例列出最近原因、发生次数和下次尝试时间。自动重试和等待参与者本身不会触发人工告警。遇到阻塞时，可在 `issues` 中查询对应的动作或任务 ID 和建议操作。待审批事项见 `service.requests()` 和收件箱，已过期的请求也可在收件箱查看。

## PR 审查

GitHub 为首个 provider，支持普通评论、reviews、行级评论和 head/base 观察。快照通过平台 API 读取固定 Git 对象，核验 blob 身份并生成只读 head/base 文件。模型只读该版本；基础文件通过 @base/path 读取。

coverage 保存缺失 diff、范围外、二进制、大文件和不支持模式。APPROVE 要求完整覆盖和没有未解决发现；require_tests_for_approval 可以额外要求当前固定测试证据。配置测试时使用宿主 TestRunner，远端第三方代码执行要求容器后端。没有 Docker 时仍可静态审查，明确保存未运行测试的事实。

同一代码版本的新解释可复用快照；新代码产生新依据，旧发现仍保留。作者声称修复或平台点 resolve 不独自证明缺陷解决，行级评论必须定位到固定 diff。

覆盖按每个变更的 head/base 两侧核算，包括删除和重命名。未修改的范围外文件作为可选上下文记录。快照按需保留读取与执行权限，使用前同时验证内容和权限位。准备结果只应用于仍有效的 operation 和讨论版本，晚结果不会重新打开已暂停的议题。

## 使用

Python 提供 service.discussions/discussion/discussion_events、control_discussion、plan_communication、communication/communication_actions、communication_record 和 inspect_communication。prepare_review 先返回持久 operation ID；记录通过分块查询回读。

```sh
homebrew-harness service discussion SERVICE_ID list
homebrew-harness service discussion SERVICE_ID show DISCUSSION_ID
homebrew-harness service discussion SERVICE_ID assess DISCUSSION_ID --request-id assess-1
homebrew-harness service discussion SERVICE_ID prepare-review DISCUSSION_ID --request-id review-1
homebrew-harness service communication SERVICE_ID list
homebrew-harness service communication SERVICE_ID inspect ACTION_ID --request-id inspect-1
```

Text UI 使用同样命令，省去前缀和 Service ID。discussion pause/reopen 控制议题；评论、线程和正规 review 的发布决定复用现有单项/分组审批。Skill 指导讨论与审查，版本、凭据、授权、回执、deadline 和恢复由运行时负责。

## 恢复和请求分页

平台明确拒绝时，动作进入 failed，可以创建修正计划；可能已发表的动作保持 unknown。只有当前版本的明确“已查证未执行”结论才能重新申请授权，查不到回执不会自动重发。公开讨论读取冻结议题与关联证据，内部对话和报告使用自己的任务合同。

`service.requests_page(limit=20)` 分页查询维护决定；`service.models()` 查看连接错误观察；历史错误不会阻止新请求。`service.recover_model(profile, revision=..., request_id=...)` 可清理当前错误观察，失败 job 另行重试。需要重新读取凭据时先重启服务。

```sh
homebrew-harness service requests SERVICE_ID --limit 20
homebrew-harness service models SERVICE_ID list
homebrew-harness service models SERVICE_ID recover PROFILE --revision FAULT_REVISION --request-id recover-1
homebrew-harness service communication SERVICE_ID inspect ACTION_ID --conclusion retry_not_executed --confirm-not-executed --revision ACTION_REVISION --request-id inspect-2
```

## 仓库知识、研判与可配置提示词

模型单次请求默认 request_seconds=500；maintenance.job_seconds 和 job_turns 默认均为 null，对应提醒为 1500 秒和 40 次调用。显式有限预算继续执行，研判与起草共用该 job 的选定时间窗口。这些设置与平台 HTTP 和审批配置分别管理，详见[运行预算](LIMITS.zh-CN.md)。

读取代码的 job 会获得有界 project_context，包含源码版本、入口声明、目录导航和文档摘录；可以用 service_read(kind="project_context") 获取并按需阅读相关代码。摘录是取证入口，不是完整功能或验收证明。

assessment_model 默认选择维护 Lead；与 model_profile 的绑定不同时，Lead 先确定事实、问题归属、范围和下一步，讨论模型只起草正文，不改变研判。相同绑定合并处理；外部 PR 仍使用 review_model。questions 的 recipient 为 requester/maintainer，缺省 requester。需求行为、环境、优先级向提出者澄清；架构、文档位置、实现归属和 CI 资源交维护者决定。公开 communication.question_ids 只能引用当前开放的 requester 问题。只剩内部问题时使用 operator，信息充分可以零提问。字段校验不能代替对自由正文的语义判断。

模型结合上下文理解新评论，包括「OK」这样的简短答复。模型可以判断问题已解决、仍需补充信息，或无需公开回复。提问者的待答问题预览仅用于理解回复。省略 `questions` 会保留原列表，提交该字段则会替换整张列表。更新前应通过 `service_read(kind="discussions", identity=job.target)` 读取完整的冻结讨论记录，保留问题 ID、来源、维护者问题和已解决的问题。

同一任务重试时，如果输入、源码证据、政策、提示词和模型版本仍然匹配，可以复用已保存的研判。从检查点恢复时，仓库概览有变化就会提供最新概览，已用作证据的文件有变化也会列出，供模型按需重读。各阶段共享任务时限，保留每阶段轮次上限。开发和发布仍需各自的授权。

内置 guidance 位于 services/prompts/discussion-assessment.md 和 discussion-draft.md。communication.prompt_files 可以通过 assessment/draft 两个键选择仓库与控制目录外的绝对 UTF-8 文件路径，无需修改 Python。文件不能是 symlink，每个文件最多 16 KiB、8,000 字符。新 job 读取新快照；已有 job 及其重试始终使用原快照。对当前议题应用新文字，使用现有 discussion assess 控制产生新的研判；更换文件路径仍走配置替换流程。模板不能改变工具、结果校验或权限边界。

模型思考强度仍通过模型目录 options 配置，可为研判单独选择高强度 profile，不必将所有回复调到最高强度。


确认需求时，公开指导概括工作流和相对原请求的实质差异；未变化的详细能力清单保留在工作草案中，列表用于说明实际范围调整或决定。源码发现通过其影响表达，贡献邀请适当使用已明确的目标。

起草输入中的 `work_status` 来自真实 Work 与授权记录。提出 develop 候选不表示已安排或授权开发；公开正文用日常语言说明实际进度，完整验收草案保持。日常回复通常建议 100–160 词，实质性说明可以更长，这不是硬性字数限制。
