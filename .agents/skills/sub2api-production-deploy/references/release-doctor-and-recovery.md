# 发布预检与状态恢复

## 目录

- [标准入口](#标准入口)
- [VM 电源与 cleanup 恢复](#vm-电源与-cleanup-恢复)
- [迁移状态与重复 Gate](#迁移状态与重复-gate)
- [长时间无输出诊断](#长时间无输出诊断)
- [流式能力不在发布门禁内](#流式能力不在发布门禁内)
- [公开后的 Reconciliation](#公开后的-reconciliation)
- [故障预检表](#故障预检表)
- [Signer 身份一致性门禁](#signer-身份一致性门禁)
- [Committed-State 恢复决策](#committed-state-恢复决策)
- [分节点验收](#分节点验收)
- [VM 白名单清理](#vm-白名单清理)
- [生产空间清理](#生产空间清理)

## 标准入口

### 备份密钥由执行器自动准备

已授权的发布或演练需要新的备份解密 identity 时，执行器按 [备份密钥自动准备](backup-and-restore.md#备份密钥自动准备) 自行复用或生成并安全持久保管，不再向用户索取私钥、询问是否生成或要求指定路径。原停机回退使用已校验的临时明文恢复包；真实加密灾备验证使用与新 identity 匹配的新建备份。新 key 无法解密旧密文，旧资产及旧证据必须保留，历史恢复能力缺口如实报告。此规则不授权更换 Gate/DR 签名信任根，不代替真实演练、独立审阅或签名验真；执行链缺失时继续补齐并验证，不以生成 key 冒充门禁通过。

### Nginx ingress policy 模式

普通 doctor 和 post-deploy doctor 对生产 ingress 使用严格模式：受管站点必须在每个 `sub2api_release_backend` proxy 前加载 `/etc/nginx/snippets/sub2api-release-ingress.conf`，并由 `nginx -T` 证明请求缓冲开启、响应缓冲关闭及专用 upstream 日志实际生效。为了避免在签名 Gate 和恢复点之前修改生产，`deploy` 与 `vm-validate` 的 pre-Gate 生产节点 快照使用宽松模式；旧配置健康时返回 `nginx_ingress_policy=needs_update`，而不是提前写入 Nginx。

ingress 事务在 release state 中保存目标文件、历史 stale backup 和 checksum。Gate 消费前失败时优先恢复该事务；回滚失败写入 root-only `rollback-failure` 证据并进入 reconciliation。该失败不能阻止停机模式的协调恢复，也不能阻止已公开 candidate 的路由回退。

runner 崩溃或 SSH 回包不确定时，必须先读取并校验 ingress transaction，再决定是否能清理 claim：

| `ingress_transaction` | 含义 | reconciliation 处理 |
| --- | --- | --- |
| `applied` | 新 ingress 已应用，尚无已验证的回滚完成证据 | 禁止 claim-only 自动恢复。复核并回滚 ingress 事务后才可恢复旧应用 |
| `rolled_back` | 目标文件集合、checksum 和 `rollback-complete` 均通过校验 | 可作为切换前回滚状态，仍须满足其余 claim-only 条件 |
| `rollback_failed` | 回滚动作失败，存在 root-only `rollback-failure` | 始终为 blocker，禁止清理 transaction 或伪造恢复完成 |
| `recovery_restored` | 协调恢复已验证并写入恢复 marker | 可作为已恢复状态继续收口，仍须完成健康、claim 和 backup 验收 |
| `unsafe` | symlink、缺少 checksum、文件集合不一致或校验失败 | fail-closed，禁止自动恢复和清理，必须人工核验 |

只有 `rolled_back` 或 `recovery_restored` 能进入切换前清理分支；`applied`、
`rollback_failed` 和 `unsafe` 不得因 runner 已退出、旧容器健康或 Nginx active 就被解释为
“未发生变更”。

蓝绿发布的权威运行态不是固定容器名，而是受管 active-slot 状态中的唯一 `container`、`port` 与 `image_id`。doctor 必须验证该容器健康、镜像 ID 与容器一致，并确认受管 ingress 指向同一 slot。后续发布不得退回固定名称判断。

对已提供 profile 的 生产节点 应用发布，固定使用：

```text
python .agents/skills/sub2api-production-deploy/scripts/release.py bootstrap-production --profile <profile>
python .agents/skills/sub2api-production-deploy/scripts/release.py deploy-start --profile <profile> --commit <40位完整SHA> --mode blue-green|downtime
python .agents/skills/sub2api-production-deploy/scripts/release.py status <release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py wait <release_id> --timeout 900
python .agents/skills/sub2api-production-deploy/scripts/release.py verify-result <release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py doctor --profile <profile> --commit <40位完整SHA>
```

`verify-result` 只接受候选成功上线的 `verified` 终态。断线先用 `resume <release_id>` 观察原进程。进程已退出时先 `reconcile-inspect`，符合 `downtime_resume_old` 或 `downtime_finish_old` 时使用 `rollback <release_id>` 恢复旧应用或完成收口。普通 rollback 和 resume 不恢复备份。

仅当确认现库无法修复、未尝试重新开放、已接受快照到排空停写间的写入损失并获独立授权，才可执行下面的停机灾备命令。`--unrecoverable-release` 必须复述同一个 release ID。原签名 Gate、helper 授权、checkpoint、VM 租约及独立验真照旧。

```text
python .agents/skills/sub2api-production-deploy/scripts/release.py reconcile-inspect <release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py reconcile <release_id> --mode coordinated-recover --unrecoverable-release <release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py status <release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py wait <release_id> --timeout 900
python .agents/skills/sub2api-production-deploy/scripts/release.py verify-recovery-result <release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py doctor --profile <profile> --commit <40位完整SHA>
```

`verify-recovery-result` 是恢复专用稳定合同：它必须核对恢复点绑定的旧 image、PostgreSQL/Redis 恢复证据、Compose 渲染、应用和 Nginx 健康、backup units、active claim 已清除、`.recovered`/明文清理 marker、ingress transaction 收口及 post-recovery doctor。不得改用 `verify-result` 或手工修改状态文件冒充验真完成。

协调恢复已完成应用、入口和备份单元，且剩余明文清理时，用 `recovery-review-scope --recovery-release-id <原 release ID>` 推导当前 helper 的恢复验证范围。恢复预检持生产共享锁，核对退出的原 runner、原签名 Gate、同一 active claim 和当前旧镜像。普通发布仍要求 active claim 为空。按实际分类取得所需恢复证明后，用 `vm-validate --recovery-release-id <原 release ID>` 在原 retained VM 上生成当前 helper 的签名 Gate。

使用新 Gate 执行 `reconcile <原 release ID> --mode coordinated-recover --finish-only --recovery-helper-gate <新 Gate 目录>`。它按原签名 Gate 验证旧检查点，再用当前签名 helper 清理及协调 claim，独立落盘 `recovery-finish-result.json`。随后依次运行 `verify-recovery-result <原 release ID>` 和 `finalize-recovery-vm <原 release ID>`。收口验真后最后释放 VM owner，再以新 release ID 部署。

finish-only 的新旧签名 Gate 必须绑定同一恢复后的旧生产镜像。若历史 backup unit fingerprint 记录 service 为 failed，只在已恢复的 claim、完整 checkpoint、旧应用和入口及两份 unit 字节与启用态全部核验后，清除 `sub2api-backup.service` 的 failed 状态。timer 保持 enabled/active，service 必须复验为 inactive。原 fingerprint 与历史文件保持原字节，重试已见对应 inactive 时只复验。

原 worker 启动的 VM 若已停止，签名 helper Gate 使用 `vm-validate --recovery-release-id <原 release ID> --boot-stopped-recovery-vm`。此入口仅在已恢复、无 active claim、旧签名镜像健康且共享 owner 精确匹配时，于原锁域冷启动临时 helper boot，保存独立 power 证据，结束后正常关闭该 boot。旧 owner 与事故证据保留。完成生产恢复验真后，使用 `finalize-recovery-vm <原 release ID> --already-stopped`；它只核对原进程、恢复收据、VMware 电源、空 suspend checkpoint 与同一 owner，并以独立收据提交租约释放。

### 恢复 helper 原子版本与 checkpoint

当前 commit 的恢复 orchestrator、`restore.sh`、`cleanup-state.sh` 和 `reconcile.sh` 必须作为一个不可拆分的 helper bundle 暂存、校验和调用；manifest、runner 状态和最终报告记录同一个 `recovery_helper_bundle_sha256`。事故 release 内的旧 helper 只保留作证据，不得被新版 supervisor 继续调用。

协调恢复至少保存以下语义 checkpoint；具体文件名可以演进，但语义、顺序和幂等性不能漂移：

```text
compose_restored
postgres_restored
redis_restored
app_healthy
nginx_restored
backup_units_restored
state_cleanup
claim_reconciled
```

续跑前逐项复核已完成 checkpoint，满足现场不变量时跳过；复核失败则 fail-closed。禁止因为 finish/cleanup 阶段中断而重复恢复 PostgreSQL 或 Redis。

`recovery_bundle.py` 使用 manifest 的完整 `release_asset_sha256` 原路径闭包计算 bundle：规范 JSON 无尾换行，绑定完整 helper commit。原路径副本位于 `sources/`，仅正式执行入口提供平铺副本；重复 basename、额外文件/目录、symlink、hardlink 或字节漂移拒绝。生产恢复使用 `recovery-helpers/<sha>`，历史 claim 资产保持原样。当前 Gate 的既有 Ed25519 信任根签名必须证明完整包；旧 Gate 无此绑定时，协调恢复须显式指定 `--recovery-helper-gate`，不能上传单个新版脚本再调用旧版 cleanup/reconcile。

`restore.sh` 完成前五阶段，`recovery-finish.sh` 调用同包的 backup units、cleanup 与 reconcile 完成后三阶段。checkpoint 绑定 release、明文恢复点 checksum、旧镜像与 helper 包，保存于 release 目录，明文清理后仍保留。`.started` 没有 `.done` 的阶段只能在完整现场复验成功后收养，不盲重放数据写入；started 持久化失败不得 apply，done 写失败不得报告完成。先清理明文再释放 claim，防止下一个发布进入仍有恢复明文的现场。

Redis 首次恢复必须在应用启动前验证恢复文件 checksum、RDB/AOF 与认证健康，并完整执行总键、TTL 键上界及永久键下界核验；惰性过期允许总键与 TTL 键不同步下降，不允许用精确差值等式替代这些不等式。单次原子 Lua 同时采集 `DBSIZE`、`INFO keyspace` 与 `INFO server` 的 `run_id`，首次健康恢复时把进程身份摘要保存为 `redis.run-id.sha256`，与 `redis.persistent`、健康等待证据共同纳入 checkpoint 白名单。

完成 `app_healthy` 后，应用启动和业务维护可以合法新增或删除缓存，续跑不再要求恢复瞬间的键数上界和永久键下界。每次 Redis 复验仍须健康、原子观测格式合法、checkpoint 完整且 `run_id` 摘要与首次恢复一致；重启或替换后的健康新实例不能冒充原恢复 Redis。该规则不把同一进程内的业务删除解释为恢复丢数据，也不因复验失败重新灌入 PostgreSQL 或 Redis。checkpoint 目录为 `root:root 0700`，`redis.run-id.sha256` 等证据为 `root:root 0400` 普通单链接文件，统一受 release、恢复点、旧 image 与 helper bundle 身份闭包约束；缺失、漂移、链接或权限不符均阻断。

真实加密恢复 Guest 还须恢复 Nginx 的 include 文件闭包。`restore_nginx_include_closure` 从可信来源 `nginx-T.txt` 的各 `# configuration file` section 提取原始字节，仅移除 Nginx 为该 section 添加的一个分隔 LF；单独归档的主配置、受管 conf/site/snippet 与 observability 配置须先逐字节交叉验证，再写入 Guest。路径仅允许规范的 `/etc/nginx/` 受控根，拒绝重复 section、`..`、越界和 symlink；未单独捕获的 WebSocket map、MIME 等 include 同样按来源原字节重建。runtime 包自带 MIME 只作启动前置，不代替生产来源字节。该步骤仅补齐隔离 Guest 的来源依赖，不改写加密来源或生产 `restore.sh` 的严格 Nginx 恢复/fingerprint 校验。

Guest 软件包额外启用、但可信来源 `nginx-T.txt` 中不存在的 module activation，只能在完成来源交叉核验及全部路径校验后解除其激活链接：条目须为 `modules-enabled/[数字]-mod-[名称].conf` symlink，解析目标必须是同一 Guest 内 `usr/share/nginx/modules-available` 的普通文件。只对该 activation 调用 `unlink`，保留 module 二进制、package 配置及来源配置；普通文件、未知命名、目录/目标越界或其他异常均拒绝，来源中已有的 activation 不按额外模块清理。最终 Nginx 来源 fingerprint 仍须精确一致。

宿主资源一致性检查只把 Docker `inspect` 的无序 `Mounts` 集合按唯一字符串 `Destination` 规范排序，完整条目仍参与摘要；缺失、重复或非法目的地拒绝，具有执行语义的其他数组保持原序。前后固定字段及资源指纹在比较前保存到当前 drill 的 root-only 文件，不保存配置、环境、挂载路径或资源名称原文。真实变化、诊断写入失败均阻断，不能把旧失败改签成功。清理与恢复演练串行，遇到差异先检查同类资源及变化字段，避免盲目重复整轮恢复。

上述最低回归映射为 `test_redis_recovery_replay.py`、`test_full_recovery_guest.py` 和 `test_full_recovery_drill.py`；本地合同测试不证明 Full DR、VM Gate、基线晋升或生产发布完成。helper 字节变化仍需最终提交重新分类，并使用新 bundle、授权与 drill 验证。

Compose 快照使用真实 Docker Compose JSON 解析 `env_file/configs/secrets` 文件闭包；固定清空宿主插值和 Docker endpoint 环境。当前支持同目录 basename 文件，依赖 Python 3 + PyYAML 和 Compose `--no-env-resolution`；其他路径、`include`/`extends`（包括引号或转义键）在写入前拒绝。恢复目录与现场渲染摘要及不可变镜像一致后才允许删除容器或修改数据库。

`recovery_drill.py probe/plan/run` 的 offline/private-user nspawn 隔离演练只接受专用完整合成 fixture，复用正式 restore/finish。该演练验证故障续跑，不是 full DR：没有真实加密资产、批准解密身份、签名完整恢复证据时仍不得解除生产硬门禁。

- 首次修复发布不要先运行独立的 strict `doctor`。当 pre-Gate doctor 只报告
  `nginx_ingress_policy=needs_update` 时，由 `deploy-start`/`deploy-follow` 内部的宽松
  pre-Gate 检查继续进入签名 Gate、在线恢复点晋升、停写和 ingress apply。严格 `doctor` 放在
  `verify-result` 之后，作为发布后的独立复核。普通发布若没有待修复的 ingress policy，仍可
  在发布前单独运行 strict `doctor`。
- `doctor` 只读检查本地、VM、生产节点、中继节点 和异地节点，输出字段白名单；不自动开关 VM。VM 已停止时 Guest 检查会失败；需要 VM 的检查由已授权发布 worker 在启动后重新执行，其失败禁止进入生产。
- `bootstrap-production` 只创建缺失的状态目录，并核验信任根、现有应用健康、Nginx 和备份全局锁；不检查账号池或 Canary 凭据，不修改 systemd、不构建、不迁移、不切换应用。已有资产内容不一致时停止。
- `deploy-start` 是日常一键入口：预分配 release ID 后启动独立 worker；worker 先完成本地输入/配置检查并取得全局锁。启用 `.ssh.local` 顶层 `vm_lifecycle` 时，在首次 VM 连接前取得跨 checkout VM 身份锁、核对持久所有权并检查电源，按需无界面启动，再检查 VM 与外部节点、幂等 bootstrap 生产节点 和检查 生产节点，随后完成 VM Gate、生产恢复点、迁移、切换和分节点验收。未配置保持旧行为，配置错误 fail-closed；配置与锁合同见 [release-runner-lifecycle.md](release-runner-lifecycle.md)。
- worker 在停写前不读取账号池或 Canary 凭据，不发送模型请求，也不产生 usage marker。任何模型或 upstream 探针都不得成为 Docker 镜像升级条件；流式模型请求统一记录为 `not_checked`，没有可用账号不得阻塞升级。direct/中继节点 `/health` 与 candidate health 仅确认容器启动和路由可达，并非模型探针；候选公开后仍必须验证迁移、备份和恢复合同。
- 信任根首次安装仍单独使用 `bootstrap-trust`，人工核验公钥指纹；普通 bootstrap 和 deploy 不得创建或替换信任根。

### Claim 前资产阶段与瞬时 SSH 故障

- `bootstrap-production`、`stage_assets` 失败时，先对 生产节点 做只读现场核验：release 目录、`.prepared`、`.active-release`、当前应用 image/health、Nginx 和 backup timer。不能仅凭本地退出码判断“生产未变化”。
- 只有 release 目录和 `.active-release` 均明确不存在、旧应用健康且没有 freeze/migration marker 时，才允许使用新的完整 commit、新 Gate 和新 release ID 重试；已创建的失败 release 目录和证据必须保留。
- SSH 建连阶段的 banner/EOF/transport 瞬时错误可由 `SSHRunner` 做有限退避重试；SFTP 上传、远程 shell 已执行或返回内容不完整时禁止盲重试，必须按 marker/checksum/claim 做 reconciliation。
- VM 清理器运行早于 validator fetch 时，必须先同步目标 `origin/main` 再解析 profile 兼容提交。目标 commit、兼容提交或 full-SHA 兼容 tag 任一无法证明时停止清理；不得删除兼容回滚镜像。
- 旧 profile Gate 因 runner checksum 漂移而不能被当前 verifier 直接接受时，只能从 Gate 绑定的历史源码执行只读验签，额外核对签名、archive checksum、release assets、migration map、profile、commit 和 image ID；该流程不改变历史 Gate，也不产生生产 Gate。

## VM 电源与 cleanup 恢复

Profile 273 的 `273-1396fc89fe73-1792295582-80609bce` 是另一独立事故：本 release 从停止状态启动 VM，validator 在 `migration_plan_before` 第 681 行比较计划时失败；snapshot 计划无 pending，恢复的旧开发库计划有 285–300 共 16 项 pending，两次计划命令均成功，尚未创建迁移 hook 或 apply。原有 `reconcile-vm-preserve` 的“原本运行 VM”合同及旧 612/298 事故冻结保持不变，不能套用。

该事故仅使用 `reconcile-vm-failed-preserve <release_id>`。入口精确冻结应用提交、validator 和原本地四文件、远端 manifest/失败字段/两个计划/日志的原始 SHA-256；执行 helper 必须匹配当前干净、已提交推送的源码与完整资产。持全局发布锁和跨 checkout VM 身份锁，重复核验同 boot/owner、原 worker 已退出、VM 单元与 Gate 双锁可取得、无在途任务及残留 probe 容器/网络/数据库/明文目录、无后续 Gate/apply、生产 release/active claim 不存在且旧生产镜像及备份/入口健康。所有远程操作只读，不恢复数据、不清资源、不关机。

独立 `vm-failed-preserve-checks.json` 绑定原事故 checksum、helper 身份和只读核验范围；`vm-failed-preserve-result.json` 保存独立收口结果。先持久写入并核对两份证据，再复验现场，最后才以 shared owner 的 `released/running/preserved` 提交租约释放。原 manifest、runner、state、vm-lifecycle 和远端事故材料字节不改，原 failed/exit1 事实保留；后续新 release 正常重新记录 VM 初始已运行。`verify-vm-failed-preserve <release_id>` 只读核验两份证据、原事故及当前现场；未提交、owner 已被后续 release 使用、helper/证据/boot 漂移或未知来源均拒绝。中断重放必须重新通过同样核验，不重复写已经提交的结果。最低回归为 `test_vm_failed_preserve.py` 与独立 Linux fixture `vm_failed_preserve_integration.py`；fixture 通过不代表真实租约已经释放。

已知 profile 273 迁移 298 preflight 误判发生在恢复 probe 之后，不能套用 candidate-build 分支。显式 `reconcile-vm-preserve <release_id> --failed-stage migration-preflight` 仅接受冻结的原提交、validator/assertion checksum 和确切失败证据；要求 before/actual plan 一致、无 apply/after/Gate/归档，probe 容器/网络/数据库/临时目录均已清理。双重复验同 boot/owner、原 worker 已退出、旧生产及备份健康且无 release/claim；仅写独立证明及最后释放原租约，保持 VM 运行与原失败证据。其他源字节、阶段、hook 或未知现场拒绝。最低回归为 `test_vm_preflight_preserve.py`、`vm_preserve_migration_preflight_integration.py` 及真实迁移 298 dump/restore 回归。

候选构建已失败且 validator 终止、生产完全未开始时，不运行依赖 Gate 的 `reconcile-inspect`。使用 `reconcile-vm-preserve <release_id> --failed-stage candidate-build` 的正式收口分支，严格绑定原 manifest、固定构建失败字段、同 boot/进程与 owner、无签名 Gate/候选归档、VM 双锁及无在途任务、dev 和旧生产健康、生产 release/claim 不存在。只允许原本运行的 VM；后续恢复/迁移阶段或任一未知拒绝。原 Gate 目录、原始日志及 failed 终态全部保留；释放原租约后用新提交和新 release 重跑完整 Gate，不复用旧失败候选。默认 `reconcile-vm-preserve` 仍只接受 validator 未启动。

电源控制由后台发布 worker 执行；普通 `doctor/status/wait/follow/verify-result` 及插件对应只读入口不触发开关机或所有权接管。独立 `vm-validate` 和 VM-only 验证/展示不自动关闭 VM。post-deploy doctor 在 worker 关机前完成，之后的只读观察不能为了重查 VM 而开机。

| 现场证据 | 处理 |
| --- | --- |
| 未配置 `vm_lifecycle` | 保持旧行为，电源由人工管理 |
| 配置错误、`vmrun list` 失败、VM 身份不明或所有权冲突 | fail-closed；停止发布，不回退到忽略生命周期配置 |
| 初始 VM 已运行，`vm_started_by_release=false` | 始终保留 VM；成功也只清理本 release 的隔离临时任务 |
| 本次启动，signed 验真、postdoctor/插件逐实例验收、VM 临时任务清理均成功 | 重新核对持久所有权后 SSH 正常 `poweroff`，由 `vmrun list` 在配置 timeout 内核实目标停止 |
| 验收失败、blocked、恢复旧版本或 worker 崩溃 | 保留 VM 与所有权证据；锁释放不授权后续 worker 接管 |
| 生产发布已成功，清理、关机或停止核实失败 | 单独记录 `vm_cleanup_status` 失败；保留成功发布事实与所有权，不回滚、不重发、不重跑迁移/插件升级 |

SSH 因 Guest 关机断开不是停止证明；VMware Tools 不参与关机判定。禁止 hard stop、强制关机、自动删除遗留所有权或用新 release 接管旧 worker 的电源操作。遗留所有权先只读核对 VM 身份、release、进程启动身份、Gate/生产结果及实际电源，再走获批的人工恢复；关机失败不进入生产故障恢复分支。

白名单状态仅增加 `vm_power_status`、`vm_started_by_release`、`vm_cleanup_status`；不输出 VMX 路径、所有权全文或原始 `vmrun`/SSH 回包。关闭观察器不会停止 worker，也不会释放其锁或改变电源归属。

## 迁移状态与重复 Gate

每次生产 preflight 必须同时输出 profile 的整体 `migration_status` 和关键迁移的独立状态，例如 `migration_195_status` 至 `migration_202_status`。独立状态只允许：

- `absent`：数据库中没有该迁移记录，且目标 checksum 与 manifest 已匹配，可以按顺序执行；
- `verified`：数据库中已有该迁移记录，记录 checksum、schema/数据语义和目标 checksum 全部匹配，可以幂等跳过；
- `unknown` 或 `conflict`：无法证明状态，立即停止，不能进入停写、迁移或切换。

profile 可能是混合状态，例如 195 已存在而 196/197 缺失。此时只对缺失迁移生成执行计划，已 `verified` 的迁移不得重跑；所有迁移仍按 manifest 顺序校验 checksum。VM Gate 重放遇到已存在的迁移时，应重复执行幂等断言并记录 `verified`，禁止删除数据库记录、marker 或 Gate 目录来制造 `absent`。

profile 197 的预检/执行矩阵固定为：

| 195 | 196 | 197 | 结论 |
| --- | --- | --- | --- |
| `verified` | `absent` | `absent` | 允许按 196 -> 197 前向执行，禁止重跑 195 |
| `verified` | `verified` | `verified` | 全部只读复核后幂等跳过 |
| `absent` | 任意 | 任意 | 按 manifest 先执行 195，再继续后续迁移 |
| `unknown`/`conflict` 或任一 checksum 不匹配 | 任意 | 任意 | 立即停止并进入恢复/新 Gate |

最终 committed marker 和 Gate evidence 必须覆盖 195、196、197 三项目标 checksum，不能只记录 profile 总体为 `verified`。

profile 198 在上述矩阵后追加 `198_normalize_managed_monitor_key_names.sql`：当 195/196/197 均为 `verified` 且 198 为 `absent` 时，只执行 198；若 198 已 `verified`，只读复核后幂等跳过。最终 marker 和 Gate evidence 还必须包含 198 的目标 checksum。

profile 199 在上述矩阵后追加 `199_group_reasoning_effort_policy.sql`：当 195/196/197/198 均为
`verified` 且 199 为 `absent` 时，只执行 199；若 199 已 `verified`，只读复核后幂等跳过。最终
marker 和 Gate evidence 还必须包含 199 的目标 checksum、reasoning policy schema 证据和旧镜像
兼容性 smoke 证据。

profile 202 在上述矩阵后依次追加 `200_alipay_mobile_precreate_deep_link.sql`、
`201_group_auth_cache_image_generation.sql` 和 `202_composite_model_routes.sql`。每项均按独立
`absent/verified` 状态决定前向执行或幂等跳过；缺失多项时只能按 manifest 顺序执行。最终 marker
和 Gate evidence 必须覆盖完整 migration map，并分别证明支付宝移动端开关、分组生图权限鉴权缓存
失效，以及组合模型路由约束、索引和级联外键语义。

profile 206 在上述矩阵后依次追加 `203_add_usage_log_session_id.sql`、
`204_allow_live_usage_request_type.sql`、`205_add_group_allow_live.sql` 与
`206_add_users_email_alias_dedup_index_notx.sql`。每项均按独立 `absent/verified` 状态决定前向执行或
幂等跳过，缺失多项时只能按 manifest 顺序执行。最终 marker 和 Gate evidence 必须覆盖完整
migration map，并分别证明两个 `session_id` 列、Live request type、分组 Live 默认值和邮箱别名
索引语义；旧镜像兼容或任一单项证据不完整都不得继续。

profile 207 不新增数据库迁移，完整继承 profile 206 的 migration map 和逐项状态。doctor、VM Gate、
生产 runner、恢复判断与 DR promoter 都必须继续验证 203 至 206 的原证据，不能创建
`migration_207_status`，也不能因版本升级而跳过旧镜像兼容或 migration checksum 绑定。

profile 208 在 profile 207 的完整有序 migration map 后追加 `208_passkey_credentials.sql`。
doctor、VM Gate、生产 preflight/runner、恢复判断与 DR promoter 必须继续验证全部继承证据，并独立
处理 `migration_208_status=absent|verified`。最终 Gate、committed marker 和 DR evidence 必须绑定
包含 208 的完整 migration map，并验证两张 Passkey 表、关键约束、级联外键和索引；不得修改
profile 207 的 map 或为其创建 `migration_207_status`。

profile 209 在 profile 208 的完整有序 migration map 后追加 `209_user_usage_aggregation.sql`。
doctor、VM Gate、生产 preflight/runner、恢复判断与 DR promoter 必须继续验证全部继承证据，并独立
处理 `migration_209_status=absent|verified`。最终 Gate、committed marker 和 DR evidence 必须绑定
包含 209 的完整 migration map，并验证用户小时/日聚合表、回填状态单例、级联外键和索引；旧
profile 208 image 必须能在迁移后的 schema 上通过 health/auth smoke。

profile 210 不新增数据库迁移，完整继承 profile 209 的 28 项有序 migration map，版本为
`0.1.169-baiyu`。doctor、VM Gate、生产 preflight/runner、恢复判断与 DR promoter 继续独立验证
`migration_208_status`、`migration_209_status`、Passkey schema、用户用量聚合 schema 和旧镜像
兼容性；不得创建 `migration_210_status`，也不得修改 profile 209 的版本或 checksum 身份。

profile 212 在 profile 210 的完整有序 migration map 后追加 `211_group_profit_control.sql` 与
`212_group_profit_control_auth_cache_invalidation.sql`。doctor、VM Gate、生产 preflight/runner、恢复
判断与 DR promoter 必须独立处理 `migration_211_status`、`migration_212_status`，验证利润字段为
非空默认关闭或零值、数值精度为 `numeric(10,4)`，并验证鉴权缓存触发器完整覆盖生图、平台、订阅、
通用/高峰倍率、利润和状态字段；最终 Gate、committed marker 与 DR evidence 绑定完整 30 项 map。

profile 213 是 profile 212 的纯版本继承，版本为 `0.1.171-baiyu`。doctor、VM Gate、生产 runner、
恢复判断与 DR promoter 继续复用并验证 profile 212 的完整 30 项 migration map、逐项状态和语义证据；
不得创建 `213_*.sql` 或 `migration_213_status`。

profile 215 使用版本 `0.1.172-baiyu`，在 profile 213 后追加
`214_add_usage_log_upstream_response_model.sql` 与非事务的
`215_add_usage_log_upstream_model_mismatch_index_notx.sql`。doctor、VM Gate、生产 preflight/runner、
恢复判断与 DR promoter 必须独立处理 `migration_214_status`、`migration_215_status`，验证 Usage Log
上游模型字段和 mismatch partial index 语义，并将完整 32 项 migration map 绑定到 Gate、committed marker
与 DR evidence。

profile 232 使用版本 `0.1.173-baiyu`，在 profile 215 后追加 216–232，并显式绑定生产兼容版本、commit
和 image ID。doctor、VM cleaner、旧镜像 smoke、生产 runner 与恢复判断都必须读取这三个字段，禁止
通过 first-parent 推导。生产停写后执行 migration 232 数据 preflight，数据计划必须绑定同 release 的
协调恢复点；postflight 必须重新计算绑定 checksum，验证备份表、保护集、媒体鉴权缓存触发器和零残留。
此类非空迁移开始后保留现库并优先修复。禁止单独回退应用镜像，也不能据此自动覆盖数据。

`migration_started`、迁移容器存在、SSH 超时或调用端断言失败，都不能证明迁移已经提交。只有 committed marker、数据库迁移记录和目标 checksum 三者吻合，才可将迁移判定为已提交。

## 长时间无输出诊断

`release.py` 的父进程和远程子阶段可能因 Python 或管道缓冲而长时间不刷新控制台。无新输出不等于卡死，也不授权重复执行、删除锁文件或手工进入生产阶段。

诊断顺序固定为：

1. 确认原 `deploy-start` worker 仍存在；只读取进程名、PID、父 PID 和 Python 模块名，不输出完整命令行。
2. 使用原进程对应的 profile、完整 commit SHA 和 release ID 精确定位 `.tmp/releases/<release-id>/`。目录名中的短 SHA 只用于定位，身份判断仍使用 manifest 的完整 SHA；不得仅按目录时间猜测其他发布。
3. 从以下 JSON 仅投影白名单字段，不原样输出文件：
   - `state.json`：VM Gate 状态；`stage=vm_validate,status=verified` 只证明 VM Gate 完成。
   - `release-state.json`：本地编排状态；`stage=production_release,status=running` 表示已进入生产 runner，不表示已切换成功。
   - `gate/production-result.json` 按 `history[].stage` 区分 `freeze` 保存基线、`backup_transfer_verified` 核实 release-v2 传输、`backup_verified` 核实异地晋升、`downtime_draining` 排空、`downtime_stopped` 停写和 `migration_and_switch`。最终结论读取顶层 `stage/status`。
4. 子进程为 `release.vm_validate` 时，只能报告 VM Gate 进行中；子进程为 `release.production` 时，只能报告生产 runner 进行中。具体是否停写、迁移或公开流量必须由 `production-result.json` 的阶段证据确认。
5. 状态文件持续推进时继续等待原进程。完整 VM build 可以持续十余分钟，远程命令执行期间状态文件可能只在阶段边界更新；只要父子进程仍存活且没有明确错误，就不能根据状态文件时间判定卡死。
6. 诊断轮询保持低频，只投影阶段、状态、错误码、候选镜像 ID 和状态文件时间等固定字段。禁止输出完整命令行、原始 JSON 或远端日志，也禁止在原进程存活时并发运行第二个 `deploy` 或 `doctor`。
7. 当前状态文件没有统一的 `stage_deadline_at`。需要判断超时时，只能读取当前 commit 中 release runner/validator 为正在执行的子命令声明的 timeout，并等待原进程返回对应超时错误；不能自定义更短的人工超时。只有进程退出、状态明确失败或原子命令已明确超时，才复核远端 committed marker 并进入恢复决策。

调用工具会在远短于 runner timeout 的时间内终止前台会话时，使用唯一隐藏后台 runner（标准实现即 `deploy-start`）：

1. stdout、stderr、PID 和 release ID 只写入仓库 `.tmp/`，不记录 secret 或完整命令行。
2. 启动后确认只有一个 `_deploy-worker` 父进程和对应 validator/production 子进程。
3. 只低频读取 PID 存活、日志大小和三个状态 JSON 的白名单字段。
4. 工具层超时后先确认原进程是否仍存活；存活时不得重启、杀进程或并发运行 doctor/deploy。
5. runner 退出后才读取脱敏异常类型，并按远端 committed state 决定下一步。`stage_assets_verified` 后没有 `production_preflight` 时，优先归类为 caller/runner interruption，并运行 `reconcile-inspect`；不得重跑 `deploy`。

成功判定必须同时满足：

原 runner 后置失败但生产已 verified/consumed 的例外，必须由 `finalize-consumed <release_id>` 重新完成后置 doctor 与受限 VM 收口，并由独立 finalization 证据和 `verify-result` 共同验真。保留原 runner 非零退出，不改写旧 Gate/production result，不通过 already_consumed 判定直接宣布成功。本地 doctor 绑定新 helper 完整 SHA，远端 doctor 绑定原应用 SHA；详见 [release-runner-lifecycle.md](release-runner-lifecycle.md)。

```text
`verify-result` 输出 status=verified，或正式 reconciliation 入口输出 recovered 且 `verify-recovery-result` 通过
  + state.json: vm_validate / verified
  + production-result.json: stage=production_verified 或 production_verified_after_reconciliation
                            AND status=verified
  + production running_image_id == signed candidate_image_id
```

进程退出码 `0`、VM Gate `verified`、健康接口单独返回 `200`，均不能独立证明生产发布完成。诊断期间禁止再次运行 `deploy`；`.release.lock` 是否存在不代表是否持锁。

## 流式能力不在发布门禁内

生产发布不发送模型请求，也不读取账号池或 Canary 凭据。任何模型或 upstream 探针都不是发布条件；流式响应、usage attribution 和真实 IP 归因在发布结果中统一记录为 `not_checked`，不因没有可用账号而阻塞 Docker 镜像升级。候选已经公开时，先执行 `emergency-close` 并确认 Nginx 恢复，再依次验证：

```text
signed image/迁移/业务不变量
  -> 127.0.0.1 /health
  -> candidate health、备份与恢复合同
```

- 只执行 `/health`、候选容器 health、迁移、备份、配置不变量和恢复合同检查。
- Docker 容器启动或 `/health=200` 不代表模型流式能力通过；该能力明确保持 `not_checked`。

## 公开后的 Reconciliation

公开后失败会产生真实写入风险，不能直接恢复迁移前数据库：

1. 关闭公开入口，确认 active claim 精确匹配 release ID。
2. 核验当前 image、应用/PG/Redis、迁移、Nginx、备份 units、恢复点和流量恢复后的新增写入。
3. 候选内部健康、持久状态一致且失败仅为可重复链路验收时，允许在同一 signed candidate 和 active claim 下继续剩余验收；禁止重跑完整 `deploy`、重新迁移或创建第二个 claim。runner 已退出后的续验属于新的远程写操作，必须确认。
4. 候选或持久状态失败时保留现库。保护全部新增写入并另行制定修复或数据保留与补偿方案，禁止直接恢复旧快照。
5. 状态查询失败必须 fail-closed；`systemctl`、`docker info`、`docker inspect`、`docker ps` 查询失败不能解释为服务已停止或容器不存在。
6. 无论继续候选还是恢复旧版，都要恢复 backup units；成功候选还要恢复自动同步。
7. 最终必须由当前 commit 中已实现、经过测试并有明确命令/参数的 runner/reconciliation 入口原子 consume/reconcile active claim 并更新结构化状态。禁止手工改 JSON、删除 marker 或伪造 `verified`。不满足 claim-only 条件时保持 `blocked_reconciliation`，先完成现场审计，不用一次性脚本代替。

人工 reconciliation 完成发布至少要求运行 image 等于 signed candidate、迁移与业务不变量通过、生产开关符合计划、direct/中继节点 health 通过、streaming 与 usage attribution 明确记录 `not_checked`、backup timer 与自动同步恢复、claim 已消费且 post-deploy doctor 通过。发布前适用的恢复门禁按原合同核验。独立授权的发布后演练按实际恢复和签发状态单列。

## 故障预检表

| 症状 | 根因 | doctor 字段或检查 | 处理 |
| --- | --- | --- | --- |
| SSH 代理可用但发布连接失败 | 仓库私有 `known_hosts` 缺目标记录，用户可信文件已有记录 | `vm_hostkey_trusted`、`生产节点_hostkey_trusted`、`中继节点_hostkey_trusted`、`backup_hostkey_trusted` | 只导入用户已信任的精确记录；禁止 `ssh-keyscan`、TOFU 或自动接受 |
| VM Gate 无法提交或生产拒绝 Gate | 生产节点 缺 VM Gate 公钥或三方信任根不一致 | `vm_gate_trust_ready` | 运行独立 `bootstrap-trust` 并人工核验指纹 |
| 流式能力未验证 | 发布策略不发送模型请求 | `streaming=not_checked`、`usage attribution=not_checked` | 不阻塞镜像升级；依靠 health、迁移、备份和恢复合同判断发布安全 |
| 迁移后协调恢复无法解密 | 生产只配置 recipient，`restore.sh` 却依赖本机 age identity | `local_restore_point_ready` | 迁移前生成并校验 root-only 临时恢复 tar；缺失时停止迁移，禁止把解密私钥补到生产机 |
| 远端动作成功但本地报 undeclared/missing field | SSH allowlist 与脚本 stdout 合同不同步 | committed marker、目标状态、输出字段集合 | 先核验动作是否已提交；同步 allowlist 与测试后再继续，不重复远端写操作 |
| 发布与每日备份竞争 | 缺全局备份锁 wrapper 或 systemd drop-in | `backup_global_lock_ready` | bootstrap 只核验并停止；通过独立运维初始化补齐后重跑 doctor |
| claim 后立即失败且无法重试 | claim 文件格式与读取协议不一致 | `active_claim`、`claim_format_valid` | 按远端 committed marker reconciliation，禁止直接删除 claim |
| preflight 失败却要求 recovery point | 恢复逻辑未区分切换前和切换后状态 | `committed_phase`、`recovery_point_ready` | 按下方状态表恢复，不凭本地异常猜测 |
| freeze 最早期失败 | release-state 根目录未初始化 | `release_state_root_ready` | bootstrap 创建并核验 owner、权限和挂载边界 |
| Redis 备份认证失败 | 密码只存在于容器启动参数 `--requirepass`，没有环境变量 | `redis_auth_source`、`redis_ping`、`redis_info`、`redis_bgsave_precheck` | 从启动参数安全解析，通过 stdin 传给客户端；不得写入 argv、stdout 或状态文件 |
| Compose stop/start 被判失败 | 正常进度输出写入 stderr，严格 SSH 将其视为错误 | `compose_control_precheck` | 远端脚本静默正常进度，仅保留结构化白名单结果 |
| 生产节点 内访问 中继节点 TLS 失败，外部访问正常 | 生产节点 到 中继节点 公网地址的 hairpin 路径不成立 | `direct_health`、`中继节点_external_health` | direct 在 生产节点 验；中继节点 必须从异地节点验 |
| VM Gate 前空间不足 | candidate、旧测试容器或归档累积 | `vm_free_bytes`、`vm_required_bytes`、`vm_cleanup_candidate_bytes` | 仅执行下方白名单清理一次，随后重新预检；仍不足则停止 |
| signer/validator 漂移 | VM signer helper 与 validator 版本不一致，或信任公钥不一致 | `signer_identity_status`、`vm_validator_sha256`、`gate_signer_binding_status` | 停止；普通 bootstrap 不得自动生成密钥或替换信任根 |
| 生产迁移前置不满足 | VM fixture 通过但生产历史数据缺少可证明来源 | `migration_preflight_status`、`migration_unproven_rows` | 停止停写/迁移，先修订数据计划和 Gate |
| Compose 恢复状态不明 | `.env` 的 `COMPOSE_FILE` 引用缺失或 override 被误删 | `compose_restore_contract_status`、`compose_override_state` | 停止启动旧应用，恢复完整 Compose 文件集合并重新渲染 |

doctor 还必须核验 Git clean、完整 SHA 与远端一致、应用/PG/Redis 健康、迁移期望状态、Nginx、HAProxy/PROXY v2、证书、备份 timer、磁盘、PG dump、Redis 预演和异地上传协议。所有输出仅允许固定布尔值、计数、大小、状态和 checksum；禁止宽泛日志及敏感值。

已应用 profile 迁移时，生产 preflight 仅在数据库 checksum 与 Gate 完全一致时允许继续；迁移不存在时执行正向迁移，checksum 不一致时必须在领取 Gate 前停止。

## Signer 身份一致性门禁

VM validator 和 signer helper 是同一版本化发布单元。更新时必须先暂存两者，执行 shell/profile 兼容性检查和临时 Gate 签名验签自测，再一次激活；中途失败不得留下混合版本。普通 `bootstrap-production` 和 `deploy` 必须设置 `REQUIRE_EXISTING_SIGNER_KEYS=true`，要求已有 signer 私钥/公钥，不得创建、替换或自动修复信任根。发布前必须验证：

1. signer 私钥派生公钥等于 VM signer 公钥。
2. VM signer 公钥等于仓库信任公钥，且 生产节点 trust key 也相等。
3. signer 文件不是 symlink，owner 和权限符合固定要求。
4. validator 支持当前 profile，validator、runner、signer public key checksum 都绑定进 Gate。

任一 checksum 或 profile 能力不一致即停止。更新 validator 时保留原密钥、重新计算 checksum 并生成新 Gate；旧 Gate 不得继续使用，不得盲目重建。

## Committed-State 恢复决策

远端 committed marker 是唯一事实源。SSH 超时或本地进程异常后先重新读取 marker，再选择动作：

| 远端状态 | 允许动作 |
| --- | --- |
| 无 committed state，迁移未应用 | 清理本次 preflight 临时资产，reconcile claim，保持旧应用运行 |
| 仅完成或中断 units mask | 新版停机发布按签名资产识别 `freeze-capturing`。复验原单元摘要、旧应用和 Nginx 运行身份、路由与迁移快照，排除停写、迁移和公开后，只恢复备份单元并清理已知临时文件，再 reconcile claim。单元在同目录原子替换，恢复失败重新屏蔽两单元，清理中断按 `freeze-restored` 重验重试。已封存但改名中断的清单必须逐字节匹配。`freeze-published` 后缺失或损坏的清单不能用于恢复。只有已恢复旧服务且在删除前写入 `freeze-cleanup`，并重新验证现场、目录身份、剩余文件及保留的密文后，才可续清理。旧签名资产仍走原路径。 |
| 已记录 pre-image/SHA，迁移未应用 | 恢复旧应用和原 units 状态，清理临时资产并 reconcile claim |
| 空迁移已提交且未公开 | 复验签名空计划、标记、完整清单及旧镜像和配置，必要时重建旧应用，保留现库 |
| 迁移部分完成、非空或兼容未知 | `preserve_live_data`，保留现场，优先修复或安全续跑，禁止自动覆盖数据 |
| candidate 已公开且健康 | 完成分节点验收。失败关闭入口，保护新增写入 |

不得删除 `.active-release`、`.consumed`、`.recovered` 或 committed marker 来制造“干净状态”。恢复完成后应原子记录结果，并恢复自动同步和备份 units 的既定状态。

`migration_started=true` 只表示尝试开始，不表示事务已提交。失败后必须重新读取 committed marker、migration 记录、active claim、应用、Nginx、PostgreSQL、Redis、备份 unit 和 Compose 恢复状态。

恢复决策矩阵：

```text
switch failure
  |
  +-- migration 未记录且持久 schema/data 未变化
  |     -> resume-old
  |
  +-- 签名空计划已提交、现场清单一致、旧镜像可验证且未公开
  |     -> resume-old，仅恢复应用和入口
  |
  +-- 非空迁移已记录或持久 data 已变化
  |     -> 保留现库并修复，确认不可恢复后才考虑独立灾备
  |
  +-- 状态无法证明
        -> fail-closed，manual reconciliation
```

不得通过删除 `.active-release`、`.consumed`、`.recovered` 或 marker 来重试；只有完成字段级现场核验后才能 reconcile。

恢复顺序的硬门禁是：先恢复并校验完整 Compose 闭包和渲染结果，再删除旧容器或恢复数据库，最后才允许启动旧应用。调用环境中的 `COMPOSE_FILE`、`COMPOSE_PROFILES` 等覆盖变量必须显式清除或固定，不得继承。

## 分节点验收

```text
生产节点  -> direct /health、应用日志
异地节点 -> 中继节点 /health
结果     -> streaming、usage attribution、真实 IP 归因均为 not_checked
```

- 禁止从 生产节点 回连 中继节点 公网入口作为 中继节点 验收证据。
- direct 与 中继节点 任一路径未通过，都不能报告生产完全健康。

## VM 白名单清理

完整灾备可能在普通 VM 门槛已满足时仍缺空间。用受管 SSH 在已核实空闲的 `vm_guard` 内传入本次版本化 `vm-space-clean.sh`。模式 `full-dr-cache dry-run <实测入场需求字节> <设备号>` 只核查本机默认构建器的私有可回收记录。需求取自本次完整恢复各阶段的计算，不得任意调高。确认暂存、演练目录、Docker 和 containerd 同盘，无在建任务，检查物理快照占用和缓存清单。只在确有缺口且 `build_cache_gc_ready=true` 时使用 `full-dr-cache apply <相同字节> <相同设备号> <plan_sha256>` 一次。保持私有缓存上限与保留量各 1 GB。完成后再做一次预演和健康检查，记录物理净增。执行结果不明先查尝试记录和现场，禁止自动重放。此模式不处理容器、镜像、卷、演练证据或正式备份。

VM Gate 的磁盘恢复必须先保存当前失败演练的结构化证据到本地 `.tmp`，再检查恢复进程与 runner 均已退出。旧测试 `full-dr-*` Guest rootfs 和未被容器引用的 `vm-only-*` 镜像属于隔离测试资产，可以删除；生产容器、PostgreSQL/Redis 数据、备份、当前/上一镜像、Gate、checksum 和失败证据不属于白名单。删除后重新核对 Docker 可用空间、三节点 health 和目标完整 commit，不能续跑已删除的 rootfs。

`vm-space-clean.sh` 仍须 dry-run -> 单次 apply -> dry-run，固定使用 `max-used-space=1gb` 与 `reserved-space=1gb`，目标至少保留 8 GiB。数据库大小必须由 `pg_database_size()` 实测；无法读取时不得以 0 或默认值代替。先清理获准的旧测试残留并恢复数据库健康，再执行容量门禁。清理后重新生成 helper bundle、授权、Gate 和 full DR，不得复用旧 helper 字节或旧演练身份。

空间不足时只能清理一次，并在清理前后重新计算空间：

- 允许删除本次 `sub2api-probe-*` 临时资源。
- 允许删除状态为 `exited` 的 `sub2api-dev-pre*` 历史容器；`docker rm` 禁止带 `-v`。
- 允许删除仓库为 `sub2api`、full-SHA tag、无任何容器引用、不是当前目标或当前 `sub2api-dev` 使用的旧镜像。
- 只有本地 Gate 已完整下载并校验后，才允许删除对应的旧 VM Gate candidate 归档。
- 上述对象清理后空间仍不足时，允许由版本化 `vm-space-clean.sh` 执行一次容量有界 BuildKit GC：使用 `--all` 覆盖曾被使用的缓存记录，但必须同时使用 `--max-used-space 1gb` 限制可回收私有缓存，并以 `--reserved-space 1gb` 保留私有缓存，由 BuildKit 按 LRU 决定回收顺序。执行前后记录 `df`、BuildKit record 数和 `/var/lib/containerd` snapshot 物理占用；禁止缺少任一容量边界的 prune。

始终禁止 `docker system prune`、缺少缓存上限或保留量的 builder prune、删除 volume，以及触碰 PostgreSQL、Redis、`data`、`data-dev`、正式备份目录、当前 dev 容器或其镜像。匿名 PostgreSQL 卷即使没有容器引用也不能自动删除。白名单清理后仍不满足 `vm_required_bytes` 时停止发布。

## 生产空间清理

生产空间清理是独立的 `ops-control-assets` 维护动作，不得借机部署、迁移或切换应用。固定入口：

```text
python .agents/skills/sub2api-production-deploy/scripts/release.py cleanup-production <verified_release_id> --mode dry-run
python .agents/skills/sub2api-production-deploy/scripts/release.py cleanup-production <verified_release_id> --mode dry-run --details
python .agents/skills/sub2api-production-deploy/scripts/release.py cleanup-production <verified_release_id> --mode apply --plan-sha256 <dry-run输出>
```

执行合同：

1. 本地验证签名 Gate、terminal verified production result 和唯一 pre-switch image；生产重新验证同 release 的 `.consumed` marker、current image、`pre-image-id`、应用/PG/Redis/Nginx/backup timer 和内部 health。
2. 与 release prepare 共用生产发布锁，并独占 backup global lock。存在 active claim、未消费/未恢复的 `.prepared`、活动备份、构建进程或状态查询失败时 fail-closed。
3. 保护 current、pre-switch、所有容器状态引用的 image 和全部 recovery point `pre-image-id`。残留 `sub2api-migrate-*` 是 reconciliation 证据，只报告数量，不删除容器或对应 image。
4. 镜像候选只允许零容器引用的无 tag 对象，以及所有 tag 都匹配 Sub2API full-40-SHA 发布 tag 的零容器引用对象。计划绑定候选 ID 和 tag，apply 在双锁内重算，逐件复查引用与 tag，再用 `docker image rm --no-prune` 按计划的 tag 或 ID 删除，保留无标签父镜像。执行后用完整镜像清单核对计划内 ID 全部消失。`image_candidates_after` 记录仍可纳入清理的新候选数，供下一次 dry-run 复审。checksum 缺失、apply 重算计划漂移或仍有计划内镜像均失败。
5. 计划绑定 Buildx 缓存 ID 集合和策略，使用 Buildx 的 `du --format '{{json .}}'` 输出。apply 在删除任何对象前核对全集，镜像删除后再次盘点。删镜像后允许原 ID 消失，发现新 ID 时停止，集合变空时跳过 prune。复查后仍非空时执行一次 `docker buildx prune --all --force --max-used-space 2gb --reserved-space 2gb`。BuildKit 根据实时可回收状态和 LRU 选择实际回收条目，`build_cache_gc_attempted` 记录是否执行 prune。禁止 `docker image prune`、`docker system prune`、强制删 image、删除 volume 或扩大到 migration/container/recovery artifacts。
6. 默认盘点发布目录中的全部 `candidate.tar.gz`，含待导入、`.consumed` 和 `.recovered`。`candidate_archive_count_before` 和 `candidate_archive_bytes_before` 是扫描总量，`candidate_archive_candidate_*` 是清理计划量。已消费归档用生产收口写入的 UTC 消费时间排序，保留最近 3 份及第三名并列。消费时间未知或无法核实时保留原包。消费时间或文件 mtime 任一落在最近 72 小时内或恰在截止点，也保留原包。配置化发布用签名 Gate 核对标记所属发布、镜像和时间下界。计划绑定消费标记摘要及归档身份，删除前复验。超过 3 天的已收口恢复包在恢复标记、签名 Gate、原包和原清单一致时可列入计划。清理器保护当前发布、在途或保留 VM 所有权的发布、待导入包、未完成的恢复检查点、协调中记录和非单链接文件。删除已收口恢复包前，在恢复目录原子写入并持久化 `candidate-archive-retired.json`。凭据绑定发布 ID、Gate 与签名、原包 SHA-256、原校验清单和恢复标记。恢复终态验真允许用凭据核对已清理包，并继续校验原清单的其余条目。发布目录、原清单、Gate、标记和正式数据恢复点均保留。
7. image inspect size、candidate archive 文件大小和 BuildKit 逻辑大小只作分类观察，不能承诺物理释放量；最终以根文件系统及 containerd 所在文件系统的 `df -PB1` 前后差值验收。释放未达预期不授权自动第二轮或扩大范围。
8. 默认扫描 `full-dr-capture.*` 与旧式 `fullcapture<编号>.*` 演练目录下的加密归档和已知镜像导出。镜像导出按文件用途、身份与占用情况纳入计划，演练结果不影响扫描。用 `capture_count_before`、`capture_bytes_before` 查看总量，用 `capture_candidate_count`、`capture_candidate_bytes` 查看计划量。加密归档可通过可重复的 `--capture-session <本地演练目录>` 提供保留副本证明。控制端复验签名、回执及副本 SHA-256，生产在双锁内复核清单、文件身份、内容和占用，再逐文件执行。apply 使用预演返回的哈希和同一组已提供的会话参数。演练目录、回执和正式恢复点继续保留。
9. 可给 dry-run 加 `--details`，从同一次锁内计划取得单行 `plan_details` JSON。它包含计划哈希、归档发布和身份摘要、显式授权与自动发现的捕获文件类别和哈希、完整镜像 ID、Buildx 记录数及非空时的 prune 策略。捕获明细用路径 SHA-256 标识文件。显式条目与本地验证过的内容 SHA-256、字节数和类别一致，自动发现条目限于允许的镜像导出。默认输出继续使用汇总字段。

```text
python .agents/skills/sub2api-production-deploy/scripts/release.py cleanup-production <verified_release_id> --mode dry-run --capture-session <session_dir>
python .agents/skills/sub2api-production-deploy/scripts/release.py cleanup-production <verified_release_id> --mode apply --capture-session <session_dir> --plan-sha256 <dry-run输出>
```

使用 `--capture-session` 时，演练目录须保留 `classification.json`、`full-recovery-evidence.json`、`signed-verification.json`、`locks-status.json` 和 `capture-completed.json`，以及 `source/` 下的捕获、下载、镜像导出、VM 上传回执和四份归档副本。预演后候选发生变化时原哈希失效。

已消费归档按经复核的 `.consumed/marker` 内 `consumed_at` 排序。缺失、重复、超前或与发布身份不符的时间保守保留，且不占已知最近三份名额。并列第三均保留。消费时间或归档 mtime 任一达到三天保护线时均保留。现代 profile 还会核对签名 Gate 的归档所有者和镜像身份。

`--details` 仅适用于 dry-run，输出同一 `plan_sha256` 对应的 `plan_details` JSON。逐件列出捕获件来源（`explicit` 或 `discovered`）、种类、路径指纹、内容 SHA-256 与字节数，归档发布 ID、类型、文件身份指纹与字节数，以及镜像完整 ID。Buildx 部分列出记录数、集合指纹和非空时是否执行限额策略。原始路径、容器配置和日志不进入明细。

### 独立完整灾备审阅证据入口

`recovery-review-scope --profile <profile> --commit <完整SHA>` 从当前生产只读快照与目标提交推导最终分类和完整 Git/资产审阅范围；不会准备生产恢复包或写入生产。手工选择 full 时同时传 `--recovery-gate-mode full`，签名后不能更改理由集合。

`vm-validate`、`deploy`、`deploy-start`、`deploy-follow` 接受 `--full-recovery-evidence <已有签名JSON>`。仅接受既有固定信任根签名的 schema 2、`sub2api-full-recovery-review` 独立 domain；完整验证器重新计算 Git blob/模式/原始字节、分类与helper闭包，不接受 schema 1 裸 pass 或合成fixture。后台worker先保存本release证据副本，分类报告包含完整签名证明。首次准入登记唯一 drill id，同 id 只能重读同一digest/target的canonical receipt。生产准入证据24小时内有效；事故恢复的历史验真显式允许过期，仍核验原签名、完整闭包与恢复身份。

完整灾备证明必须来自真实加密生产基线与批准的匹配解密identity、独立离线Guest/私有Docker、同包restore/finish、真实exit79中断续跑与数据未重灌、Compose闭包/旧image、PostgreSQL行数/迁移、Redis真实等待和惰性过期、八阶段原始checkpoint、RTO及owned清理。证明旧image必须匹配发布只读快照。`recovery_drill.py`当前只运行合成隔离fixture，旧 `sign-dr-evidence.sh` 不发行该新domain证明；本地签名负例测试与合成演练均不能声称full DR通过。缺真实资源或签名时保持阻断，不能借手工full选择或旧Gate解除。

真实来源使用 `full_recovery_source.py`，真实执行与观测使用 `full_recovery_drill.py`，合成入口语义保持独立。Gate 前 Guest 执行使用 `sub2api-isolated-recovery-authorization` 独立签名 domain：绑定最终提交、完整 helper 闭包、collector/verifier/隔离 guard 字节、真实加密资产与新 key 指纹、drill/release/旧 image 和两小时有效期。独立审阅批准后由既有签名身份签发；它只授权同包 helper 在已证明的离线 Guest 内运行，不包含 Gate pass、candidate 验收或生产准入声明。`context.sh` 先验证独立签名和 guard/verifier 字节，再执行完整 namespace/私有 Docker/网络隔离核验，生产恢复仍使用原 Gate 合同。

Redis 延迟注入的 150 秒启动观察预算从本次 `redis_restored.started` 标记开始，等待该标记使用独立 1800 秒调用预算，不能被此前 PostgreSQL fingerprint 重验消耗。整个 Guest 继续受总执行时限约束；恢复异常/非预期退出先取消观察且保留主错误。Guest 为 Redis、应用与清理的中断/续跑/复验写独立子阶段，并用 root-only `failure.json` 保存稳定原因码，不复制异常原文。修复后必须以新 commit/bundle/授权/drill 重跑，真实观察器探针不能替代完整 DR。

`full_recovery_authorization.py` 的 `authorize-drill` 接收 `--payload`、`--approval` 和 `--findings`。新版离线批准使用 schema 2，同时记录请求和独立 findings 的原始字节 SHA-256。签发器复核两份摘要及 reviewer、audit、drill、来源 release、目标、Guest manifest 和 helper 闭包的关联，调度器在启动前核验实际 Guest manifest 和配置的摘要。此变更只适用于新离线执行授权的签发，已签执行授权和完整灾备证明仍按原有签名合同验真。

`request` 和 `sign` 处理实际 collector receipt 与完成后的独立审阅批准。`sign-full-recovery-review.sh` 使用既有固定 Ed25519 身份。完整证据仍由 `recovery_evidence.py` 重算 Git、分类、资产与全部真实恢复字段。实际 Guest 失败保留 root-only 诊断。

Guest manifest 必须绑定实际 Docker 版本、离线 daemon 配置和 Compose 插件字节，provisioning 显式核验 UTC zoneinfo。capture release 命名空间不得冒充真实生产 source commit/profile/version。另行授权的发布后版本基线演练使用 fresh postrelease capture 和同 Guest candidate-load receipt。独立 findings 绑定 exact bundle/engine/rootfs/time，保留旧晋升器 TTL 等式与旧 `verified`。按[调度顺序](backup-and-restore.md#full-dr-与发布后基线的可重跑调度串)核验 runtime 前置条件，再分别取得实际恢复和晋升证据。

### probe_config_identity 与恢复前认证

doctor/recovery 审阅应把 `probe_config_identity` 视为独立阶段：它证明的是 VM 有效凭据、probe 副本配置、不可变 PostgreSQL image、隔离网络和认证结果的闭包，不证明生产配置 user 与 VM owner 相同。状态与诊断只允许输出阶段、固定原因码和资源归属标记；不得输出密码、完整环境或原始连接错误。probe 连接目录和临时环境快照在成功或失败路径均清除，仅保留本 release 的私有有界失败诊断；不能用清理结果掩盖前置失败。
