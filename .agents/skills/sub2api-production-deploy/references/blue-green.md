# 蓝绿发布与断线恢复

## 选择入口

以下命令都以 `python .agents/skills/sub2api-production-deploy/scripts/release.py` 开头。生产动作仍需获得授权。应用发布在项目主树以已验证、已推送的完整 HEAD 和登记 profile 执行一次。自动发布与显式蓝绿都使用签名的 `blue-green` 模式，`deploy-downtime` 单独授权和执行。禁止因蓝绿门禁失败自动重试成停机。

| 命令 | 使用条件 |
| --- | --- |
| `deploy-auto` | 自动检查蓝绿资格。任何证据不足都暂停。 |
| `deploy-blue-green` | 显式选择蓝绿，仍须通过全部门禁。 |
| `deploy-downtime` | 已单独批准停机窗口，或首次需要引导旧应用。 |
| `follow <release_id>` | 查看原 runner 进度，无需重新启动部署。 |
| `reconcile-inspect <release_id>` | 查看本地和远端状态，先查清原 runner、锁和 Gate 的归属。 |
| `resume-blue-green <release_id> --action continue` | 确认原执行已停止后，按同一 Gate 和远端意图、回执继续。 |
| `resume-blue-green <release_id> --action rollback` | 在兼容性已证明且仍可安全回退时，回切并排空候选，完成恢复对账。 |
| `deploy-blue-green --reissue-from <旧 release_id>` | 兼容扩展已部分提交、旧 Gate 已到期且尚未启动候选时，申请同一提交和 profile 的新签名。 |
| `finalize-consumed <release_id>` | 复核 Gate 消费和生产结果，续办停机清理、监控、postdoctor 或最终收据。 |
| `verify-result <release_id>` | 核验签名、备份、迁移、版本、观察、排空与最终结果。 |

## 首次升级

`active-app` 保存 `container`、`port`、`image_id`、`release_id`、`instance_id`。旧三字段记录仅在已消费 Gate 的可信签名、镜像、容器运行版本和提交、共享目录 marker、内部探针与真实 Nginx 上游一致时原子补齐。缺少证据时 `blue_green_ready=false`。296 缺内部探针时先申请停机引导至 297，完成该次独立验真后再选用不同候选镜像发布。禁止将首次引导伪装成已完成蓝绿演练。

297 没有新增 SQL。仅允许无迁移或已逐条登记且通过并存读写和回退演练的兼容扩展。新蓝绿最少走 specialized，达到 Full DR 条件仍执行 Full DR，历史签名按原合同验真。重签的完整步骤必须恰好由 `completed_prefix` 和 `pending` 组成。同次重试须持有本次签名、原迁移意图和同一基线，由迁移器在数据库锁内核实已完成前缀。禁止重放未知 SQL、删迁移账本或用快照覆盖切流后的业务写入。

297 起先经授权预装并加载版本看门狗的 service 和 timer。首次停机引导在核实 Gate 消费后先验证服务、启用并复核 timer，再运行 postdoctor。失败保留已消费状态，修复后执行 `finalize-consumed`。签名清单中的 `launch_mode` 与 `vm_lifecycle_mode` 区分前台手工 VM 和 worker 管理方式。非托管续办不操作 VM 电源，托管缺少原租约或生命周期证据时暂停。禁止用新配置推断旧任务类型或再次切流。

### 普通计费写者交接

#### 296 首次停机接管到 298 的数据库期初

只有在已明确接受旧账期无法独立核实、旧镜像与已签名的 296 备份同源、目标为 298 且 Gate 和实际迁移计划均为空时，才可显式选择本节路径。默认流程继续按下节执行。账务历史保持 `historical_quota=unproven`，不补扣、不回填、不修改余额。数据库快照无法证明未入库的请求、异步漏刷、跨期重置、迟到补偿或冲正，以及历史理论应有余额。

1. 在受控隔离环境恢复经校验的 296 发布包，核对签名恢复证据、原密文及外部摘要。对恢复库运行以下命令。工具与 `billing_snapshot.py` 同目录，原件及恢复证据字段由 `billing_history.py` 固定。可另行核对已解密恢复的 daily，第二条命令仅在有两份真实报告时使用。只有发布包时，直接使用第一份报告，严禁把未解密的备份计入覆盖。

   ```text
   python3 -I -S -B billing_history.py capture --ciphertext <原密文> --ciphertext-sha256 <SHA256> --restore-evidence <隔离恢复记录> --container <隔离容器> --user sub2api --database <隔离库> --output release-report.json
   python3 -I -S -B billing_history.py merge --output billing-history-report.json release-report.json daily-report.json
   ```

   采集器固定使用 `sub2api` 角色，在隔离库的 `REPEATABLE READ READ ONLY` 事务中读取数据。隔离容器名以 `sub2api-history-` 开头，库名以 `sub2api_history_` 开头，各自追加 12 位小写十六进制字符。

2. 操作方通过可信渠道传递报告并独立核对原文件摘要。控制端执行 `release.py deploy-downtime --billing-database-baseline <报告路径>`。报告上限 40 KiB，仅含聚合和摘要，签名清单绑定原字节 SHA256、来源提交及本轮目标。不得向其他模式传入该参数。在线完整备份异地晋升和本地恢复点复核通过后，再采集预核快照。在线备份仍可能早于最后一笔提交，禁止用它覆盖交接期间的业务写入。
3. 只读一致事务逐行采集用户余额与冻结额、密钥、账号、订阅和平台额度。每份历史报告按原 ID 范围核对至多 2048 条用量及对应冷热去重，历史状态按身份摘要、可变字段和金额差额核对。预核到停写按当前尾部 2048 条窗口的重叠及请求身份验证增量。窗口失去重叠、无法复算或意外变动时阻断。覆盖范围和来源保存在本轮证据中。
4. 旧写者正常退出且无写者后，在原 120 秒窗口内核对可见增量，按停写实存值取期初。检查未刷或已领取额度、未清洁退出标记、连接和预备事务。正反交接前后均重采并逐项核对，校验卷、Redis、实例和摘要。核账原件仅留在 root 私有目录，按本轮备份 recipient 加密归档到 `/opt/sub2api/releases/<release_id>/billing-<阶段>/records.age`，同目录保留 `receipt.json`。转入受控保管时核对密文摘要，发布目录中的副本不表示已异地晋升。
5. 失联先用 `reconcile-inspect` 核实当前现场。未写正向交接意图时，先运行 `reconcile <release_id> --mode recover` 生成恢复请求，缺审批时保持停写。迁移未提交时独立核对 `billing-return-only` 的原件摘要，即使未开窗或审核文件半写亦可仅恢复原写者。空计划已经提交时须复验原准时批准的 `billing-reconciliation` 及期初。核账人确认后按下文 `--billing-reconciliation-sha256` 命令显式恢复。发现脏数据、异常退出或代次不明继续阻断。已写正向意图时按原凭据走逆向交接，先校验已完成状态，禁止通过恢复重启正向迁移。

   若已写入 `billing-start-intent`，但无法取得本轮候选结算回执，即使 Compose 看似尚未启动，也须保留当前数据库、数据卷和原件，保持停写并人工核实。禁止删除意图标记或据此认定候选从未启动。

#### 默认独立逐笔核账

首次从普通计费模式停机升级前，安排授权核账人准备历史额度、延迟写入和余额原件。旧版本即使带后台激活文件也须核账。已受管的 297 及以上版本通过内部探针 `billing_managed=true` 和结算核验后继续受管。切换期间主控停止入口、禁用旧容器自动重启、核对正常退出代次并确认无应用写者。仅凭 Redis 脏键为空无法证明历史写入完整。

**停写前准备。** 先确认实际留存的独立逐笔原件能覆盖从上次可信账期到停写的全部请求。按 `api_key_id` 和 `request_id` 对照独立结算流水、`usage_billing_dedup` 与归档 `usage_billing_dedup_archive`，逐笔核对平台、用户、计费金额、额度与余额变动，包括跨账期重置、补偿和冲正。`usage_billing_repo.go` 的去重表仅记录请求身份和指纹。`gateway_usage_billing.go` 的普通额度路径可以在 `repo.Apply` 提交后才更新缓存和异步额度。仅凭 `usage_logs`、去重表、当前余额、Redis 或本地日志无法证明历史完整。发布器没有独立流水导出能力。没有可信外部原件、覆盖有缺口或无法复算时，停止引导，不得用汇总值、空记录或 VM 合成数据代替。

在原发布目录 `/opt/sub2api/backups/release-state/<release_id>/` 已生成且在线备份完成前，授权核账人按顺序原子放入下列两份文件。所有核账文件均须为 root 所有、组为 root、权限 0600、单链接的非空常规文件。原件另存到授权的加密归档，主控最终会清理明文。未及时准备时，本轮在关闭入口前退出。

1. `billing-history` 保存截至预核水位的独立逐笔原件与核对结果。
2. `billing-precheck.json` 保存单个对象，`schema=1`、`release_id`、`old_image_id` 对应本轮旧镜像，`source_id` 为可追溯的独立原件来源，`through` 为可复查的最后流水号或快照水位，`history_sha256` 为原件小写 SHA256，`historical_quota="verified"`、`unresolved=0`、`reviewer` 为实际核账人。来源、水位、核账人均为非空字符串。主控在停写前固定预核摘要。

**停写后核清。** 主控在禁用自动重启前记录 `billing-review-required`。旧进程退出后读取 `billing-request`，四行依次为发布 ID、旧容器 `ID IMAGE StartedAt`、停机回执 `ID StartedAt FinishedAt exited 0`、候选镜像 ID。核对从预核水位到最后一笔提交的全部增量，连同预核区间回查迟到、重放、无日志和漏写的请求，核清待刷、已领取和已过期的额度。确认证据覆盖原进程正常退出及无写者的时点后，按顺序在同目录原子发布三份文件。审核和凭据的修改时间须晚于请求。

1. `billing-ledger` 保存非空核账原件。以独立结算记录为准，逐笔核对已结算请求、历史额度、延迟写入与余额，覆盖未创建本地日志、未送达 Redis、没有脏键记录或过期后回填的请求。缺少独立原件，或发现普通计费未清洁退出标记、未结清记录时，保持停写并人工核账。主控核实文件归属、格式、摘要和本轮身份，实际逐笔核验由授权核账人完成。
2. `billing-audit.json` 包含单个对象，`schema=1`、`release_id` 等于请求首行、`stopped` 等于第三行、`precheck_sha256` 为 `billing-precheck.json` 的小写 SHA256、`final_delta="verified"`、`historical_quota="verified"`、`deferred_writes="settled"`、`balance="verified"`、`unresolved=0`、`ledger_sha256` 为原件小写 SHA256，`reviewer` 为实际核账人。
3. `billing-reconciliation` 保留请求四行原字节，末尾追加审核文件的小写 SHA256 和一个 LF。另行安全留存原件，发布状态中的明文会清理。

`billing-window` 固定本轮请求的开始与截止时间。自动流程只轮询一次，须在 120 秒截止前完成校验。到点、超时、失联、未核清或审核失败后，不自动恢复普通写者，不接受迟到凭据重新启动迁移。已按时批准的原件在交接前后按原摘要复核。人工核账可继续，不受这 120 秒限制。

旧写者已退出且尚无正向交接意图时，恢复流程会固定 `billing-restore-required`。即使第一次失联早于核账请求，此后也只允许显式恢复旧槽。恢复前复查 PostgreSQL 客户端与预备事务、Redis 客户端和原数据卷。仍有额外连接、未清事务、`.sub2api-ordinary-quota-active`、`.sub2api-settlements/.legacy-quota` 或 `.quota-*` 时继续停写，保留证据人工核清。

**人工核清后恢复旧槽。** 先执行 `reconcile-inspect <release_id>`。确认原执行器退出、旧进程仍是原停止代次、Nginx 停止且无写者。若停止回执后中断且没有 `billing-request`，在确认普通写者已停止和原 claim 仍匹配后执行 `reconcile <release_id> --mode recover`。缺审批时该命令只会留下核账请求并报阻断。无法证明旧进程已正常退出时保留现场。核清后复验五份原件，在原目录用 `sha256sum billing-reconciliation` 获取凭据本身的摘要。经授权执行以下命令，摘要由审核人独立核实。

```text
python .agents/skills/sub2api-production-deploy/scripts/release.py reconcile <release_id> --mode recover --billing-reconciliation-sha256 <64位小写摘要>
```

该命令只恢复原普通槽，要求原签名助手一致、尚未迁移或已证明空计划、未对外接流、未开始正向计费交接。空计划已提交时还须匹配原准时批准的摘要。恢复途中断连先重新检查，仍待恢复时重用同一摘要。若已恢复且只差清理或认领回执，使用普通 `reconcile <release_id> --mode recover` 复核收尾。禁止手改停写标记或跳过核账直接启动。重新升级须另行发起授权发布。

发现未知写入、卷内 `.sub2api-settlements/.legacy-quota`、脏键或正在刷库的额度时暂停，核账后再处置，禁止伪造空回执或删除未结清记录。切换命令在原数据卷和 Redis 上绑定同一凭据摘要与 `<release_id>-active`，确认清理计费缓存后才允许启动。空计划回退先停止候选，再核对本轮零待办回执并反向交接，最后恢复旧容器及原重启策略。只有无候选启动意图、无候选容器、原进程仍为同一停止代次且无写者时才允许声明候选从未启动，应用还须确认无本轮账本和锁。任一步无法验证时保持停写并对账。

## 观察与收尾

上传前检查峰值，启动前和中断续跑复测 CPU、内存、连接、文件描述符、端口、空间和 inode。在线备份须验证 PostgreSQL 导出快照、Redis RDB、文件副本、异地晋升和本地恢复点，跨存储未冻结写入。旧槽和候选共享可写 `/app/data`。候选使用 verify-only 启动，180 秒内每隔 2 秒连续三次通过就绪、实例、后台未激活和首页静态资源检查。切流记录意图，原子替换上游，经 `nginx -t` 和重载后检查直连与中继实际实例。

观察至少 120 秒。连续两个 30 秒窗口各有至少 50 次请求，应用 5xx 比率同时超过 2% 和此前 600 秒基线 1 个百分点，或连续三次就绪失败时，尝试兼容回切。基线样本不足时不能宣称应用错误率改善。流量已切到候选期间，后台仍由旧进程独占。旧代理连接清空后才通知应用排空，每隔 5 秒连续三次确认 HTTP、SSE、WebSocket、结算各分项及网络均清零，绑定容器 ID、启动代次和持久回执。3600 秒未排空即保留现场对账，禁止强杀。反向回切同样排空候选。旧槽安全退出后才转移共享 marker，原候选原地晋升，容器名和实例后缀保持 `-candidate` 语义，不二次重建。

## 恢复边界

297 的停机与蓝绿入口在启动前都以只读方式预挂 `/run/sub2api-rollback`。兼容扩展前，主控在宿主机同目录原子发布 `active`，绑定签名三件、实例及镜像。原实例重启只读验证数据库基线和连续扩展前缀。`active/progress` 为已确认的步骤数下界，仅可单调推进，正式完成后须等于全部步骤数。到期凭据仅供只读验签，到期时刻起禁止写迁移。

过期重签先确认旧 runner 已退出，核实本地和远端锁归属、旧签名及连续提交前缀。原目录的 `successor.json` 和新目录的 `reissue.json` 绑定唯一后继、原 Gate 摘要与原候选镜像。授权前和归档前都须核对原 `eligible` 记录中的旧容器和启动代次。中途重启会暂停交接，须人工重新验明资格，不得改写原代次。归档旧 claim 后，后继使用自己的发布目录重新检查资格，复用原候选包，凭获授权的新签名执行剩余步骤。同次续办仍须原摘要。中断后先对照两份记录、挂载内授权、接管回执和数据库进度，禁止另起无关 ID。首版只支持一次跨 ID 重签，再次过期或前缀不符时人工对账。

先检查原 runner 是否仍在运行。远端意图存在且缺少完成回执时先核实现状，不得把断线作为成功或失败证据。回切前核对旧槽镜像和启动代次。已确认正常排空并停止的旧容器可在晋升前按原容器 ID 重启，保留原只读挂载、已签名的正向 Gate 和固定可信公钥。应用代次异常、未确认停止、证据损坏、后台交接已开始或任一路身份不明时保留 claim 和恢复点，转人工对账。已消费 Gate 只允许核验及收尾。

297 停机在 `downtime_consume_ready` 后失联，先执行 `finalize-consumed <release_id>`。该入口要求原进程已退出、签名和阶段顺序一致、远端已消费且无新 claim。它复测双路实例、活动槽、原件清单和备份，在锁内仅续办已签名的清理脚本，随后核实加密恢复点和明文清理结果。已有 `plaintext-cleaned` 时复核文件集合与校验和，不刷新时间。若删除中断且既无完整入口事务又无清理回执，保留现场人工对账。全程不再次消费、切流或迁移。

原托管 worker 为 `blocked_reconciliation` 且退出码为 1 时，只允许 `consumed_cleanup_requires_reconciliation` 或 `gate_consumption_status_unknown` 的完整历史进入消费验真。原机由本轮启动时使用 `finalize-consumed <release_id>`，原机此前已运行时使用 `finalize-consumed <release_id> --preserve-running-vm`。原租约与共享 owner 须一致且为 `retained/retained_failure`。未找到真实 `.consumed` 原件、仍有活动 claim、双路验真失败或原租约不符，均不释放租约、不签发独立成功收据。

托管停机原进程硬退出并留下 `running` 时，原租约与共享 owner 必须相同，且状态为 `active/pending` 或 `retained/retained_failure`。须验证原启动代次。原先已运行的 VM 需显式加 `--preserve-running-vm`。若租约已释放而终态回执缺失，停机和蓝绿都只接受已完成的生产记录，并复核原机已关机或原代次仍运行。蓝绿 `resume-blue-green <release_id> --action continue` 在此情形只做独立验真。共享 owner 已变化、停机状态不明或丢失原租约时立即暂停。独立收据保留原 runner、Gate、生产记录和生命周期文件，不补造原终态回执。

发布目录中的 `release-report.json` 汇总实测阶段、基线、观察时间、双路版本、备份、后台及正反向排空。缺失数据保留未知。VM 演练、生产切流、最终验真、持续看门狗和外部流量体验要分别报告。
