# 蓝绿 VM Gate 专项演练

`vm-validate` 在 297 及后续蓝绿发布的 Gate v2 签名前运行专项演练。旧镜像必须支持内部发布探针和后台激活协议。旧版缺少协议时，先按独立授权的停机流程引导兼容版本。停机 Gate 和历史 Gate 不会自动升级为蓝绿凭据。

## 提交与签名顺序

1. 在 `main` 主树完成应用、迁移策略、profile、执行器、采样、演练和签名校验器的联合审阅及离线测试。按最终字节和文件模式重新分类恢复影响。敏感改动沿用现有独立审阅规则。
2. 获准后再提交并推送最终版本。核对本地、`origin/main` 和目标完整 SHA。VM 按远端 `main` 拉取目标，校验提交资产和本机已安装的验证器、签名器。未提交文件和本地独有提交不能生成正式证据。
3. 按目标重新准备当前生产快照、旧镜像、恢复资料和构建证明。蓝绿需要 `specialized` 或 `full`，按分类完成适用的恢复门禁。构建候选后，演练使用独立网络和合成业务数据，演练 CLI 的一次性密钥只在 VM 的 `/dev/shm` 生成，私钥不挂入容器，临时公钥不进入正式信任根。
4. 完整演练、清理和证据校验全部成功后，验证器才写入当前 Gate 字节的授权摘要，再由受信 VM signer 签发。主控按 Gate 公钥验签，再检查身份与测量结果。修改提交、执行器、模式、镜像、迁移摘要或快照需重新出证。正式 Gate 保存在发布状态目录，避免把证据提交回目标分支导致 SHA 变化。

## 提交前的隔离实测

只在获准使用的专用验证 VM 执行。冻结 `main` 工作树的源文件和脚本后，从项目根目录运行以下打包命令。`--proof` 读取已有构建证明中的五个官方镜像摘要，归档不含历史 Gate、凭据或生产数据。逐项审阅构建输入及新增文件，保留输出的 `archive_sha256` 和 `inventory_sha256`。

```sh
python -IB .agents/skills/sub2api-production-deploy/scripts/release/bluegreen_isolated.py --proof <已核对的构建证明或manifest.json> --bundle .tmp/<唯一名称>.tar
```

`daily/` 下仅纳入 `daily/release_transport.py`。打包和复核清单时均须有该助手和对应测试文件，任一文件变化都要重新冻结。新增用例只在本轮临时目录用合成目录和锁文件验证挂载 ID、`renameat2(RENAME_NOREPLACE)` 的冲突拒绝及成功改名、目录 `fsync` 和非阻塞 `flock` 互斥。它不调用接收或晋升入口，不访问真实备份。

1. 使用部署工具的 `RunLock`、`vm_guard`、`VMLease` 和专用 `local_vm` 连接。核对当前租约、启动归属及来宾 `boot_id`，独占来宾 `/usr/local/libexec/.sub2api-release-unit.lock`。锁、归属、启动代际任一无法证明就停止操作。留足 Docker、构建缓存和临时目录的共盘空间，脚本的 8 GiB 下限不能预测构建峰值。
2. 以受管连接传入归档并核验原始字节 SHA-256。只在新建的 `/opt/sub2api-deploy/bg-lab-<16位小写十六进制>/` 展开，得到 `source/`、`dependencies.json`、`legacy-aggregation.go`。不更新 VM 展示服务或其 Git checkout。在 `source/` 使用 `/opt/sub2api-deploy/bluegreen-venv/bin/python3 -IB` 运行同路径 `bluegreen_isolated.py --inventory`，要求输出与本地 `inventory_sha256` 相等。
3. 同一受管会话继承已独占的文件描述符 8，以 root 使用同一解释器运行 `bluegreen_isolated.py --frozen-sha256 <inventory_sha256> --boot-id <本次租约的来宾启动ID> --scenario <场景>`。先跑 `linux`，保存 `linux-checks/pytest.log`、`pytest.xml` 和 `results.json`。保留原 41 项顺序，包括 6 项保留锁并发检查、符号链接父目录命中 `unsafe state`、日志符号链接及三项探针 inode 检查。末尾追加 `tests/release/test_release_transport.py::test_linux_kernel_primitives_on_synthetic_files_only`。按模块、类和用例名核验，要求清单中的 42 项各通过一次，缺项、额外、重复、替代、跳过或失败均拒绝。另跑下述非 root PostgreSQL 用例。
4. 依次跑 `empty`、`expand`、`prefix`、`complete`。分别覆盖空计划、两步扩展、A 已提交待 B、两步均已提交。仅在临时构建目录追加合成 SQL。每轮先用原版 296 镜像核实业务健康、内部探针缺失、历史不变且未切流，确认明确暂停后才停止它并启动兼容应用。正向演练另起空库。保存每轮 `observed-<场景>.json`、报告摘要和退出码，核对开跑与结束的源树摘要。任何输入改变均重新冻结，勿沿用旧证据。
5. 运行下述独立专项，保存各自证据。仅清理本轮拥有的容器、网络、数据目录与临时标签。按租约归属收尾并核对电源、清理、释放状态。应用容器内 `boot_id` 证明进程重启。宿主重启需要另行受管编排、重新核验来宾代际和锁，不能跨重启沿用已打开的文件描述符。

隔离镜像的 `COMMIT` 取构建输入摘要前 40 位。兼容基线沿用冻结树发布协议，单独替换 `backend/internal/repository/dashboard_aggregation_repo.go` 为 `25be05a03091d11a2ae92735bb795774a1b9b451` 的固定历史版本。程序核对 Git blob、业务文件差异、版本输出及镜像 ID。它仅用于双镜像正向测试。两份构建均有 `sub2api.isolated` 标签，禁止作为真实生产基线或正式 Gate 候选。正式 296 首次升级需独立授权停机引导到兼容版本，再按新活动镜像重取快照。

## 冻结后的独立专项

以下项目单独留存输入摘要、命令、退出码和去敏结果。`linux` 或双镜像演练通过仅覆盖各自的检查。

- 本轮 `backend/go.mod` 将 `golang.org/x/sys v0.50.0` 设为直接依赖，按 `build-chain` 分类。冻结后核对源树、依赖证明和根 `Dockerfile`，在受管 VM 完整执行前端锁定依赖安装、构建、静态文件嵌入、Go 编译及运行镜像打包。隔离演练按场景核对候选 ID 与实际容器镜像、采样证据一致。正式构建另按 [变更分类与构建](change-classification-and-build.md) 在固定工作树构建，核对构建前后、导出前和导入前后空间门禁。留存 `sub2api-dev` 验证、导出归档 SHA256、导入和最终容器的同一 `candidate_image_id` 证据。过期续签须复验原包和镜像，缺包或摘要不符即停，禁止重建替代或沿用隔离镜像。
- 普通写者按 [停写核账协议](blue-green.md) 在排空前核验 `billing-history` 和 `billing-precheck.json`，在禁用自动重启前复验预核摘要。缺失、篡改或未核清须阻断停机。停写后依据 `billing-request` 四行原字节，核对历史及增量后发布 `billing-ledger`、包含 `precheck_sha256` 和 `final_delta="verified"` 的 `billing-audit.json`，最后发布 `billing-reconciliation`。另测旧版漏写额度且同单重试未补写，要求独立账本发现差异。停写后审核未通过、到达 120 秒截止或断线须保持停写，迟到凭据不得自动恢复或迁移，另行核实显式授权恢复。托管消费清理断线后核实终态和原回执。
- 在冻结副本仓根使用 `bluegreen_isolated.py --case-list linux` 和 `--case-list postgres` 分别导出完整 nodeid。PostgreSQL 三项在非 root 隔离账号下执行，给该账号独立只读源副本、可写临时目录和 `.tmp`。使用 pytest 8.4.2、psycopg、`SUB2API_TEST_POSTGRES_BIN` 指向本地 PostgreSQL 16 或更高版本的 bin 目录，执行 `python3 -IB -X utf8 -m pytest -p no:cacheprovider -vv -rsfE --tb=short @<postgres清单>`，要求三项通过。冻结后重新收集全套，逐项处理新增用例与跳过原因。
- 在隔离 Linux 构建环境运行 `CGO_ENABLED=1 go -C backend test -race -mod=readonly -tags unit,embed -count=1 -run '^Test(Release|InflightReservation_|Flusher_|UsageBillingLane_|PostUsageQuotaPersistence|UserPlatformQuotaCache_|BillingInflight|ReserveInflight|BillingCacheService_GetUserBalance)' ./internal/service ./internal/server ./internal/repository`，另跑 `go -C backend test -race -tags unit -count=1 -run 'Test(ReleaseQuota|BillingHandoff|Flusher_|ReleaseDirtyQuota)' ./internal/service ./internal/repository ./cmd/server`。核对实际命中的用例。用隔离双槽同卷记录逐请求写入、文件同步、原子改名、父目录同步，核对准入直查数据库、同步刷额度和重启重放。
- 两个方向都通过 `SUB2API_BILLING_CANDIDATE_INSTANCE` 传入同一轮候选的实际实例名。正向首次确认该实例无账本和锁，反向停候选后核实该实例回执零待办。脏键和已被取走的脏键分别在独立临时卷注入，检查 `.sub2api-settlements/.legacy-quota` 的摘要与本轮一致，保留标记直到销毁各自的临时卷。原版 296 引导演练只在隔离空库构造临时对账摘要，禁止用于正式交接。
- 将无激活文件的普通模式和带激活文件的受管停机分开。旧 flusher 取走脏键后分别令读取超时、回填超时，覆盖 `legacy_quota` 过期和旧额度、余额延迟写入。记录旧进程退出代际、`billing:upq:dirty`、`billing:upq:flushing`、PG 逐笔账及缓存变化。未知待办或缺少有效对账原件时须拒接流、拒排空。停旧并核对退出代际后用 `assert_legacy_handoff` 校验本轮独立对账原件。普通转受管由候选使用同一数据卷、`DATA_DIR` 和 Redis，传已验原件的 `SUB2API_BILLING_RECONCILIATION_SHA256`，运行 `-billing-handoff-json=ordinary-to-managed`。检查单行回执的方向、摘要、`schema=1`、`pending_quota=0`、`cache_cleared=true`，再验 `billing_managed` 和结算探针。回普通时先停候选再反向 `managed-to-ordinary`，核对回切后每笔扣款、额度和余额无延迟覆盖。已受管转受管核验双方能力。
- 双实例支付回调仅使用隔离订单、测试支付接收端和本地模拟上游。让两个槽同时接收同一订单和交易号的成功通知，分别记录实例、启动代次、上游复核与 HTTP 回执。覆盖首次已落库但丢失响应、切流中断后向另一槽重送、回切后再送。以独立 PG 查询核对订单、履约、余额和审计记录，要求只履约一次、只入账一次。另用绑定冲突、上游超时和数据库暂时不可用作反例，核实不误报成功、不重复入账，可重试故障恢复后再送同单并逐笔核账。不得连接真实支付渠道。
- 使用相同的独立初始数据、PG、Redis、Nginx、请求序列、并发、预热与采样窗口分别测兼容基线和候选。记录请求数、成功吞吐、p50/p95/p99、错误率、cgroup v2 CPU、内存和 I/O，逐笔核验余额、额度、去重与用量。报告两镜像摘要、运行顺序和实际差异。此对比仅反映兼容基线与候选在该合成负载下的表现，原版 296 仅测引导暂停。
- 在独立目录与隔离服务中核对首次监控单次验证、timer 和 postdoctor 的实际先后及失败阻断。只使用来宾内部告警接收端，禁止转发到外部。晋升后真实 `freeze-recovery.sh`、`downtime.sh` 和 `switch.sh` 顶层入口需另以隔离根运行，记录接流槽换代暂停和停止意图落盘后的断连续跑。

## 运行依赖与证据边界

- 专用 Linux VM 需能读取 cgroup v2、`/proc` 和 Docker，使用支持 HTTP/2 prior knowledge 的 curl、`jq`、GNU `timeout`、OpenSSL 和 Python 3。`python3 -I` 须能导入 `websocket-client` 提供的 `websocket`。部署主机需能直接访问本机 Docker 内部桥接网络。
- 在 VM 预置已核对来源的 `sub2api:vm-bg-nginx` 和 `sub2api:vm-bg-python`，分别提供带 HTTP/2 的 Nginx 和 `python3`。预置本次构建证明中固定的 Go 工具链镜像，将目标 `backend/go.sum` 对应的完整模块缓存放在 `/opt/sub2api-deploy/bluegreen-go-mod`。演练只读挂载模块缓存并关闭 Go 模块联网下载。PostgreSQL 和 Redis 复用 VM 本地镜像 ID，使用独立容器和空数据卷。全程禁用自动拉取，不发布宿主端口。
- 已预装两份应用镜像时，保留同样的受管锁与生命周期，使用 `bluegreen_vm.py --isolated /绝对路径/isolated-input.json` 单独复测。输入包含顶层 `isolated_only=true`、`gate_version=2`、`profile_id`、`manifest` 和 `evidence`。已完成前缀还需提供与摘要一致的 `isolated_snapshot`。该入口只输出测量摘要，迁移 CLI 使用临时测试签名，不调用正式签名器和生产准备流程。
- 只有获准使用 VM、准备生产端发布工具、读取发布基线、执行所需恢复门禁并签发正式证据后，才运行 `python .agents/skills/sub2api-production-deploy/scripts/release.py vm-validate --profile 297 --commit <完整目标SHA> --mode blue-green`。后续 profile 使用对应的当前值。该命令包含正常 Gate 的准备与签名操作，不用于纯离线自测。
- 每轮都跑 `TestOnlineMigrationPostgres` 和应用锁、后台、结算、跨日四组 Linux 测试。`manifest.online_migration.steps` 始终保留全计划。只有已完成前缀非空时才提供 `evidence.online_migration.completed_prefix`，须与快照历史一致，`migration_evidence.pending` 为精确后缀。合成 SQL 在 `redeem_codes` 加可空列。先验证等待历史表锁时可写，非空后缀再用插入历史后的临时触发器延长真实事务，核验同一连接在多笔扣款提交前后仍在执行，实际跨度至少三秒。
- `prefix` 在扩展前重启旧槽，重启前后各用独立状态目录调用 `bg_action eligible`。临时触发器令 B 失败，保留失败容器，核对 CLI 真提交 A。等首份临时签名到期，核实旧签不能再执行，换同一 profile 和提交的新 `release_id`。在来宾内用 `unshare --mount --propagation private` 和 `chroot` 隔离固定路径，调用 `bg_release_expired`。旧代次须在授权前拒绝，稳定代次在授权前和归档前均须匹配。归档和 `bg_arm_restart` 落盘后分别模拟断连，原参数重入，拒绝无关 ID 和同 ID 改摘要。核对 `.expired/successor`、挂载内 `successor`、`accepted`、`active/progress` 与原三件。稳定代次仅续 B，重复执行无改写，确认完成后再重启旧槽。各次重启均须原容器换进程、业务可读写且迁移历史含 `xmin` 不变。
- 该私有根只在受管来宾内使用，需 root、挂载命名空间和本机 Docker socket。数据库、槽和代理使用隔离网络中的真实资源，备份与服务恢复使用临时文件替身。正式环境的远端锁、可信公钥和备份恢复仍须单独验收。`vm_validate.py` 验原签名、同级同字节的 `successor.json` 和 `reissue.json`，复用原签候选归档并复核镜像、包摘要，仍要按新快照重跑 Gate。
- 296 停机引导通过 `prepare_billing_review`、`billing_writer_fence`、`assert_legacy_handoff ordinary-to-managed check` 和 `billing_handoff_command` 核对预核、旧进程退出、停写原件和同卷 Compose 配置。将原件复制到独立目录，先验通过再篡改账本，确认拒绝后才向审批窗口提交完整凭据。保留预核、账本和最终凭据摘要。双向核对 `release_id-active` 对应的 `.sub2api-billing-candidate` 原始字节、模式文件、Redis 和完成回执。写者、PG 会话和 Redis 客户端仅核对本轮隔离网络。
- 最后一笔 `forward_active` 核账后同时记录 `completed_ms` 和 `completed_epoch`。激活至结束最多一小时，墙钟和单调钟差值偏差最多三秒。所有账务可见时间必须在演练内，三路长流须在热回切后的首笔写入前可见。停机换代在 `reverse_active` 之后，退出在 `downtime` 之前。拒绝跨槽复用进程标识和结算任务与回执同摘要。
- 观察 `release-gates/<release_id>/bluegreen-stage`。SSE、WS 和 HTTP/2 流应跨 Nginx 重载至少 30 分钟，旧进程未停止时切回并写入，再切回候选。排空观察进程超时退出后按原轮次及代际续办。使用真实 `/v1/responses`，仅上游响应由夹具提供。逐笔按请求 ID 和固定 token、单价对齐 `usage_logs`、`usage_billing_dedup` 和余额差额。缺少或损坏载荷须启动失败，未知待办须阻断排空。用真实原回执和完整任务重启后只补一次日志且不重复扣款。峰值采样从候选启动前到后台接管后首次计费完成，核对容器及镜像 ID、首尾窗口和最长 10 秒采样间隔。
- 零点演练使用应用容器内独立 `ZONEINFO` 和本轮 PostgreSQL 容器内的对应时区规则。按启动日志和 SQL 核对偏移。零点前预置次日任务，核验旧进程退出与新进程接管之间真实翻日、到期与折扣任务分别只执行一次。宿主与数据库时钟保持原值。另核对应用侧跨日补跑回归，模拟时区不能证明自然日所有任务均已完成。反向切换和两种模式互转使用隔离 Nginx 与真实进程，生产主机的 systemd、路由配置及实际重启仍需独立验收。
- 晋升槽测试在独立网络调用 `freeze_marker`、`bg_assert_slot_runtime`、`assert_resume_runtime` 和 `stop_downtime_application` 等共享函数。重启后旧代际必须暂停，重新冻结后模拟停止意图落盘且客户端失去响应，按原容器、镜像及 `StartedAt` 核对正常退出。此用例只覆盖共享函数，完整 `freeze_runtime_identity` 和 `switch.sh` 顶层入口仍需在隔离环境单独验收。
- 检查签名 `evidence.bluegreen_drill`、`evidence.dual_instance_peak` 和 `evidence.online_migration`。失败时仅汇报阶段、错误分类与必要的非敏感计数，保留既有发布收口约束。独立 VM Gate 不会自动执行生产切流或关机。
