---
name: sub2api-production-deploy
description: 面向 Sub2API fork 的构建、开发门禁、应用与独立插件包发布、备份恢复和在线状态核验。适用于前端发布、后端或数据库改动、迁移、fork 同步、插件安装升级、构建链修改、生产回滚、备份检查和灾备演练。
---

# Sub2API 部署与运维

使用本技能时用中文沟通。它描述本项目当前的 生产节点、中继节点、异地备份机和本地 `sub2api-dev` 链路。主文件只负责决策和路由，详细步骤必须读取对应 reference。

## 日常部署参数

Profile 297 起，申请自动发布时使用 `release.py deploy-auto`，明确蓝绿使用 `release.py deploy-blue-green`。两者都要求目标为当前 HEAD，证据不足即暂停，不会自动停机。296 缺内部探针时，需要单独授权 `deploy-downtime` 升级到支持探针及后台锁的版本后，重新按真实活动镜像签发蓝绿 Gate。操作前阅读 [蓝绿发布与恢复](references/blue-green.md)、[双实例容量与持续核验](references/blue-green-watchdog.md) 和 [VM 演练](references/bluegreen-vm.md)。

发布前按[预检与失败处理](references/release-runner-lifecycle.md#预检与失败处理)核对签名恢复证据、容量和构建依赖。日常发布在核对 `release-report.json`、`verify-result` 和发布后 doctor，完成[适用的只读业务抽验](references/postrelease-business.md)及正常清理后收口。上线后版本基线演练须另行明确授权。

普通停机发布完成最终 SHA 的适用业务回归并推送后，运行一次 `release.py deploy-downtime`。默认使用 HEAD 完整 SHA、当前登记的 profile 和 downtime。存在本地 `.release/deploy.local.json` 时复用 `schema/profile/mode` 并核对 `commit`，`deploy-downtime` 仅在未指定 `--config`、`--commit` 和 `--profile`、本地配置为停机模式且登记版本已过期时，核实旧提交属于 HEAD 历史，再同时选用当前登记版本与完整 HEAD。在启动时再次比对 HEAD。显式指定的目标、当前版本配置及其他命令沿用原有校验。后台 worker 在同一把锁下运行本地 doctor。原 `release.py deploy-follow --recovery-gate-mode auto --lang zh-CN --heartbeat 60` 也可用。配置不能改变迁移、发布限制或恢复门禁。具体命令和验收见 [下次发布只调整输入](references/release-runner-lifecycle.md#下次发布只调整输入)。

连接及机器路径保留在 `.ssh.local`；`vm_lifecycle.shared_dir` 指向已有的规范物理共享目录，复用其中原 `lease.lock` 和 `owner.json`，不得因 checkout 不同新建发布所有权域。配置生成、支持命令与观察重连见 [本地部署参数](references/release-runner-lifecycle.md#本地部署参数)。

按差异选择改动范围：普通应用提交只改部署配置；连接、健康路由、备份上传及 VM 路径变更只改经校验的 `.ssh.local`；服务未启动、网络故障、Git 对象或空间不足按现有环境维护入口处理。新增版本或迁移在应用发布契约 `.release/contract.json` 中登记；调整部署限制、恢复算法、备份格式、信任链或其他工具能力须修改对应工具并单独验证。不得为一次环境故障追加事故实现分支，也不得用配置绕过未知能力或迁移冲突。

启动 runner 前核对生产容量并预留新资产增长余量，必要时按当前已上线 release 的既有清理计划维护；备份节点和 VM 的自动清理不覆盖生产磁盘。保持发布 checkout 干净直到后验及 `verify-result` 完成，复盘草稿先放 `.tmp`。已上线且 consumed 后的失败只走独立后置收口，原 runner 失败记录保留；具体分支见 [固定入口与环境预检](references/release-runner-lifecycle.md#固定入口与环境预检) 和 [已消费发布的后置完成](references/release-runner-lifecycle.md#已消费发布的后置完成)。

仅改发布编排、部署工具或运维文档时，先比较上次已验证的 Full DR 范围和本次最终 diff。应用构建输入、生产基线、profile、待执行迁移要求，以及已演练的备份、恢复和签名语义均一致时，沿用上次的灾备验证。本次由 `auto` 按最终 diff 和现场分类，只跑适用的定向回归和门禁。恢复敏感改动经现有精确差异审阅确认兼容，且 `auto` 分类为 `specialized` 时，执行对应的专项恢复验证。需要 VM Gate 时验真本次目标的签名 Gate，缺少有效证据时再生成。

`auto` 要求本次提供 Full DR 证据时，优先让现有验真器检查同一目标已有的签名证据，按目标、helper 闭包、生产基线、分类和有效期核对后复用。仍需本轮 Full DR 时按现有门禁执行。证据准入规则见 [独立完整灾备审阅证据入口](references/release-doctor-and-recovery.md#独立完整灾备审阅证据入口)。历史结果、长构建和观察重连见 [已验证复用经验](references/known-pitfalls.md#profile-283-发布与下次复用)。尚未通用化的部分见 [配置复用与当前缺口](references/known-pitfalls.md#配置复用与当前缺口)。

需要新建独立完整灾备演练时，使用 `scripts/full_dr.py`。准备当期用户原话、事项读回、绑定两份摘要及授权范围的 `owner-scope.json`，并由授权指定的独审核对原话后确认。[完整灾备操作手册](references/full-dr-runbook.md) · [采集前门禁](references/full-dr-precapture.md)

## 不可违反的边界

- 读取 `.ssh.local` 只能作为连接输入；禁止输出、提交或记录密码、私钥、token、`.env`、完整环境变量、展开后的 Compose 和原始连接资料。
- 用户已授权发布或恢复演练时，所需的新备份加密 identity 由执行器自行准备。优先复用权限合格且可证明匹配的专用 identity。缺失时自动生成唯一的新 age X25519 identity，用其公开 recipient 加密新建备份，无需用户提供私钥或指定存放路径。私钥持久保存在工作区外的用户专属安全存储，隔离恢复环境仅使用受控副本。验证密钥生成、权限、持久保管和加解密自检。新资产的真实恢复按适用发布门禁或独立授权演练的合同验证。新 key 不能解密旧密文。未取得旧资产匹配 key 时，保留旧资产并报告其恢复验证未完成，当前发布采用新建备份继续验证。普通停机回退使用已校验的临时明文恢复包，无需提供解密私钥。备份 key 与 VM Gate/DR Ed25519 签名信任根分别管理，本条不授权替换签名信任根、改写旧证据或绕过门禁。完整规则见 [备份密钥自动准备](references/backup-and-restore.md#备份密钥自动准备)。
- 生产节点的发布命令、状态检查、镜像与恢复包传输必须使用 `.ssh.local` 中配置的 SSH 路由；当配置指定 SSH 中继时，必须使用其中登记的 relay observer、listen address 和端口。禁止静默回退到本机 SOCKS、legacy relay 或直连；配置不完整或路由失败时必须停止。
- 远程写操作须在用户已授权的范围内执行；用户已明确授权部署或恢复演练时，必要的准备、门禁、切换和收口连续执行，不逐阶段重复询问。新增范围的写操作另行授权；只读核验采用字段白名单。
- 生产旧容器在 candidate 构建、传输和验证完成前保持运行。
- 正常应用发布使用 active/candidate 双槽：候选先在备用 loopback 端口启动，Nginx 通过原子 upstream 文件和 graceful reload 切流，旧容器最长排空 60 分钟后再停止。排空超时或连接状态不确定时优先把路由 reload 回旧槽，禁止强杀旧长连接。协调数据恢复仍允许停机。
- 应用发布身份必须是完整 40 位 commit SHA、唯一 full-SHA tag 和不可变 `candidate_image_id`；运维资产至少记录完整 commit SHA。禁止用 `latest`、`main` 或短版本作为应用身份。
- Fork 版本号默认直接继承官方源码 `VERSION` 并追加 `-baiyu`，不自行补写或重复前缀：官方源 `VERSION=0.1.177` 时 fork 版本为 `0.1.177-baiyu`。唯一例外是目标提交被精确正式 SemVer tag（`vX.Y.Z`）指向、但该 tag 内源码 `VERSION` 明确滞后：此时可把该精确 tag 的版本作为源版本覆盖；必须同时证明 tag 精确解析到目标 40 位 commit，不能使用分支名、预期版本、移动 tag 或未进入目标提交的 release 名称。构建仍由签名 manifest 的 profile 版本通过 `--build-arg VERSION` 写入镜像。每当最终 fork 版本相对当前 release profile 发生变化，必须新增下一个连续整数 profile，并将 `parent` 指向此前当前 profile；即使没有新增 migration 也要创建 `new_migrations=[]`。历史 profile 的版本、parent、Gate、candidate、migration 与 checksum 证据保持不可变，禁止直接改写旧 profile 追随新版本。当前连续映射为 profile 242 → `0.1.183-baiyu`、243 → `0.1.184-baiyu`、244 → `0.1.185-baiyu`、245 → `0.2.0-baiyu`、246 → `0.2.1-baiyu`、247 → `0.2.2-baiyu`、248 → `0.2.3-baiyu`、249 → `0.2.4-baiyu`（历史）、250 → `0.2.4-baiyu`（历史）、251 → `0.2.4-baiyu`（历史）、252 → `0.2.5-baiyu`（历史）、253 → `0.2.5-baiyu`（历史）、254 → `0.2.7-baiyu`（历史）、255 → `0.2.8-baiyu`（历史）、256 → `0.2.9-baiyu`（历史，parent 255，`new_migrations=[]`）、257 → `0.2.9-baiyu`（保留，parent 256，`new_migrations=[284_unified_proxy_bindings.sql]`）；254 的 parent 为 253，`new_migrations=[278_fork_group_ttft_guard_policies.sql,279_proxy_ip_groups.sql,280_plugin_runtime_state.sql]`，身份和校验和不变；255 的 parent 为 254，`new_migrations=[281_content_moderation_engine_meta.sql,282_channel_reasoning_effort_multipliers.sql,283_affiliate_ledger_operation_id.sql]`（官方 0.2.8 迁移按本地序列重编号）。
- 历史保留 profile 261：版本 `0.2.13-baiyu`、parent 260、`new_migrations=[286_add_payment_order_bonus_amount.sql,287_add_typesafe_platform.sql]`，固定官方目标为 `b8dece9000c68815a5b867ca5a1e6f236e173905`。260 已 signed 且于 2026-10-01 生产 verified，其 `0.2.11-baiyu`、parent 259、`new_migrations=[285_upstream_null_rate_lifecycle.sql]` 及既有 Gate/candidate/checksum 保持不变；259 及以前合同不变。两个官方 `241_*` 与旧 local241 编号冲突，只将新文件原字节重编号为 286/287，旧 SQL 与数据库记录不回写。286 保存充值赠送金额，287 扩展用户平台额度与组合路由约束；TypeSafe 不进入 LLM channel monitor。catalog 使用原始字节 SHA-256，Gate catalog 继续使用 strip 后 SQL 文本 checksum。261 的本地登记和静态/unit 测试不证明 VM Gate、实际 PostgreSQL 升级、旧镜像兼容或生产发布；历史 profile 262 保持 `0.2.13-baiyu`、parent 261、仅新增 `288_upstream_confidence_distribution.sql`，用于 OpenAI Sol 单次探针的持久化 128 次分布窗口；历史 profile 263 为 `0.2.14-baiyu`、parent 262、`new_migrations=[]`；历史 profile 264 为 `0.2.14-baiyu`、parent 263、仅新增 `289_activity_reward_costs.sql`；历史 profile 265 为 `0.2.15-baiyu`、parent 264、仅新增 `290_drop_platform_check_constraints.sql`，固定官方目标为 `3a6fd1c9db07203ca308aaba69e502bc1f35b307`；265 与更早合同不变；历史保留 profile 266 为 `0.2.15-baiyu`、parent 265、仅新增 `291_user_invoice_annotations.sql`，用户级开票仅为站内金额标注，无币种、余额或充值账本写入。历史保留 profile 269，parent 268，版本 `0.2.16-baiyu`，仅新增 `297_upstream_cache_guard_account_scope.sql`。历史保留 profile 270，parent 269，版本 `0.2.16-baiyu`，仅新增 `298_group_scheduling_protection_policies.sql`。历史 profile 271，parent 270，同版本仅新增 `299_upstream_cache_guard_revisions.sql`；历史 profile 272，parent 271，版本 `0.2.17-baiyu`，无新增 migration；历史 profile 273，parent 272，同版本仅新增 `300_upstream_health_history_index.sql`；历史 profile 274，parent 273，同版本仅新增 `301_upstream_cache_guard_admissions.sql`，登记时未知 275 必须拒绝；历史 281 见末节。301 拆分会话与准入账本，旧镜像不可继续写新结构，必须停止旧写者后迁移，profile 274 仅允许 downtime，回退使用 coordinated_restore；既有恢复与旧镜像 Gate 保持 fail-closed。266 的新恢复敏感 blob 必须重新分类，未分类继续阻断，不新增豁免。后续 VM 合同恢复叠加后仍须按最终 blob/模式完成恢复分类审阅，未分类变更保持阻断，不新增豁免。
- 新增 profile 在 `.release/contract.json` 的 `profiles` 末尾追加 `profile`、`parent`、`version` 和 `new_migrations`。现有能力覆盖时复用 Python、Shell、VM validator 和生产入口。新增迁移还需提交 SQL，并按迁移语义提供必要断言和回归。测试同时覆盖已登记 profile、历史证据和未登记 profile 的拒绝。Redis 在途余额缓存 `billing_inflight_cache.go` 必须触发 `specialized`，不得因路径没有 redis 字样误判为普通发布。
- 执行 `doctor`、`bootstrap-production` 或 `deploy` 前，必须用 `git rev-parse --verify <commit>^{commit}` 得到实际完整 SHA，并将同一个 40 位小写值传入所有阶段；禁止手工复制、截断或补写 SHA。
- 后端、数据库、迁移、fork/upstream、共享契约、配置语义、混合改动和不确定改动必须经过 VM Gate 的 `sub2api-dev`；本机可以运行跨平台静态/unit 门禁，但不得启动本地后端作为最终联调服务。
- 统一代理绑定是数据库与宿主 API 改动，不能按纯前端或插件包发布。迁移 `284_unified_proxy_bindings.sql` 已纳入保留 profile 257，当前 SQL 原始字节 SHA-256 已登记为 `de0adde07c5dd930aa1cccf9e68d6c55958fd7ea16323d746019c7c97481afe3`，仍待测试与 Gate 验证：账号将只存 `accounts.proxy_id=proxy_bindings.id`，真实代理和代理组使用正数共享递增 ID；旧 `proxy_ip_group_id` 和负数 ID 只作为过渡请求输入。`279_proxy_ip_groups.sql` 属于历史不可变迁移，严禁改写其原始字节、checksum 和 profile 254 证据。284 修改后必须按原始字节重算 checksum 并同步 profile/catalog；发布前验证旧 `accounts.proxy_id` FK 与互斥 CHECK 已在 group accounts 回填之前移除；已检查的本地、VM、生产与备份目录未见 256 资产，但不能证明从未签名、发布或被引用；保守保留 256 原合同，以 257 接续。
- 只有最终 diff 严格限定在 `frontend/`，且只包含 UI、样式、静态资源或前端测试时，才允许不导入新的 candidate 到 VM；浏览器 smoke 仍应把 API 代理到已验证的 VM Gate 服务。
- 所有会生成或切换应用产物的类别都走仓库根 `Dockerfile` 的完整后端发布流水线；只有严格的 `ops-readonly-assets` 或 `ops-control-assets` 可以按分类规则不构建应用镜像。
- 仅独立插件业务代码/UI变化且宿主 Host API、管理壳、migration、部署配置和包校验逻辑均未变化时，使用 `plugin-package`：不构建宿主镜像、不新增 release profile，但必须构建并签名目标架构插件包，完成 VM 插件 Gate 和生产独立授权。任何宿主边界变化都升级为 `dev-gated` 或 `build-chain`。
- 原生插件管理页属于宿主边界：Manifest parser/schema、`admin_ui` 能力协商、`/admin/plugins/:pluginKey` 路由、宿主声明式渲染器、Admin UI API、绑定/安全校验、宿主插件壳或 v1 iframe 兼容修复均不是 `plugin-package`，必须按 `dev-gated` 或 `build-chain` 发布，并在 VM Gate 回归 v1 iframe。只有当前生产宿主已实现并验证目标 `admin_ui` 版本时，插件包内的 `ui.definition` 或插件私有页面内容变化才可按 `plugin-package` 发布。
- Codex STATE 的当前 Native 页面由 `plugins/codex-state/ui/admin-ui.json` 声明，包含概览、账号状态数据表、双语翻译、跨筛选选择、仅显示已配置筛选、按模型的启用/停用与 Pro/Team 批量明确按钮，以及支持级别/账号/模型筛选的脱敏日志表格；`accounts.bulk_update` 只能覆盖明确字段。账号表必须绑定 `/status/accounts`，不能退回只含目录元数据的 `/resources/accounts`。打包必须同时保留旧 iframe 资源作为回滚依据、把 Native 定义加入 `manifest.files` 哈希，并分别核对插件 Manifest `schema_version=2`、Native 定义 `schema_version=1`、`ui.type=native`、`ui.definition`、`ui_bridge=0`、`admin_ui=1` 及双架构定义一致性。宿主协议/渲染器改动仍按宿主发布，单独修改已支持定义或插件私有 Action 才能按插件包发布。
- 当前 `scripts/release.py deploy-*` 只管理宿主应用镜像发布，不能作为插件包上传、升级或回退入口，也不能生成虚假的插件 Gate。插件包按管理 API 合同单独执行并使用插件专属报告字段。
- 同版本插件包可能同名但二进制不同；VM 插件 Gate 上传目标与旧受信回滚包时必须用不同远端暂存路径，分别核对包及运行二进制 SHA，禁止回滚包覆盖候选路径后误报 `validate_config` 失败。
- 生产插件包必须使用受信 Ed25519 签名，禁止通过临时开启 `plugins.allow_unsigned` 安装开发包。首次安装前必须证明同插件 ID 不存在；当前宿主即使允许部分非运行状态的同 ID upload，也禁止用该路径绕过 upgrade 的维护事务。首次安装、秘密配置、enable、手动动作和真实采集属于不同写授权；上传不得自动启用。
- 禁止 `docker system prune`、缺少缓存上限或保留量的 builder prune、删除卷、数据库、Redis、`data` 或备份目录。VM 空间低于 8 GiB 时只允许执行仓库版本化清理器中的一次容量有界 BuildKit GC：按 LRU 将可回收私有缓存压到 1 GB，并保留至少 1 GB 私有 BuildKit 缓存；不得手工扩大范围。
- 生产镜像与 candidate 清理只能使用 `cleanup-production`，先 dry-run，再把原样 `plan_sha256` 传入 apply。已消费的候选包保留最近 3 天及至少最近 3 份。超过 3 天且已完成恢复收口的 `candidate.tar.gz` 在签名和清单检验通过后先写清理凭据，再删除原归档。保护当前发布、未收口恢复和非单链接文件。只删没有任何容器引用、且不属于运行镜像、pre-switch 或恢复点的全 SHA 发布镜像或 dangling 镜像。退出的 migration 容器及其镜像作为 reconciliation 证据保留。生产 BuildKit GC 固定为 `max-used-space=2gb,reserved-space=2gb`。
- 生产 `release-state` 独立使用 `cleanup-production-recovery-points`。常规保留全局最新一份终态、原签名和完整性均可核验的有效点。另保留当前、上一发布、未决或未知点、实际依赖及最后的同包还原依据。受阻点不充抵有效点。dry-run 核对 `retention_limit`、`restore_status`、`inventory_sha256`、`plan_restore_ids`、`exception_ids`、未知点和候选清单，apply 原样携带 `--plan-sha256` 和 `--cutoff-epoch`，执行后核对 `restore_ids` 仅含仍留存的同包还原实证点。按[生产恢复点保留合同](references/backup-and-restore.md#生产恢复点-retention)区分完整性和实还原，无法界定影响时停止。
- `release-v2` 先[安装并核对备份机受信助手、受限入口及协议](references/backup-and-restore.md#受限接收与原子晋升)，再启用签名发布脚本。握手通过后在生产仅采集、打包和加密一次，上传最多三次且使用同名同字节密文。异地独立备份仍为必需。保留生产至少 10 GiB 余量，按设备核算峰值与下次日备预留。
- 生产按发布号命名的旧式额外副本可使用 `cleanup-production-duplicate-backups`，先预演再按同一计划与截止秒执行。备份机已终止读回的可重建分片使用 `backup-retention-clean.sh retire-readback-parts` 独立处理。两者均保留原件与受保护依据。执行条件见[传输副本退役](references/backup-and-restore.md#单独退役可重建的传输副本)。
- 备份机空间清理只能使用版本化 `backup-retention-clean.sh` 与 `backup-release-retention-clean.sh`：先 dry-run，再用同一 `plan_sha256` apply。daily 调度确认后保留最新 1 组，独立手工清理默认至少保留最新 2 组且只选超过 15 天的包。release 默认只保留最高版本 profile 的最新 1 个恢复包，历史 profile 和同一 profile 的旧包进入候选，但 candidate/verified/recovery/baseline 等指针及恢复标记始终保护。发布已获授权时，入口在备份 doctor 前按此 release 保留规则自动检查：轻量预检达到 profile 最低余量加 512 MiB 则跳过清理；不足时只执行一次同计划的历史 release 清理，当前 release 始终排除，计划及执行收据落盘。生产执行在 claim 和停写前复查。旧协议晋升另计准确 `artifact_size` 的复制空间。新协议受信接收后在同一挂载内原子改名，晋升不再复制。两条路径均复查真实余量。已有清理收据保留且不再次删除；容量不足或执行结果未知时在生产切换前阻断，不自动扩大删除范围。独立 doctor 保持只读，不自动删除 daily 或 journal。
- 若备份目录已无早于 15 天的 daily 自动清理候选且仍至少保留最新 1 组，而宿主机 systemd journal 占用异常，可使用版本化 `backup-host-space-clean.sh`：只将 `/var/log/journal` 容量压到 1 GiB，apply 必须绑定 dry-run 的 `plan_sha256`，并要求清理后至少保留 `5 GiB + 512 MiB` 上传余量。该脚本禁止删除、遍历或改写 `${BACKUP_ROOT}` 内任何备份资产。
- VM 空间必须按 Docker/containerd、`/tmp`、源码、构建/恢复副本和回滚预留计算峰值；本 VM 不扩容。清理最多一次，不能用 `du` 或 Snap 缓存推断可回收空间。退役 DR rootfs、临时输入和未被引用的 `vm-only-*` 镜像须先证明没有 runner、owner、容器/镜像引用或挂载，再按精确清理计划执行；不得扩大版本化 cleaner 的目标范围，完成后重新执行 `doctor`。
- 本地开发机的 Go 全量门禁默认使用 `-p 2 -parallel 2`，并与 Vitest、typecheck、前端生产构建串行执行；该限制不改变 VM 的正式镜像构建并行度。
- signer 公钥、私钥派生公钥、生产节点 trust key、validator 和 Gate 中记录的 checksum 任一不一致，必须停止，不得通过 bootstrap 自动修复后继续发布。
- validator 与 signer helper 必须作为同一版本单元暂存、验签自测后一次激活；不得单独升级其中一个，也不得在 Compose 闭包未验证前删除旧容器或恢复数据库。
- 一个 release 只允许一个 runner、一个 active claim 和一个 candidate；runner 返回异常、SSH 超时或测试断言失败后，必须先按 committed marker 和结构化状态做 reconciliation，禁止并发或重复启动第二个 `deploy`。
- 本次精确冻结的 `273-1396fc89fe73-1792295582-80609bce` 在生产未开始前失败，仅可用 `reconcile-vm-failed-preserve` 和 `verify-vm-failed-preserve` 收口：保留原失败文件与运行 VM，核验同 boot、无 worker/probe/生产 claim，独立证明持久化后最后释放共享 owner。它不是重新部署或关机，不能套用到其他事故；见 [runner 生命周期](references/release-runner-lifecycle.md)。
- 精确冻结的 `274-3c945e40fbb2-1792561040-1cdc7201` 在 fast fixture bootstrap 阶段失败，仅可用 `reconcile-vm-fast-fixture-preserve` 和 `verify-vm-fast-fixture-preserve` 独立收口：核对原本运行的 VM、同 boot、原失败证据固定摘要、已退出 worker、无 probe 和生产副作用，保留原事故文件与 VM，独立 checks/result 验真后最后释放共享 owner。该专事故 helper 属于恢复敏感文件，不能借用旧 pre-validator/candidate-build 分支，也不能作为通用重试入口；见 [runner 生命周期](references/release-runner-lifecycle.md)。
- 生产 release 的完整远端 stdout/stderr 与最终容器启动日志只允许写入该 release 目录下 root-only 原始日志（目录 `0700`、文件 `0600`）；不得上传、复制到本地 `.tmp`、直接回显到控制台或最终报告。故障诊断先读取结构化阶段、退出码和固定分类，原始日志仅在生产机上做受控脱敏检索。
- profile 级迁移状态不能代替单个迁移状态。生产 preflight 必须同时返回整体状态和每个关键迁移的 `absent`/`verified`/`unknown` 状态；混合状态按已提交迁移跳过、缺失迁移按顺序执行，任何 checksum 或语义不一致立即停止。
- 任何备份、checksum、image ID、迁移、磁盘、健康、认证或空间断言失败，立即停止并报告。
- 修复 Shell 失败漏阻断时须检查完整同族及正式调用上下文：必需断言不能依赖独立 `!`、非末项 `&&`、条件函数或替换子进程的 `errexit`；采集先核验退出码再验内容，查询失败不当空集。用无害故障注入证明失败后无删除/关机/成功标记，统一补丁与独审固定后再重建 DR/Gate，禁止逐处修补后反复重跑。
- 生产 deploy 的生命周期必须长于调用工具生命周期；调用端只负责启动和观察，不能拥有或终止 release runner。标准机器入口为 `deploy-start`、`status`、`wait`、`verify-result`，不得把裸前台 `deploy` 作为日常入口。
- 停机发布用 `deploy-downtime`，其他模式可用 `deploy-follow`。两者都只启动一次隐藏 runner。断线用 `resume <release_id>` 或 `follow <release_id>` 重新观察，禁止重复启动发布。
- 停机模式先在线完成恢复点、加密、上传和晋升验证，再排空停写、复核身份、迁移及验收。正常升级保留实时写入。失败优先保留现库，迁移前或签名空计划经现场复核后可用 `rollback <release_id>` 恢复旧应用。部分迁移、兼容性未知或已尝试公开时保留现场。只有确认现库无法修复并获独立授权后才可按[恢复决策](references/release-doctor-and-recovery.md#committed-state-恢复决策)考虑灾备，快照至停写间的写入可能丢失。
- Windows runner 和其 Python、OpenSSL、Git Bash、Go 子进程必须通过 `scripts/release/process.py` 启动；禁止在发布运行代码中直接裸调用 `subprocess.run/Popen/check_output`，避免短生命周期控制台闪现。
- 机器协议、JSON 字段和稳定错误码继续使用英文；面向用户的进度、阶段和收口信息由 `deploy-follow/follow --lang zh-CN` 输出中文。观察器关闭、超时或 Ctrl+C 不得终止后台 runner。
- 可选 VM 电源合同由 `.ssh.local` 顶层 `vm_lifecycle` 提供；未配置保持旧行为，配置错误 fail-closed。后台发布 worker 在本地检查和全局锁后、首次 VM 连接前检查电源并按需无界面启动；必须使用跨 checkout 的 VM 身份锁和持久所有权，原本运行的 VM 始终保留。详细配置、成功收口与崩溃边界见 [release-runner-lifecycle.md](references/release-runner-lifecycle.md)。
- 只有本次发布启动的 VM，才允许在 signed 验真、post-deploy doctor（插件为逐实例验收）和本 release 隔离临时任务清理全部成功后通过 SSH 正常 `poweroff`，再由 `vmrun list` 确认停止；不依赖 VMware Tools，禁止 hard 关机。失败、blocked、恢复旧版本或崩溃保留 VM，不自动接管遗留所有权。关机失败单独报告 cleanup 失败，不回滚或重发已成功的生产发布。
- 普通 `doctor/status/follow/verify-result` 及插件对应的只读入口不自动开启或关闭 VM；独立 `vm-validate`、VM-only 验证/展示不自动关闭 VM。状态白名单增加 `vm_power_status`、`vm_started_by_release`、`vm_cleanup_status`；关闭观察器不改变 worker 或 VM 所有权。

285 的发布语义断言由 `migration-285-assert.sh` 提供：生产仅执行只读 schema、函数原文指纹和 trigger 校验；VM 在隔离数据库的临时表中调用已安装函数，事务回滚。signed Gate 必须同时绑定 checksum、preflight、postflight、vm_semantics 和 verified_replay；已应用迁移也不能省略语义证据。精确审阅登记 `71016a197ea2cd3fc44987d8db421afc3983c040` → `7abbf4a504780f6f4ed73b54c9410f6f054f3380` 仅覆盖明确的五条迁移门禁路径及其 Git blob/模式，不涵盖恢复算法；仍须执行 specialized 真实隔离恢复。

## Profile 268 精确恢复审阅

本批经用户明确授权，固定生产 BASE `9bf9801a40c4e6732fa81fedbf6ad52f2fa06c62` → 已审 TARGET `bd00d35ebc0b4182070510375ee6878101cfbc7a`。登记分为三个互不重叠的冻结路径组，共 41 条；全部路径位于 `.agents/skills/sub2api-production-deploy/scripts/`：

| 路径组 | 数量与范围 | 分类理由 |
| --- | --- | --- |
| `_PROFILE268_COMPATIBILITY_PATHS` | 35 项 profile 白名单、版本、自测与祖先迁移断言兼容接线；完整闭包见 [分类与构建](references/change-classification-and-build.md) | `reviewed_profile_compatibility_changed` |
| `_PROFILE268_POSTFLIGHT_PATHS` | 2 项：`maintenance/release/activity-reward-cost-postflight.sh`、`maintenance/release/switch.sh` | `reviewed_reward_cost_postflight_changed` |
| `_PROFILE268_FINALIZATION_REVIEW_PATHS` | 4 项：`release/cli.py`、`release/finalization.py`、`release/supervisor.py`、`release/vm_lifecycle.py`；独立 consumed-release 后置收口合同 | `reviewed_consumed_finalization_changed` |

第三组覆盖已 consumed 且 production verified 发布的后置 doctor/VM 收口，必须独立审阅，不能归为 profile-only。三组均按同路径 BASE/TARGET 的 Git blob 和文件模式精确匹配；未来内容、模式、删除、改名、额外路径或生产基线漂移仍拒绝，不构成目录、祖先或自动豁免。最终提交须重新分类；未来批次仍须审阅实际差异并完成负向测试，禁止自动学习候选。

本批不改变 PostgreSQL/Redis 协调恢复算法、备份格式或信任根，仍强制 `specialized` 当前 helper 的真实 PostgreSQL/Redis/Compose 隔离恢复、旧 image 兼容及正式签名 Gate。profile 268 保持 `0.2.16-baiyu`、parent 267、仅新增 `296_upstream_cache_guard.sql`；旧 profiles、SQL 与 checksum 不回写；本段的未知 269 拒绝仅描述当时冻结的 268 审阅，不扩展为当前 269 的豁免。最低登记回归为 `scripts/tests/release/test_profile268_recovery_review.py`；文档与 catalog 登记不代表本地回归、VM Gate 或生产部署已完成。

## Profile 269 精确恢复审阅

经用户确认，本批仅绑定实际生产 BASE `c4d857235cecdc3458c21b5eec9411f1fd115674` → 已审应用 TARGET `f14ca8f65e3526370bf24a2fa0bca3ec490448ab` 的净差异；41 条同路径旧/新 Git blob 与模式由 `scripts/release/recovery_gate.py` 的冻结登记精确约束，本地审阅材料另见 `.tmp/account-cache-guard/deployment-sensitive-review.md`。路径均相对 `.agents/skills/sub2api-production-deploy/scripts/`，分为三个互斥冻结集合：

| 路径组 | 范围 | 分类理由 |
| --- | --- | --- |
| `_PROFILE269_COMPATIBILITY_PATHS` | 35 条 profile 269 白名单、版本、自测、备份和祖先迁移断言接线；18 条固定路径及 17 条祖先断言见 [分类与构建](references/change-classification-and-build.md) | `reviewed_profile_compatibility_changed` |
| `_PROFILE269_POSTFLIGHT_PATHS` | `maintenance/release/activity-reward-cost-postflight.sh`、`maintenance/release/switch.sh` 两条 downtime-only 奖励成本 postflight 接线 | `reviewed_reward_cost_postflight_changed` |
| `_PROFILE269_FINALIZATION_REVIEW_PATHS` | `release/cli.py`、`release/doctor.py`、`release/finalization.py`、`release/vm_lifecycle.py` 四条独立发布收口与 doctor 实现；**不含** `release/supervisor.py` | `reviewed_consumed_finalization_changed` |

第三组包含显式 `--preserve-running-vm` 的后置收口、原证据与同 boot/owner 的锁内验真，以及 doctor 拆分检查，不能归为 profile-only。第二组仍须在停机旧写者退出后执行，失败沿原协调恢复路径。历史 profile 268 登记及其不同的 BASE/TARGET 和 `supervisor.py` 路径保持冻结，不继承到 269。三组必须按相同 BASE/TARGET、同路径 Git blob 和模式逐项匹配；额外敏感路径、删除、改名、模式或任一 blob/BASE 漂移均阻断，显式 `full` 不能绕过未知审阅。

本批净差异未触及 PostgreSQL/Redis 协调恢复算法、恢复快照、备份格式或信任根；仍须以当前 helper 执行 `specialized` 真实 PostgreSQL/Redis/Compose 隔离恢复、旧镜像兼容和正式签名 VM Gate。最低回归登记为 `scripts/tests/release/test_profile269_recovery_review.py`，并覆盖 41 条匹配与负向漂移、preserve-running 生命周期/doctor 和 downtime postflight 失败路径。登记与本地测试不代表 VM Gate 或生产部署已通过；未来目标提交或生产 BASE 变化须重新审阅。

## Profile 270 统一上游保护

Profile 270 保持 `0.2.16-baiyu`，parent 为 269，仅新增 `298_group_scheduling_protection_policies.sql`。迁移以 fork 独立表保存分组缓存三态及优先策略；旧非空 `settings.group_ids` 一次性投影为选中组继承、未选中组停用，不覆盖自定义行，并保留原 setting 供旧镜像回滚。旧 269 及全部历史 profile、迁移原始字节和 checksum 保持不变。

298 的 immutable helper 绑定 manifest/catalog/source checksum，生产 preflight/postflight/verified replay 只读；修改语义 fixture 仅允许精确确认的 `sub2api_v2_*` 隔离数据库并在事务内回滚。Python profile、VM/Gate/DR、bootstrap、生产/祖先断言、奖励 postflight、备份与清理执行入口支持历史 270、271、272、273 和当前274，未知275拒绝。最低回归为 `test_profile270_release_contract.py` 与 `test_migration_298.py`；最终敏感 blob/模式未分类时仍阻断，不扩展任何历史冻结审阅豁免。

本地测试及一次性隔离 PostgreSQL 测试不等于正式签名 VM Gate。VM-only Gate 仍绑定干净、已提交且远端可达的完整源码 SHA，dirty checkout 或远端默认分支身份不符时必须停止；不能用旧 HEAD 代表工作树中的新实现，也不能据接口测试称为生产发布。

## Profile 271 调度保护增量版本

Profile 271 保持 `0.2.16-baiyu`，parent 为 270，仅新增 `299_upstream_cache_guard_revisions.sql`。迁移新增账号事实版本表、事实增删及 processed 变化触发器、活跃会话与待处理 admission 索引；旧数据回填并由运行时精确重建。旧写者也通过数据库触发器推进事实版本，回滚不要求删表或回写历史迁移。新增索引不重复 297 已有的 legacy identity 索引。

299 helper 绑定 source/catalog checksum；生产 preflight/postflight/verified replay 只读，语义 fixture 仅允许精确确认的 `sub2api_v2_*` 隔离数据库并在事务内回滚。Python/Shell、VM/Gate/DR、bootstrap、生产 prepare/context、祖先迁移断言、备份晋升及清理入口同步支持历史271、272、273和当前274；未知275拒绝。最低回归为 `test_profile271_release_contract.py`、`test_migration_299.py` 和 VM-only `migration-299-integration.sh`。本地合同测试不证明 PostgreSQL 语义、正式签名 VM Gate 或生产发布；最终敏感 blob 未分类时仍阻断，历史冻结豁免不自动扩展。

## 当前链路摘要

```text
外部客户端 -> 配置的直连健康路由 -> 生产入口 -> active slot
经中继客户端 -> 配置的 relay health route -> 生产入口 -> active slot

发布控制/传输
  本地 -> `.ssh.local` 中登记的 observer SSH -> 配置的 relay listener
       -> `.ssh.local` 中登记的 target node SSH

生产节点 -> PostgreSQL + Redis + 加密备份源
         -> `.ssh.local` 中配置的 backup node（只保存和校验密文）

本地 VM -> sub2api-dev -> VM 本地 PostgreSQL + Redis + data-dev
```

权威拓扑、固定路径和最近一次脱敏状态见 [architecture-and-current-state.md](references/architecture-and-current-state.md)。在线状态不是永久事实；每次任务必须重新核验。

## 强制加载矩阵

| 任务 | 必须读取 |
| --- | --- |
| 纯前端发布 | 架构现状、分类与构建、生产部署、最终报告 |
| 独立插件包安装或升级 | 架构现状、分类与构建、开发验证、生产部署、最终报告 |
| 后端/数据库/fork/混合发布 | 架构现状、分类与构建、开发验证、备份恢复、生产部署、最终报告 |
| 构建链或依赖改动 | 架构现状、分类与构建、开发验证、备份恢复、生产部署、最终报告 |
| 备份、恢复或灾备演练 | 架构现状、备份恢复、运维状态、最终报告 |
| 在线状态或故障巡检 | 架构现状、运维状态 |
| Skill/只读巡检资产 | 分类与构建、运维状态、最终报告 |
| 维护/服务控制资产 | 分类与构建、备份恢复、生产部署、运维状态、最终报告 |
| `.agents/skills/sub2api-production-deploy/scripts/release.py` 一键发布或恢复 | 发布预检与状态恢复、发布 Runner 生命周期，并叠加该变更类别要求的全部 reference |

不得只读取生产部署文档而跳过开发验证或备份门禁。

## 总决策

```text
最终 diff
  ├─ 纯 skill/固定只读巡检 -> ops-readonly-assets -> 不构建、不切换
  ├─ 纯维护/服务控制资产   -> ops-control-assets -> 操作门禁，不切应用镜像
  ├─ 仅独立插件包          -> plugin-package -> 双架构签名包 + VM 插件 Gate -> 管理 API 安装/升级
  ├─ 严格纯 frontend UI   -> 本地前端检查 + Vite 代理 VM Gate smoke -> 生产节点 完整构建 -> 生产切换
  ├─ build-chain          -> VM 完整构建与验证 -> 同一镜像 -> 生产节点
  └─ 其他/不确定           -> 生产节点 构建 -> 同一镜像 -> VM 验证 -> 生产节点
```

详细分类和构建规则见 [change-classification-and-build.md](references/change-classification-and-build.md)。VM 的连接隔离和测试清单见 [dev-validation.md](references/dev-validation.md)。

## 三层发布门禁

所有实际发布先按最终 diff 选择门禁层级；下列时间是正常情况下的额外预算，不是强制超时，也不能用于终止仍在健康推进的 runner：

| 层级 | 稳定名称 | 触发范围 | 预计额外时间 | 阻塞语义 |
| --- | --- | --- | --- | --- |
| L1 | `fast` | 每次应用、插件或运维资产发布 | 0–2 分钟 | 必须通过；只做静态合同、身份、语法、引用和定向快速检查 |
| L2 | `specialized` | migration、PostgreSQL/Redis、Compose、备份格式、restore/cleanup/reconcile、ingress 事务、发布状态机或 helper 变化 | 5–15 分钟 | 对命中范围的发布必须通过；在 VM/隔离环境执行生产快照恢复和受影响链路验证 |
| L3 | `full` | 定期完整灾备演练；恢复算法、备份格式、信任链变化或真实恢复事故修复 | 20–60 分钟 | 不阻塞普通发布；仅上述四类变化升级为发布前硬门禁 |

- `full` 建议至少每 30 天执行一次，并记录 `last_full_drill_at`、`next_full_drill_due_at` 和实测 RTO。逾期只对普通发布告警，不得伪造成已演练；仅恢复算法、备份格式、信任链变化或真实恢复事故修复必须先完成当次完整演练。
- profile 白名单、版本元数据、自测目录与入口兼容扩展不因位于恢复目录或改变 helper checksum 而重复 Full DR；经同路径旧/新 Git blob 与文件模式精确审阅后仍强制 `specialized` 的真实隔离恢复。未知关键变化自动标为 `full/recovery_change_requires_review` 并在准备恢复包前阻断；`--recovery-gate-mode full` 不能解除。新增审阅批次须人工审核差异并补负向测试，不得自动学习候选内容。
- 分类器与只读身份解析的已审阅修复可按精确内容登记为 `reviewed_gate_policy_changed`，不得豁免恢复 helper。生产按 digest 启动时，只从该镜像唯一完整 SHA 发布标签恢复基线 commit；标签缺失、冲突或 commit 不可证明时，发布在准备恢复包前停止，禁止沿用未知基线的降级分类。
- Profile 263 的精确审阅绑定 `218772daab271bb32df2ac6f9969ace0c9ccbce0` → `8499d5343c5a4510f88a3b13feb58f242d4cdd13`：35 项 profile 接线与 `cli.py/supervisor.py/vm_lifecycle.py` 三项 VM 生命周期分别使用显式路径集合；后者记为 `reviewed_vm_lifecycle_changed`，不得作为 profile-only 豁免。新增文件绑定旧状态不存在，所有匹配同时核对 blob/mode。VM 生命周期文件本身纳入敏感分类，额外变更仍阻断；恢复算法、备份格式、ingress 和信任资产不在本次审阅范围内。最终候选仍必须执行专项真实隔离恢复与 VM 生命周期回归。
- Profile 264 接线审阅绑定 `0898fe8c6289f87a1a4d90cf74a50e296689960e` → `7c58225c34f876e1fe3967f1d8cf941d7d3d5f49` 的 35 路径；奖励停机 postflight 独立审阅绑定同一生产 before → `bc57b804fe4467d96b530c8874dd7152d28386a0`，仅包含 `activity-reward-cost-postflight.sh`、`prepare.sh`、`switch.sh`、`production.py`、`vm-validate.sh` 五条明确路径，理由为 `reviewed_reward_cost_postflight_changed`。新增 helper 的旧状态必须不存在；其他 blob/mode 和 before 漂移均拒绝。两项登记不扩大目录豁免，仍执行 specialized 真实隔离恢复与正式 Gate。
- doctor、Python snapshot 和生产 Shell preflight 的身份解析只能复用签名资产 `runtime-identity.sh`，禁止新增独立实现；新增 helper 必须进入 manifest 和原子 assets bundle。回归同时验证三处调用、digest/tag/冲突边界及 Python/Shell 规范化快照 checksum 一致，不能只验证独立 snapshot 后启动发布。
- `fast`、`specialized`、`full` 是叠加关系，不替代既有变更分类、VM Gate、签名 Gate、备份、迁移和生产验收。
- 恢复 helper 必须作为原子版本单元记录完整 commit 与 bundle SHA-256，至少包含 orchestrator、restore、cleanup 和 reconcile；禁止新 supervisor 调用事故 release 内的旧 helper。
- 协调恢复按 Compose、PostgreSQL、Redis、应用健康、Nginx、备份 units、state cleanup 和 claim reconciliation 保存绑定 release/恢复点/旧 image/完整 bundle 的 started/done checkpoint。已完成阶段只能复核后跳过，不得重复恢复数据；清理明文后才释放 claim。
- 未分类恢复算法变化仍为 `full/recovery_change_requires_review`。`--full-recovery-evidence` 仅接受既有固定信任根签名的独立 schema 2 完整灾备审阅，绑定最终分类、完整 Git/资产闭包、真实加密基线与批准解密 identity、隔离 Guest、故障续跑、RTO 和清理证据；旧 schema 1 裸 pass、合成 fixture 或手工 full 选择不能解除阻断。详见 [release-doctor-and-recovery.md](references/release-doctor-and-recovery.md)。
- `verify-result` 只验真候选成功上线；恢复旧版本必须使用独立的 `verify-recovery-result`，不得放宽或复用候选验真器。
- `--recovery-gate-mode full` 只显式选择完整门禁的 VM 恢复部分，并绑定 `full` 分类、真实生产恢复包和旧镜像兼容检查；它不等于已经完成生产级灾备故障注入。完整定期演练仍按备份与恢复 reference 执行独立运维步骤并记录 `drill_id`、RTO 和最终验真。

## 执行顺序

已 `production_verified` 且 consumed 的发布若仅后置 doctor/VM cleanup 失败，使用正式 `finalize-consumed <release_id>` 收口，不重跑 deploy/reconcile 数据恢复。默认保持 schema 1、本 release 启动 VM 的正常关机合同；原本运行的 VM 仅由显式 `--preserve-running-vm` 进入 schema 2、`mode=preserve-running`，要求原生命周期 initially_running=true、started_by_release=false、retained_failure/retained，同 boot/进程/owner 精确匹配。原失败 runner、manifest、Gate、production result 和 VM 事故记录字节不改；独立 finalization 绑定原证据 checksum、当前已提交推送 helper SHA/资产。全局发布/VM 身份锁下重新证明原 worker 已退出、签名应用、无 claim/consumed/同 candidate、双健康及全节点 doctor，本地绑定 helper SHA、远端绑定应用 SHA。只清本 release 隔离任务；保留分支核对同 boot 且保持运行，checks 与 VM 完成证据写入验真后，released owner 作为生命周期最后提交标记，随后写入 finalization-result 汇总，默认分支正常关机并核实停止。成功后的 `verify-result` 必须共同验真独立 finalization 与 terminal VM 证据，保留原 exit1；成功重试只验真，不重复清理/关机，保留分支重放仍检查含 VM 的全节点 doctor。未知 schema/mode、跨模式和失败证据/身份漂移拒绝。该入口不自动豁免未来敏感 blob 分类，详细合同见 [release-runner-lifecycle.md](references/release-runner-lifecycle.md)。

Profile 265 的兼容审阅绑定 `aeb410bccc524164bdafbd3db865d4f5f588aced` → `6f5daaaed6e0cbfae2011cfa55b47688f33634eb`。35 项接线使用独立冻结路径集；停机奖励 postflight 的 `activity-reward-cost-postflight.sh` 与 `switch.sh` 两项单独登记，未修改的 `production.py` 不纳入。每项仍核对同路径旧/新 Git blob 和模式，新增漂移、删除、改名或基线不符继续阻断。恢复算法、备份格式、ingress、信任根及 VM 生命周期不在登记范围；仍须完成当前 helper 的 specialized 真实隔离恢复和新的签名 Gate。

1. 读取强制 reference，执行 `git rev-parse --verify` 校验目标 commit，检查 Git 状态并记录完整 commit SHA。
2. 按最终 diff 选择 `ops-readonly-assets`、`ops-control-assets`、`plugin-package`、`frontend-direct`、`dev-gated` 或 `build-chain`；任何 `deploy/` 脚本默认按 `ops-control-assets` 或更严格类别处理。
3. 应用产物类别复用固定源码目录和依赖缓存，构建并记录 `candidate_image_id`；运维资产类别明确记录镜像字段 `not_applicable`。
4. 对需要 VM 门禁的改动，导入同一镜像、验证 VM 本地数据边界和容器行为；前后端混合改动的真实浏览器联调直接使用 VM Gate，不启动本机后端。
5. 后端/数据库/fork/配置发布前执行生产备份门禁；不兼容迁移使用不会自动恢复写入的维护备份路径。
6. 应用发布只切换 `sub2api` 容器；运维资产只执行获批的目标操作。两者都按适用范围完成 生产节点 直连和 中继节点 PROXY v2 验收。
7. 完成生产验真、发布后 doctor、适用业务抽验和正常清理。
8. 按 [final-report.md](references/final-report.md) 输出脱敏结果。日常发布填写 `baseline_status=not_required` 和 `baseline_blocker=not_applicable`。原始机器报告中的 `postrelease_dr_baseline_unproven` 原样保留。它仅表示该报告未取得基线证明，不列入日常发布待办，不触发演练或影响发布结论。既有或已启动的独立演练按实况单列。

## 浏览器验收服务路由

浏览器验收必须先确认页面请求实际到达哪个后端，再判断页面结果：

| 变更类别 | 前端页面 | API/后端 | 真实验收位置 |
| --- | --- | --- | --- |
| 严格纯 frontend UI | 本机 Vite 可用 | `VITE_DEV_PROXY_TARGET` 指向已验证 VM Gate | 本机页面 + VM Gate API |
| 前后端混合、后端、数据库、迁移或 fork | 使用 VM Gate candidate 自带前端，或直接访问 VM Gate 页面 | VM Gate candidate 的 Compose/PG/Redis | VM Gate |

- 纯前端本地 smoke 不得启动本地后端；启动 Vite 前记录代理目标，并用脱敏的版本字段或 API 响应确认目标是 VM Gate。
- 前后端混合改动禁止用“本机 Vite + 本机没有后端”作验收。`3000` 只代表页面开发服务器，若 `8080` 或代理目标没有后端，登录缓存、旧版本号和空列表都不能作为功能结论。
- 浏览器检查范围切换、登录、关键 endpoint、console 和响应版本；验收结束关闭本地 Vite，并确认监听端口已释放。

### VM 展示入口单实例合同

- 面向用户的 VM 页面固定使用 VM LAN 地址的 `8211` 端口；不得再创建 `18211`、`18220` 或其他临时展示端口。
- 页面与 API 都由唯一持久应用容器 `sub2api-dev` 提供，不创建或保留 `sub2api-preview-*` 容器，也不使用 Python/TCP 代理拼接第二套页面。
- VM Gate 内部允许使用验证器自带的短生命周期隔离容器；Gate 结束后必须清理。用户验收交接时只允许一个持久 Sub2API 应用容器存在。
- Gate 通过后需要展示 candidate 时，将已签名的 `candidate_image_id` 原位切换到 `sub2api-dev`。切换过程可短暂创建 next/backup 容器，但必须先验证 `8211` 页面、health、实际 image ID 和日志，再删除临时容器后交接。
- `8211` 已被非 `sub2api-dev` 进程占用、存在额外 preview 容器或临时代理时，先停止展示并整理到上述单实例状态；禁止为绕过冲突继续增加端口。

灾备 candidate 在进入任何晋升写操作前，必须先通过 [backup-and-restore.md](references/backup-and-restore.md) 的 exact-content bundle 合同。测试自测签名只能证明 signer 可用，不能替代真实解密、PostgreSQL/Redis 恢复和临时材料销毁。新备份缺少解密 identity 时按备份密钥自动准备规则自行生成并新建备份；旧密文缺原 key 时保留旧资产并报告历史恢复能力缺口。自动准备、恢复 helper 或真实恢复尚未完成时保持 `restore pending`，保留 `candidate`，不得伪造 `verified`。

不兼容 migration 还必须在生产停写后完成数据 preflight、migration plan checksum 和 postflight 语义校验。VM fixture 通过不能替代生产数据证据；没有可证明来源的历史行必须停止。

## 生产节点 一键发布入口

对于已经提供 skill 发布入口 profile 的 `build-chain + incompatible migration`，正式入口固定为：

```text
python .agents/skills/sub2api-production-deploy/scripts/release.py doctor --profile <profile> --commit <40位完整SHA>
python .agents/skills/sub2api-production-deploy/scripts/release.py bootstrap-production --profile <profile>
python .agents/skills/sub2api-production-deploy/scripts/release.py deploy-start --profile <profile> --commit <40位完整SHA> --mode blue-green|downtime
python .agents/skills/sub2api-production-deploy/scripts/release.py deploy-follow --profile <profile> --commit <40位完整SHA> --mode blue-green|downtime --lang zh-CN
python .agents/skills/sub2api-production-deploy/scripts/release.py follow <release_id> --lang zh-CN
python .agents/skills/sub2api-production-deploy/scripts/release.py status <release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py wait <release_id> --timeout 900
python .agents/skills/sub2api-production-deploy/scripts/release.py verify-result <release_id>
```

`doctor` 和 `bootstrap-production` 可独立用于诊断和首次初始化；日常只执行 `deploy-start`。它启动的 worker 必须先检查本地、VM 与外部节点，再幂等 bootstrap 生产节点，最后检查 生产节点；通过后才在 VM 唯一构建 candidate。`fast` 使用 VM 本地隔离 PostgreSQL、Redis 和 `data-dev` 完成候选检查，不准备或恢复生产恢复包；`specialized` 与显式 `full` 才传输真实生产恢复包和旧生产镜像，并执行 PostgreSQL/Redis 恢复及旧镜像兼容检查。只有 VM 签名 Gate 验证通过后，才允许向 生产节点 传输同一 candidate image ID。生产节点 不得重新构建 candidate。

独立插件包使用同一入口文件下的插件专属命令，不复用宿主 `deploy-*` 状态或 image Gate：

```text
python .agents/skills/sub2api-production-deploy/scripts/release.py plugin-deploy-follow --commit <40位完整SHA>
python .agents/skills/sub2api-production-deploy/scripts/release.py plugin-deploy-start --commit <40位完整SHA>
python .agents/skills/sub2api-production-deploy/scripts/release.py plugin-status <plugin_release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py plugin-authorize <plugin_release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py plugin-follow <plugin_release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py plugin-wait <plugin_release_id> --timeout 900
python .agents/skills/sub2api-production-deploy/scripts/release.py plugin-verify-result <plugin_release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py plugin-rollback-start <plugin_release_id>
```

`plugin-deploy-follow` 会先从完整提交创建隔离 worktree，构建并验证 amd64/arm64 受信签名包，再从未提交的 `.ssh.local` 读取 VM 与生产管理员 API Key，自动完成 VM Gate 和生产安装或升级。API Key 只经 SSH stdin 进入目标机内存，不进入 argv、环境、runner JSON、事件日志或 raw log；宿主仅允许它访问插件包 upload/upgrade/delete 生命周期接口，插件启停、配置、秘密、动作和测试仍需真人会话 step-up。首次安装保持 disabled；升级保持原启用状态、配置代次和受管范围。写响应不确定时进入 `blocked_reconciliation`，禁止自动重传。

执行前必须读取 [release-doctor-and-recovery.md](references/release-doctor-and-recovery.md) 和 [scripts/release/README.md](scripts/release/README.md)。首次使用的信任根 bootstrap 必须与普通发布分离，人工核验 VM 公钥指纹后再提交公钥；普通发布禁止创建或替换信任根。

以下远端标记任一存在冲突时停止并人工 reconciliation，禁止删除后重试：

- 生产节点 `${PRODUCTION_ROOT}/releases/.active-release`
- release 目录中的 `.consumed` 或 `.recovered`

`migration_started`、迁移容器存在或 SSH 异常都不能证明迁移已提交；只能以远端 committed marker 与数据库 migration 记录共同确认。恢复时不得继承调用者的 `COMPOSE_FILE`、`COMPOSE_PROFILES` 等环境覆盖。

本地 `.tmp/releases/.release.lock` 使用操作系统文件锁，锁文件可长期存在；只有实际持锁进程阻止并发发布。

runner 长时间没有控制台输出时不得重复启动或凭沉默判定卡死。先按 [release-doctor-and-recovery.md](references/release-doctor-and-recovery.md) 的“长时间无输出诊断”只读检查进程和结构化状态文件。最终成功必须同时满足签名 Gate 已验证，`production-result.json` 的 `stage` 为 `production_verified` 或 `production_verified_after_reconciliation` 且顶层 `status=verified`，并且 `verify-result` 通过。正式 `reconcile --mode recover` 当前只覆盖切换前 claim-only 恢复；其他分支必须保持 `blocked_reconciliation`。

前台工具超时不等于 runner 退出。`deploy-start` 使用独立后台进程，在 `.tmp/` 原子记录 PID 启动 token、release ID、stdout/stderr 相对路径和 runner checksum；后续只跟踪该 PID 和结构化状态，禁止再次执行 `deploy`。生产升级不需要、也不得依赖账号池、Canary、模型调用或任何 upstream 探针：不读取 Canary 凭据，不发送模型请求，不生成 usage attribution，流式能力统一记录为 `not_checked`，即使没有可用账号也不得因此阻塞 Docker 镜像升级。direct/中继节点 `/health` 与容器 health 仅用于确认 Docker 容器已启动、路由可达；它们不是模型探针，也不表示模型能力已验证。迁移、备份、镜像完整性和协调恢复合同仍然适用。`blocked_reconciliation` 必须按恢复 reference 分层诊断。完整生命周期见 [release-runner-lifecycle.md](references/release-runner-lifecycle.md)。

Gate 必须绑定 commit、origin、VM identity、validator、runner、发布资产、migration checksum、candidate archive checksum 和 image ID。生产端必须再次验签并从 Gate 派生镜像身份，禁止用环境变量覆盖。

## 本次发布经验的硬化规则

### 每次修复后的关联面审计

每次修复发布链、Gate、validator、signer、migration、Compose 或健康检查后，不能只验证触发失败的那一行。提交前必须按同类风险做一次关联面审计，并把结果纳入同一变更：

- 以精确符号和调用路径搜索同类逻辑，覆盖 VM Gate、production preflight/switch、reconciliation、doctor、cleanup、测试和 references；特别检查旧 profile 分支是否会被新 profile 误复用。
- 核对“输入、状态、证据、恢复、最终验真”五个面：完整 commit/origin、candidate image、migration 状态与 checksum、backup/restore point、active claim/committed marker、运行 image、`verify-result` 和 post-deploy `doctor` 必须使用同一 release 身份。
- 任何代码或发布资产修复都必须重新生成完整 40 位 commit、Gate、candidate archive/image 和唯一 release ID；禁止用旧 Gate、旧 candidate、旧 checksum 或历史成功日志证明新代码。
- 若失败发生在远端命令、SSH、测试断言或输出解析之后，先按结构化状态做 reconciliation，再决定是否继续；不得以“可能没有提交”或“工具超时”作为重跑依据。
- Gate v2 的升级合同是 health-only；历史 profile 281 及 242-280 保留相同合同用于受控恢复/审计，后续 profile 沿用该限制。只验证容器 health、应用 `/health` 和路由可达性；不得读取账号池、Canary/API key、Bearer 凭据，不发送模型/upstream 请求，不生成 usage attribution。`probe_*` 只有在明确表示隔离 DB/Redis/容器健康时才可使用。
- 关联面审计完成后，至少运行对应 release 测试、完整 release suite、`git diff --check`、shell 语法检查，并重新执行适用的 `doctor`、`verify-result` 和 post-deploy doctor。

### 一次性修复门禁

禁止“改一点、跑一次、再根据下一个报错继续补丁”的试错式发布。发现一个问题后，必须在启动新的 Gate/runner 前完成一次性修复：

- 先建立问题的关联面清单：代码符号和调用路径、旧 profile 兼容分支、脚本/Compose/配置、测试、references、运行时证据和恢复路径；清单未完成不得启动 runner。
- 对同类符号、字段、状态机阶段和错误处理做全量搜索，把同一根因的修复一次性合并；不能只改当前报错行，也不能把后续失败当作新的独立问题掩盖遗漏。
- 修改后先完成静态关联面审计、定向回归和完整 release suite，再生成新的完整 SHA、Gate、candidate archive/image 和 release；测试或 Gate 失败时回到同一关联面清单补齐后重新生成整套身份。
- 一个候选只允许对应一个完整修复批次。禁止在旧 candidate、旧 Gate、旧 release 或已启动 runner 上追加修复、重复部署或逐步试错；旧证据只能用于定位、审计或恢复。
- 只有一次性修复批次的代码、测试、Gate、Candidate、`verify-result` 和 post-deploy doctor 全部一致通过，才允许进入生产。

- VM Gate 重放时，数据库已经存在的 migration 必须走幂等语义断言，状态记为 `verified`；只有数据库没有该 migration 记录且 checksum 预检通过时才记为 `absent`。禁止为了让 Gate 通过而删除 migration 记录、重建数据库或修改 marker。
- 生产 profile 可能处于混合状态，例如旧 migration 已记录而新 migration 缺失。先独立读取整体 migration 状态和关键 migration 状态，按有序 manifest 逐项处理；不能用“profile 不完整”推断所有 migration 都需要重跑。
- 生产恢复使用正式 recovery/reconciliation 入口。即使远端动作可能已经提交、但调用端只收到非零退出码或测试断言失败，也必须先读取 committed marker、数据库迁移记录、运行 image、active claim 和 backup unit，再决定继续候选或协调恢复。
- Redis 恢复必须证明认证来源、RDB/AOF 可读性和 TTL 对账；仅 `PING`、`DBSIZE` 或容器健康不能单独把恢复点晋升为 `verified`。恢复后必须重新执行 `doctor`，并以 Gate、production-result、Git 和线上运行 image 四类证据共同收口。
- VM 空间清理器在解析 profile 兼容镜像前，必须先确认目标完整 commit 已存在于 `${APP_SOURCE_DIR}`；不存在时只允许同步 `origin/main` 后再解析。源码落后导致兼容 commit 无法证明时，必须保护性停止，不能把兼容镜像当作普通旧镜像清理。
- 历史兼容 Candidate 导入只能用于恢复 VM 回滚验证，必须独立校验历史 Gate 签名、归档 SHA-256、profile、commit、版本、release asset 和 migration map；不能修改历史 Gate JSON、重签名或用当前 runner 的校验失败强行放行生产。
- SSH 只允许在建立会话、尚未执行远程命令时对 `EOF/banner/transport` 类瞬时错误做有限退避重试。远程命令已经开始或返回不确定时不得自动重试写操作，必须回到 committed marker、claim 和目标目录核验。
- `stage_assets`、bootstrap 等 claim 前失败，只有在远端 release 目录和 `.active-release` 都明确不存在时才可创建新的 release ID；任一状态未知或已落地，必须停止并进入 reconciliation。失败 release 不得复用、覆盖或删除证据。
- 每次修复发布链后必须生成新的完整 commit、新 Gate、新 Candidate 和新 release ID；不得用旧 Gate 或旧 Candidate 证明修复后的链路。

### VM 构建缓存与磁盘

- Profile 265 候选构建与失败租约的第三批精确审阅绑定 `aeb410bccc524164bdafbd3db865d4f5f588aced` → `99d9fcf97125ef6efc6543692697e85e27412396`，理由为 `reviewed_vm_preflight_recovery_changed`，独立集合 `_PROFILE265_BUILD_RECOVERY_REVIEW_PATHS` 仅含 `release/cli.py`、`release/supervisor.py`、`release/vm-validate.sh`。审阅覆盖这三项完整净 blob：显式 candidate-build 收口、持锁 audit-only 前后核验及零正式状态写、失败证据保留与原 owner 最后提交；validator 同时包含 265 白名单/版本/parent/迁移 290 接线、奖励 postflight 的 264|265 条件及 Go 1.27.2 对齐，不能视为只有 Go pin。旧 35 项兼容和两项 postflight 审阅的 SHA 与路径集保持不变，三组取并集为 39 条净敏感路径。未来 blob、mode、删除、改名和基线漂移，以及未登记的 restore、ingress、信任根等变更仍阻断；显式 full 不能绕过。登记不代替真实专项恢复、完整门禁或生产验真。

Profile 265 镜像代理例外的第四批精确审阅绑定 `aeb410bccc524164bdafbd3db865d4f5f588aced` → `67545c6d6e02f5210574ced9ea5c366688d28b87`，理由为 `reviewed_vm_preflight_recovery_changed`。独立集合 `_PROFILE265_REGISTRY_PROXY_REVIEW_PATHS` 仅含 `scripts/release/vm-validate.sh`，锁定完整净 validator 的 `100755:49dbe1513aafe049a76c5ae7425ae5f8824d73eb` → `100755:242622e8aa9db7d3a911b47031540d4acdc6eef3`；审阅包含既有 265/290 接线、奖励条件、失败收口与 Go 1.27.2 合同，以及仅对构建子命令添加镜像／匿名令牌两个精确主机例外。旧 35+2 批与 `99d9fcf97125ef6efc6543692697e85e27412396` 三路径批完全不变，净敏感路径并集仍为 39。未来 blob、mode、删除、移动、基线漂移与未登记 restore、ingress、trust 均阻断，显式 full 不绕过；登记及本地 Bash 回归不证明镜像在线可达、新 VM Gate、真实专项恢复或生产发布通过。

- VM 的 Gate v2 和 legacy 构建入口必须使用与同 commit 的 `backend/go.mod` 及根 Dockerfile 默认一致的 Go 镜像版本，当前为既有镜像源的 `golang:1.27.2-alpine`。版本漂移必须由回归阻断；不得降低模块最低版本或绕过工具链检查。

- VM 的 Gate v2、legacy 和 VM-only 构建共用 `vm-build-common.sh` 的 `vm_build_docker`：合并原 `NO_PROXY` 与 `no_proxy` 例外，仅为构建子命令补充镜像主机 `docker.m.daocloud.io` 与其匿名令牌主机 `m.daocloud.io` 两个精确例外，同时提供两种大小写变量，供 BuildKit 客户端匿名 token 请求使用；禁止域名通配或整个公司后缀。保留 HTTP/HTTPS/ALL 代理及父环境，基础镜像来源、版本和 build args 不变；不修改 daemon/global 代理、不重启 Docker。镜像 metadata 的 EOF 先按只读直连／代理 manifest 对照定位，不当作权限拒绝或工具链不兼容；脚本新 blob 仍需独立精确恢复审阅，旧登记不自动覆盖。

- Docker 使用 containerd image store 时，`docker system df` 的 image/cache 数字包含共享逻辑大小，不能与 `/var/lib/containerd` 的物理占用相加。空间判断必须同时记录 `df`、containerd snapshots、Docker volumes、BuildKit records 和 release-gates 归档。
- VM Gate 构建前安装构建阶段失败 trap；构建失败、构建后空间断言失败或中断时，移除本次新 tag/image 并恢复构建前同名 tag。失败清理不得触碰原 candidate、当前 dev image 或 BuildKit cachemount。
- Gate v2 在 Candidate 构建完成、生产恢复探针开始前必须重新执行版本化空间 dry-run；空间不足时仅在本次 Gate 尚未执行过清理的前提下，按同一 `max-used-space=1gb,reserved-space=1gb` 合同执行一次有界 BuildKit LRU GC 并再次核验。若构建前已经清理且构建后仍不足，必须以 `post_build_space` 失败停止，禁止第二次清理或继续进入 `pg_restore`。
- VM Gate 正常构建持续复用 Go module/build cache；清理器要求 Docker 所在文件系统至少保留 8 GiB 可用空间。低于该下限时，版本化 `vm-space-clean.sh` 可在清理旧无引用 Sub2API 镜像后执行一次 `docker buildx prune --all --max-used-space 1gb --reserved-space 1gb`，由 BuildKit 按 LRU 回收未被运行时镜像占用的缓存。`--all` 只有同时具备 1 GB 缓存上限和 1 GB 私有缓存保留量时才允许；禁止缺少任一容量边界的扩大清理。
- `release-gates` 保留当前待生产 candidate、当前 commit、失败证据和仍被本地 release 引用的归档；旧成功归档只有在本地 Gate 完整下载并校验后才能删除。匿名 PostgreSQL 卷即使 dangling 也不能自动删除。

### 生产镜像与 BuildKit 清理

- `cleanup-production` 属于 `ops-control-assets`，不构建、不切换应用镜像。它要求本地签名 Gate 和 terminal verified `production-result.json`，并在生产重新绑定 `.consumed` marker、运行镜像及同 release 的 `pre-image-id`；任一证据不唯一或不一致立即停止。
- 清理与 `prepare.sh` 共用 `/run/lock/sub2api-production-release.lock`，同时独占备份全局锁。存在 active claim、异常 `.prepared`、正在构建、活动备份或服务不健康时整体停止。
- 保护集合包含 current、pre-switch、所有状态的容器引用镜像及全部 release recovery point 的 `pre-image-id`。`sub2api-migrate-*` 只计数。恢复目录、签名 Gate、原校验清单、恢复标记、存储卷和正式备份始终保留。清理已收口恢复候选包时，按[生产空间清理](references/release-doctor-and-recovery.md#生产空间清理)记录凭据。
- dry-run 生成候选集 `plan_sha256`；apply 必须携带同一 checksum，候选漂移即停止。每张镜像删除前重新核验保护集合和 full-SHA tag，删除不使用 `-f`。逻辑 image size 只作观察，实际释放量只用清理前后同一文件系统的 `df -PB1` 差值报告。

### Release workspace 与 runner 恢复

- `reconcile-vm-preserve` 默认只适用于 validator 前失败；显式 `--failed-stage candidate-build` 仅允许已终止的候选构建失败、生产尚未开始且 VM 原本运行。必须以原始 manifest SHA-256、严格构建失败字段、签名 Gate/候选归档不存在、同 boot/进程身份、VM 单元及 Gate 锁、无在途任务、dev 健康、生产 release/claim 不存在及旧生产镜像/入口/备份证明边界。仅正式入口提交 preserve 证据并最后释放原 owner；保留失败状态、Gate 目录及日志，不清资源、不关机。任何后续阶段或未知现场拒绝，不手工编辑 owner。

- 将 `deploy-start` 预创建的 release 目录视为 workspace 合同，worker 只能安全复用。复用前确认它是普通目录且不是 symlink，并核对 `manifest.json`、`state.json` 中的 schema、release ID、profile 和完整 commit；启动 VM Gate 前要求 `gate/` 完全不存在。
- 遇到 release 目录 `FileExistsError` 且生产阶段仍为 `not_started` 时停止当前 runner，不重复启动同一 release。修复发布资产后必须使用新 commit、新 release ID 和新签名 Gate。
- `wait` 超时或 runner 非零退出只触发只读诊断，不代表可以重试。先执行 `status`；Gate 或 `production-result.json` 尚未生成时不得执行 `reconcile-inspect`，只核对 `runner.json`、`state.json`、committed marker 和受限错误摘要。
- 原本运行的 VM 在 validator 启动前失败且生产完全未开始时，可使用版本化 `reconcile-vm-preserve <release_id>`。该入口持有发布与 VM 身份锁，核对失败 runner 身份、匹配的持久租约、VM 电源/boot ID、远端 Gate 和生产 release/claim 均不存在、无 validator/构建/空间检查进程，并验证 dev 健康和生产入口/备份。只释放失败租约，保持 VM 运行及失败 release 状态；本次启动的 VM、存在 Gate 或生产状态、未知现场一律拒绝，不允许手工编辑 owner。
- VM 空间 dry-run 的 SSH 观察预算为 600 秒；目标源码同步使用不可交互的 300 秒 GNU timeout（10 秒 kill-after），同步失败或目标 commit 仍不可证明时，在枚举/清理前停止。该预算不增加清理次数或范围。
- 生产成功后仍必须执行 `verify-result` 和 post-deploy `doctor`；两者分别确认签名 Candidate/运行镜像、claim/backup units、迁移状态和三节点健康。随后只清理本 release 的隔离临时任务和一次性导入、恢复、诊断材料，保留 PostgreSQL、Redis、`data-dev`、旧 image、Gate、checksum、marker、production-result 和失败证据。独立验证或用户展示保留的 `sub2api-dev:8211` 不属于自动关闭对象，不创建其他展示端口、不删除 VM 数据。启用 `vm_lifecycle` 时再按持久所有权决定是否正常关机；原本运行的 VM 保留，本次启动的 VM 仅在全部成功条件满足后关机。

### 签名资产与 profile 兼容

- validator、Gate signer 或 DR signer checksum 变化时，先在隔离目录完成配套自测，再原子激活同一版本单元。日常更新固定使用 `REQUIRE_EXISTING_SIGNER_KEYS=true`，禁止创建、替换或轮换既有信任根。
- 在备份机分别 bootstrap verifier 与 promoter，并预置当前支持的 profile 目录。Gate v2 profile 242–267 作为历史目录保留，profile 268 是当前目录。profile 195 保留历史单 migration checksum；legacy Gate profile 199、202、206、207、208、209、210、212、213、215、232–241 的 migration checksum 固定按以下方式生成：

```text
jq -cS '.manifest.migration_sha256' | sha256sum
```

- VM signer 必须自测全部受支持的 profile 195、199、202、206、207、208、209、210、212、213、215、232–268；备份机 bootstrap 也必须预创建同一 profile 集合。legacy Gate 集成测试至少覆盖 195/199/202/206 历史回归、207/210/213/234/236 纯继承回归、208/209 成功和错误 checksum 拒绝、212/215/232/233/235/237/238/239 新迁移成功和错误 checksum 拒绝；Gate v2 的 242–268 通过通用 migration catalog、pending plan 和 current-profile 身份测试覆盖。profile 232 必须完整继承 215 的 32 项 map并追加 216–232 共 49 项，同时绑定显式 compatibility version/commit/image；profile 233 在此基础上只追加 `233_upstream_management.sql`，共 50 项并保持版本 `0.1.173-baiyu`；profile 234 仅将应用版本更新为 `0.1.175-baiyu`，完整继承 profile 233 的 50 项 map、checksum 和 compatibility identity，不新增 migration；profile 235 追加 `234_group_model_pricing.sql` 后共 51 项；profile 236 仅将应用版本更新为 `0.176-baiyu`，完整继承 profile 235 的 51 项 map、checksum 和 compatibility identity，不新增 migration；profile 237 追加 `235_group_usage_daily_rollups.sql` 与 `236_group_usage_rollup_timezone.sql` 后共 53 项；profile 238 追加 `237_image_cost_routing.sql` 后共 54 项；profile 239 追加 `238_upstream_account_lifecycle.sql` 与 `239_reconcile_non_grok_video_pricing.sql` 后共 56 项，版本保持 `0.1.177-baiyu`。migration 232 与 239 的数据计划、恢复点绑定、备份表和协调恢复证据缺一不可；migration 233/234/235/236/237/238/239 必须分别验证其 schema 与语义合同。DR evidence 绑定完整 map 的规范化 checksum，不能只绑定最新迁移。测试 Gate 必须由版本化 fixture 或测试过程生成，禁止依赖未版本化 `.tmp` 资产。

### 生产成功与灾备基线

- 常规发布按 `verify-result`、发布后 doctor、适用业务抽验和正常清理收口。生产备份、日备保留、发布前适用的专项或 Full DR/VM Gate，以及已消费发布的后置收口均执行对应合同。
- 另行明确授权版本基线演练后，按[版本基线状态机](references/backup-and-restore.md#版本基线状态机)完成新采集、传输、隔离恢复、独立审阅、签发和晋升。演练未安排时按正常生命周期处理 VM，无需预留 VM、安排续查或自动重试。既有或已启动的演练保留原证据、candidate 和已验证指针，按真实状态单列。

### 一次性收口清单

按顺序完成并留存脱敏结果：release pytest、VM signer integration、profile 195/199/202/206/207/208/209/210/212/213/215/232 DR integrations、`git diff --check`、完整 SHA commit/push、`doctor`、`deploy-start`、`status`/`wait`、`verify-result`、post-deploy `doctor`。任一步失败都先按结构化状态恢复事实，不得跳步或复用失败 release。

## 失败即停止

构建、空间、镜像 ID、传输 SHA-256、VM 连接边界、迁移恢复、备份复制、TLS、健康、认证或真实 IP 任一断言失败，都不得继续生产切换。流式模型请求本次明确为 `not_checked`，不得将其写成通过。容器能启动不等于发布或回滚成功。

### 灾备发布硬门禁

- 先按资产类型选择 checksum 合同，禁止混用：maintenance/release recovery point 的 `bundle.sha256` 固定三行 `artifact.tar.age`、`artifact.tar.age.sha256`、`manifest`；只有版本基线 candidate 的 `bundle.sha256` 固定六行 `artifact.tar.age`、`candidate.tar.gz`、`gate.json`、`gate.sig`、`manifest`、`SHA256SUMS`。两者每行都必须是小写 64 位 SHA-256 加精确 basename，并拒绝额外行、重复名、路径穿越和 symlink。
- 候选目录和晋升 staging 必须用显式 `install` 建立 owner、mode、link count；不要用 `cp -a` 作为安全合同。锁文件、candidate pointer、verified pointer、临时目录和旧 verified 目标都要分别检查 canonical path、权限和 checksum。
- 远端 runner 隐藏 stderr 时，不能凭空重试写操作，也不能为了诊断放宽生产 allowlist。只允许在一次性测试环境启用受控诊断，先从 committed marker、pointer、checksum 和进程状态重建事实，再决定是否继续。
- 测试中的文件集合排序固定使用 `LC_ALL=C sort`（含 `sort -z`），文件集合、字段 allowlist 必须与真实输出顺序和合同一致；测试误报也必须修复后重跑完整集成，不能把“晋升已成功但断言失败”当作未提交而重复晋升。
- bootstrap 的 synthetic evidence 只能验证 verifier、trust 和 signer 安装。独立版本基线演练必须使用唯一 drill ID、真实 candidate checksum，并在 VM 或隔离环境完成解密、镜像 ID、Compose、PostgreSQL、Redis、migration、计数和临时材料销毁。演练已开始但任一验证未完成时，演练状态记为 `partial`。

## 相关文档

- [architecture-and-current-state.md](references/architecture-and-current-state.md)：机器职责、链路、固定路径和带时间的状态快照。
- [change-classification-and-build.md](references/change-classification-and-build.md)：变更分流、完整构建、缓存和镜像身份。
- [dev-validation.md](references/dev-validation.md)：`sub2api-dev` 隔离、迁移前保护和验证。
- [production-deployment.md](references/production-deployment.md)：备份门禁、生产切换、双路径验收和回滚。
- [backup-and-restore.md](references/backup-and-restore.md)：三机备份、恢复点、基线晋升和灾备演练。
- [operations-and-online-status.md](references/operations-and-online-status.md)：只读巡检、状态时效和故障分层。
- [release-doctor-and-recovery.md](references/release-doctor-and-recovery.md)：一键发布预检、生产 bootstrap、committed-state 恢复、分节点验收和 VM 清理边界。
- [release-runner-lifecycle.md](references/release-runner-lifecycle.md)：持久 runner、状态观察、成功验真和 claim-only 恢复边界。
- [known-pitfalls.md](references/known-pitfalls.md)：Windows Git Bash、日志、layout 迁移、重复 runner 和模式选择的已知踩坑。
- [final-report.md](references/final-report.md)：发布、备份、恢复和状态报告模板。

## 官方 0.2.16 迁移与发布合同

官方 0.2.16 合并固定目标为 `4d9ac3e482106d2da3a39fe3e546d8d6801f1cc1`，按目标源码 VERSION 使用 `0.2.16-baiyu`。新增连续 pending profile 267，parent 266，`new_migrations=[292_group_i18n.sql,293_gemini_cached_contents.sql,294_gemini_cached_contents_channel_usage.sql,295_gemini_cached_contents_mutation_lease.sql]`。四项官方 SQL 仅按原字节重编号，293 建表先于 294/295；历史 266 保留 `0.2.15-baiyu`、parent 265 和迁移 291，全部旧 profile、SQL 和 checksum 不回写。Python/Shell、VM/Gate/DR signer、bootstrap、生产、祖先断言、奖励成本 postflight、备份和清理入口共同支持 267，未知 269 拒绝。恢复敏感最终 blob/模式继续分类，未分类变更保持阻断，不新增审阅豁免；本地合并与测试不代表真实 PostgreSQL 升级、VM Gate、旧镜像兼容或生产部署完成。

最低本地验证为 `test_profile267_release_contract.py`、`backend/migrations/profile_267_migrations_test.go`、关联 Group i18n/Gemini 缓存计费与租约回归、完整 release suite、修改 Shell 的语法检查及 `git diff --check`；真实新库/升级库/部分应用和旧镜像兼容另在适用 VM 阶段验证。

## 上游缓存保护发布合同

历史 profile 268，parent 267，版本 `0.2.16-baiyu`，仅新增 `296_upstream_cache_guard.sql`。历史保留 profile 269，parent 268，同版本仅新增 `297_upstream_cache_guard_account_scope.sql`。全部历史 profile、SQL 和 checksum 不回写。Python/Shell、VM validator、Gate/DR signer、bootstrap 自测、生产 context/prepare、祖先断言、奖励 postflight、备份和清理入口共同支持当前274，未知275拒绝。新迁移为事实补当前 Key 身份与跨组索引，保存账号级统一状态，不写余额、计费或错误重试配置，不保存原始请求正文、认证头或凭据。

本地最低验证包括 `test_profile269_release_contract.py`、缓存核心与调度/API 回归、前端设置/状态测试、双语键完整性、typecheck/lint/build、完整 release suite、修改 Shell 语法及 `git diff --check`。本地登记不证明 PostgreSQL 实际升级、旧镜像兼容、VM Gate 或生产上线；恢复敏感最终 blob/模式重新精确分类，未分类继续阻断，不增加新的审阅豁免。长期产品合同见 `.wiki/03-模块指南/14-上游缓存保护.md`。

迁移 297 使用正式 `migration-297-assert.sh` 资产。生产各 phase 保持只读，VM 用绑定隔离数据库的 `pg_temp`/ROLLBACK 验证原字节迁移；pending 与已应用迁移都必须提供 checksum 和 preflight/postflight/vm_semantics/verified_replay 完整签名证据。PostgreSQL 18 的 NOT NULL 目录行不计入三项 PK/CHECK 总数，但各列非空及所有约束类型/validated 仍严格校验。最低回归追加 `test_migration_297.py`、planner/Gate v2 两支证据负例和真实 PG 的 `migration-297-integration.sh`。成功要求拥有的测试库及临时目录已清理，失败原始诊断仅保留 VM root-only；不以这些断言或本地测试豁免完整恢复门禁，不复用旧 helper 字节签出的 Gate。

迁移 297/298 的已安装 public schema 还必须核对原默认值、精确 CHECK/主键/外键列映射及非延迟、validated/enforced 状态；拒绝会改变写入语义的额外 UNIQUE 约束或独立唯一索引，允许不改变唯一性的普通索引。PG18 的 NOT NULL 目录行按独立非空合同验证；真实 PostgreSQL 负例包括默认值、CHECK、主键/外键及独立唯一索引漂移，原迁移字节不改。


## 官方 0.2.17 与 profile 272 发布合同

历史 profile `272` 的版本 `0.2.17-baiyu`、parent `271`、`new_migrations=[]` 保持不变；历史273合同见下节，当前274见末节。签名自测、停机奖励 postflight、migration 297/298/299 的祖先 manifest 校验、备份及清理入口均须接入 272。祖先 helper 仍逐项核对 schema、profile、parent、空新增迁移列表及 catalog checksum，不能只放宽外层 profile guard。

最低本地回归为 `test_profile272_release_contract.py`（实际 jq 校验设置 `SUB2API_TEST_JQ` 为 jq 可执行路径）、历史 profile 合同、完整 `tests/release`、变更 Shell 的 `bash -n` 和 `git diff --check`。新 profile 同时更新允许身份和下一个未知身份负例；既有版本、迁移和 checksum 断言继续冻结。本地验证不代表 VM Gate、实际数据库升级、恢复或生产部署完成。


## 上游账号表性能迁移（profile 273）

普通发布 fast 分支的可选恢复输入初始化修复，已独立审阅固定生产 BASE `8544cef6f5e87f29929465316467b2765350cd52` → `a0f7ca7666ddd2e6485536be7a8ef6696344c0ac`，仅 `release/cli.py` 的同路径 blob/mode：`100644:1005635c3406dc73d42d95a0f19123d1e151b778` → `100644:ce017a5d663037a38b921e427c628b3945e45634`。登记为 `reviewed_vm_preflight_recovery_changed`，仍强制 specialized 当前 helper 的真实隔离恢复与正式 VM Gate；仅把三项可选输入初始化移至 schema 判断前，不改变恢复、清理或信任合同。未来字节/模式、删除、移出、额外敏感路径或基线对象漂移继续阻断；历史登记、profile 和证据不回写。回归入口为 `test_fast_deploy_initialization_review.py` 与 `test_cli.py`，本地通过不证明发布完成。

迁移 298 在 PG18 dump/restore 后的两条枚举 CHECK 允许原定义或实测逐元素 cast 定义的精确二选一，其余 schema 不变量不变；真实回归必须同时覆盖 fresh 与连续 restore 及漂移拒绝。已知旧 helper 的迁移 preflight 失败租约只走显式 `reconcile-vm-preserve --failed-stage migration-preflight`：冻结原提交/validator/assertion、失败和计划证据，证明无 apply/后续产物、probe 已清理、同 boot/owner、原 worker 已退出且生产未开始，双重复验后仅保存独立证明并最后释放 owner。旧分支不扩权，不手改状态；新 helper 重新分类并执行实际恢复、签名、新 Gate 与新 release。详细边界见 `release-doctor-and-recovery.md` 与 Wiki 发布合同。

历史 profile 为 `273`，版本 `0.2.17-baiyu`、parent `272`，仅新增 `300_upstream_health_history_index.sql`。300 以非唯一可重复创建索引 `(upstream_key_id, observed_at DESC, id DESC)` 有界读取每 Key 最近历史，旧读写协议不变。272 的版本、parent `271` 和 `new_migrations=[]` 及全部旧 SQL/checksum 保持不可变；当时下一未登记 profile `274` 拒绝；当前 274 见末节。原始文件 checksum 与 Gate 的 strip 后 SQL checksum分别登记。

本地运行 profile273、全部历史 profile、release suite 和变更 Shell 的语法检查；真实 PostgreSQL 的索引定义/幂等/旧 SQL 读写兼容、健康与质量差分另行验证。上述本地/隔离 fixture 验证不代表 signed VM Gate、旧生产镜像兼容或生产发布。新增 helper blob/模式仍按最终候选分类，不新增恢复目录豁免。长期接口与刷新规则见 `.wiki/03-模块指南/15-上游账号表刷新与质量统计.md`。


## Profile 274 的精确恢复审阅

历史 profile 274 保持 `0.2.17-baiyu`，parent 为 273，仅新增 `301_upstream_cache_guard_admissions.sql`；历史 273 及全部旧 SQL/checksum 保持不可变，登记时未登记的 profile 275 拒绝；历史 profile 281 见末节。

本批实际生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` 到已独审 TARGET `aca670e896ffa0e0e54204f1e6c33c205d5160f5` 的 48 条敏感净差异，按三组显式路径和同路径旧/新 Git blob、文件模式冻结：41 条 profile 兼容接线、5 条 migration 301 Gate 接线、2 条停机奖励 postflight 接线。权威登记为 `recovery_gate.py` 的 `_PROFILE274_COMPATIBILITY_PATHS`、`_PROFILE274_MIGRATION_GATE_PATHS`、`_PROFILE274_POSTFLIGHT_PATHS`；新增 301 helper 的旧状态必须不存在。任何未来字节、模式、删除、改名、额外敏感路径或基线漂移继续阻断，历史登记保持不变。

本批不改变恢复算法、备份格式或信任链，按 `specialized` 执行当前 helper 的真实隔离恢复与新的签名 VM Gate。301 将会话 JSON 的逐请求 admissions 迁出，必须先停止旧写者，只允许 `downtime`，失败采用 `coordinated_restore`；旧镜像健康 smoke 不代表旧镜像可继续写新结构，也不代表可直接回退镜像。VM 的旧镜像健康步骤不豁免，301 仍须有 checksum、preflight、postflight、vm_semantics、verified_replay 证据。

回归入口 `test_profile274_recovery_review.py` 固定 48 条 literal 对象、互斥分组及全部历史登记，并验证每条路径的 blob、mode、delete、rename、BASE 漂移和额外恢复/信任/传输文件拒绝。登记与本地测试不能替代最终 SHA 的完整 release suite、真实专项恢复、生产验真或灾备基线晋升。


### 进程存活身份与构建依赖前置合同

应用 runner、独立插件 runner 与 consumed 发布 finalization 统一使用 `release.process.process_identity`。Windows 显式声明完整 HANDLE 和 Win32 调用类型，使用同一句柄在读取创建时间前后执行 `WaitForSingleObject(handle, 0)`：已终止返回无存活身份，等待超时才允许返回原格式的创建时间 token。保留进程句柄不代表进程仍存活；真实退出码 259 也不能以 `STILL_ACTIVE` 数值推断存活。访问拒绝、等待失败或时间查询失败按未知阻断，取得的句柄最终关闭。Linux 的不存在 PID 和僵尸/退出状态没有存活身份，权限、格式和读取异常继续阻断。三入口不得各自维护弱化实现；finalization 保持既有未知身份错误合同。

五个固定 registry 依赖统一使用 Docker Hub 官方来源：`docker.io/library/node:24-alpine`、`docker.io/library/golang:1.27.2-alpine`、`docker.io/library/alpine:3.21`、`docker.io/library/postgres:18-alpine` 及 `docker.io/docker/dockerfile:1.7`。四个基础镜像的声明与严格证明校验必须同步，旧镜像站引用即使与 pinned ref 自洽也拒绝；不在失败时自动切回镜像站。每个角色仅按 tag 读取一次原始 index，严格校验 JSON、mediaType 和 4 MiB 上限，以完整原字节的长度及 SHA-256 派生 root descriptor，再按该 digest 独立复读并核对原字节。禁止使用 `imagetools inspect --format '{{json .Manifest}}'` 获取描述符：已验证的 Buildx 会先加载全部平台的 config、SBOM、provenance，并重复解析 tag；metadata 阶段不得请求 blob。随后获取唯一 `linux/amd64` 子 manifest，严格核对独立描述符的精确长度、mediaType、原字节 SHA-256 和 config/layer 描述。首个 tag 原字节不裁剪 LF、不重排 JSON；digest 复读仅在独立预期长度加一且末字节为 LF 时允许去除工具追加的一个 LF，文件原生尾 LF 始终参与原始摘要。

准备生产恢复输入前，使用现有 `docker` driver、显式 `default` builder 和 `linux/amd64` 平台完成一次无 `RUN` 的真实 BuildKit solve。最终 scratch stage 从四个基础镜像分别 `COPY /etc/os-release` 并导出核对，所有来源均可达；frontend 通过同一 digest 的 `BUILDKIT_SYNTAX` 被实际执行。config/layer 内容由 BuildKit 的内容寻址校验承担。该检查证明 resolver 和文件物化，不证明后续 apk/npm/Go 下载、编译或镜像站持续可用。

有界只读 proof 绑定 release、完整 commit、Dockerfile/helper SHA、五角色 index/manifest digest 与 config/layer 描述、四份物化文件 SHA，以及 builder、daemon/context/endpoint 的非秘密身份摘要。proof 以 canonical JSON 加 LF 形成 SHA，严格校验后一次绑定 manifest 并纳入 Gate 签名。Gate v2、历史 Gate v1 的新执行和 VM-only 均消费同一合同；发送候选前只复核 proof、源码和实际 builder/platform 身份，不重复 solve，也不重新解析 tag。正式候选通过 `buildx build --load` 使用同五个 pinned ref；调用方只能提供 COMMIT/VERSION/DATE/tag，不能通过后置参数覆盖依赖、平台、builder、Dockerfile 或 exporter。历史签名证据保持原字节，不补字段。

依赖和候选均不自动重试、不切换镜像源、不修改正式 daemon/global 代理。诊断仅返回固定原因码、阶段、角色、已知 HEAD/GET 或 unknown，以及 `retry_count=0`；成功的 5/5 必须同时有一次 solve 的完整 proof。raw metadata、stderr、身份端点和构建日志仅留远端私有目录（0700，日志0600），本地只接收有界白名单 proof。依赖失败与 `candidate_build` 分开记录，未取得正式收口资格时继续阻断；原本运行 VM 的 proof 阶段失败使用精确 `reconcile-vm-preserve --failed-stage build-dependencies`，复核原 worker 退出、同 owner/boot、无候选/签名/生产副作用后保留 VM 并释放租约，不扩宽旧 candidate 合同。


### BuildKit 依赖证明的精确审阅

经独立审阅，本批固定生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` → 实现 TARGET `89e105dc1618e05018a26a8053f5a8b710db8e98`，仅冻结 `release/cli.py`、`gate.py`、`manifest.py`、`supervisor.py`、`vm-build-common.sh`、`vm-only-validate.sh`、`vm-validate.sh`、`vm_build.py`、`vm_only.py`、`vm_validate.py` 十条同路径 Git blob 与模式。权威组为 `_BUILDKIT_DEPENDENCY_REVIEW_PATHS`，理由 `reviewed_buildkit_dependency_proof_changed`；其中两个新 helper 的生产旧状态必须不存在。原 `_PROCESS_BUILD_PREFLIGHT_REVIEW_PATHS` 及全部历史 TARGET 不回写，其他未变化的路径继续匹配各自历史审阅。

本批覆盖五角色 digest 锁、一次真实物化、proof 下载/绑定及签名验证、三入口消费、早期生产快照绑定与严格 proof 失败收口；不修改生产数据恢复算法、备份格式或信任根。最终候选仍须 `specialized` 真实隔离恢复、新签名 VM Gate 及生产验真。`test_buildkit_dependency_recovery_review.py` 固定十项 literal 对象与历史登记，逐项拒绝 blob、mode、删除、移动、BASE 漂移和额外敏感路径。登记不自动学习未来候选，不以目录或祖先关系豁免；本地测试与真实依赖 solve 均不能替代应用构建或生产发布。

### Windows 状态文件快照

应用、插件和 VM 生命周期的可变状态读取、哈希及原字节快照统一使用 `release.atomic` 的共享删除读取。Windows 读取句柄显式允许 READ/WRITE/DELETE sharing，读取和大小检查绑定同一普通文件句柄；显式大小上限继续保留，无显式上限时以该句柄打开时的文件长度限制本次读取，增长超限失败。归档哈希保持分块读取，不能把候选镜像全量读入内存。

Windows 既有目标采用 `ReplaceFileW` 安全替换并保留独占备份，首次创建采用不覆盖目标的原子移动；POSIX 保持原有 fsync、模式及替换合同。成功后先核对新目标和旧备份，再清理本次临时资产。原生调用失败或清理不确定时保留可用的新文件、目标和备份，明确区分写入是否已经提交，禁止吞权限错误、删除目标后重写、自动恢复或重新发布。共享读取不赋予额外权限，也不代替既有 writer 锁、owner 和代际校验。

本地验收必须覆盖真实 Windows 多进程持有旧快照、并发状态观察、备份清理、首次创建竞争、普通不共享删除读者拒绝、错误状态保全及句柄释放；模拟错误不能冒称实际诱发的系统故障。相关字节变化仍须独立精确分类、干净最终 SHA 的回归、新候选及签名 Gate，原失败 release 不复用。

新 runner 的成功终态还须有独占发布的完成见证，绑定 release ID 与 terminal runner 原字节 SHA-256。见证只在状态提交和所有必需收尾成功后发布；缺失、损坏或不匹配时，status、wait 和 verify-result 均拒绝成功。已发布 verified JSON 后发生校验或清理错误也不能绕过该约束。历史 runner 按原 schema 验证，不回填旧证据。

本批精确审阅固定生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` → 实现 TARGET `48d2f9660f51b9037f6875fffcb6e51bb280ce29`，仅限 `_WINDOWS_STATE_IO_REVIEW_PATHS` 的 14 个显式同路径旧/新 Git blob 与模式；新 `worker_errors.py`、`terminal_receipt.py` 的生产旧状态必须不存在，且纳入控制文件敏感性检测。理由为 `reviewed_windows_state_io_changed`，仍强制 specialized 真实隔离恢复及新签名 Gate。历史 tranche 和路径组不变，任一对象、模式、BASE 或额外敏感路径漂移继续阻断；回归为 `test_windows_state_recovery_review.py`。

### 官方镜像来源的精确审阅

官方基础镜像来源变更单独冻结生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` → 实现 TARGET `3dcb4c0de414bfc2165b55722e22599287a20b80`。`_OFFICIAL_REGISTRY_SOURCE_REVIEW_PATHS` 仅接受 `release/vm-build-common.sh`、`release/vm_build.py` 两个精确同路径新 blob 与模式，生产旧状态均须不存在；理由 `reviewed_official_registry_source_changed`。旧 BuildKit、Windows 和全部历史登记保持冻结，未来字节、模式、删除、改名、BASE 或额外敏感路径漂移继续阻断。

源码只变更四个基础镜像前缀，版本、frontend、builder、平台、digest 校验、一次 solve 和三入口合同不变。仍执行 specialized 当前 helper 的真实隔离恢复、新候选和新签名 Gate，不因切源重做 Full DR。获批的 VM 出口维护与发布脚本分离，不授权自动修改 daemon；离线 fixture、官方依赖物化和应用编译各自留证，不能互相替代或当作生产成功。

### 原始 index 解析的精确审阅

独立登记 `_RAW_INDEX_RESOLUTION_REVIEW_PATHS` 固定生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` → 实现 TARGET `32aeb69419151beb04610e7ae4452b955c17bf3e`，仅接受生产旧状态不存在的 `release/vm-build-common.sh`，新对象为 `100644:789b66786b903716d2756b328891688e193ebf33`，理由 `reviewed_raw_index_resolution_changed`。原官方来源两路径、BuildKit 十路径、Windows 十四路径和全部历史登记均保持冻结。

该修复以 tag 返回的完整原字节作为初始内容承诺，再以同仓库 digest 独立复读和逐字节比较确认；不宣称取得独立 tag-header descriptor。三入口继续执行相同 digest 的一次真实物化、specialized 隔离恢复、新候选及新签名 Gate，不因此重做 Full DR。`test_raw_index_resolution_recovery_review.py` 固定精确 literal 对象与历史登记，拒绝未来 blob、mode、删除、移动、BASE 和额外敏感路径漂移；完整最终提交测试与生产验真仍不可省略。


### 隔离 probe 所有权与失败保留的精确审阅

独立登记 `_VM_FAST_FIXTURE_PRESERVE_REVIEW_PATHS` 固定实际生产 BASE `c88f06e57a829438595263d524e02219aa2f5a2e` → 实施 TARGET `85d7274703ad07570403e501ecb9b66c8f0218ea`，仅三条同路径 Git blob 与模式：

| 相对 skill scripts 路径 | BASE 对象 | TARGET 对象 |
| --- | --- | --- |
| `release/cli.py` | `100644:c7b1c9b4bb633a7474bc9761b3d9b4f3a710558e` | `100644:0a28894545be615437e07bc94ae1c4b83cb993ff` |
| `release/vm-validate.sh` | `100755:e45e1bbd9d972f16823b64054646500c91c5ea90` | `100755:840a1eda0a603c13fa9d941edfddbfee46e81d00` |
| `release/vm_fast_fixture_preserve.py` | 不存在 | `100644:b651bbeb4020a740afb504dddb13e606cefeb3f8` |

分类理由为 `reviewed_vm_fixture_ownership_preserve_changed`。完整净 validator 同时包含应用角色恢复对象、配置角色核验和同族失败退出码/输出先持久化修复；新增 helper 是专事故保留收口，不修改生产 PostgreSQL/Redis 协调恢复算法、备份格式或信任根。该 helper 已明确列入恢复敏感文件，不按目录、祖先或事故类型豁免未来变化。

历史各路径集合和登记前缀保持冻结；任何未来字节、模式、删除、改名、BASE、额外敏感路径及新增 helper 旧状态不为空均拒绝，显式 full 不能解除未知变化阻断。`test_vm_fast_fixture_recovery_review.py` 独立固定 literal 对象、逐项负例和当前分类 AST 的唯一登记增量；旧 raw-index AST 在其固定登记提交验真，不把新登记写回历史。最终仍须新完整 SHA、干净推送、新候选、新签名 VM Gate 及生产验真；精确登记与本地/隔离回归不等于发布完成。


## 官方 0.2.18 与 profile 275

历史 profile 为 `275`，版本 `0.2.18-baiyu`，parent `274`，仅新增 `302_enable_gemini_image_generation_groups.sql`。本轮官方目标固定为 `5c185c5c5d4f5e409e2139806e0964ae944e03e8`，目标源码 VERSION 为 `0.2.18`。官方 `246_enable_gemini_image_generation_groups.sql` 只按原字节重编号为 302，不覆盖历史 fork 246 认证会话迁移；历史 274 及以前 profile、SQL、checksum 和精确恢复审阅保持不变。上文当前 274 与未知 275 的叙述是当时历史边界；当时未知 `276` 拒绝；现行边界见末节。

302 只将 Gemini/Antigravity 分组的旧 false 生图开关置为 true，不修改 composite/OpenAI 分组。原始字节 SHA-256 为 `f49b458cfbd52bd17f5bb02e30e3813c8e192e4ae38bce6358713ef65f3874b5`，strip 后 Gate catalog checksum 为 `87267be7ab657173768989e2b0b105c5569c5930a7f1ed124f4cf81e5198297c`，两者分别核验。

275 继续要求 downtime，累计升级可能包含 301，必须保留停旧写者、迁移 297/298/299/301 的精确 manifest/catalog 身份、生产只读断言及 301 coordinated_restore。Python、VM validator、Gate/DR signer、bootstrap 自测、生产 context/prepare、祖先断言、奖励 postflight、备份晋升和清理入口共同支持 275。当前候选构建 Go pin 随官方 go.mod 同步为 `1.27.3`，历史 blob 审阅不回写。

最低本地验证为 `test_profile275_release_contract.py`、`backend/migrations/profile_275_migrations_test.go`、官方 `gemini_image_generation_groups_migration_test.go`、全部历史 profile 和完整 release suite、变更 Shell 的 `bash -n` 及 `git diff --check`。新的恢复敏感最终 blob/模式仍须重新精确审阅，未分类继续阻断，不增加历史豁免；本地合并与测试不证明真实 PostgreSQL 升级、旧镜像兼容、VM Gate、签名恢复资格或生产发布完成。


## 可选图片工具与历史 profile 276

历史 profile `276` 使用版本 `0.2.18-baiyu`、parent `275`，仅新增 `303_group_strip_optional_image_tools.sql`。新字段默认 false；禁图组自动清可选声明，允许组由 strip_optional_image_tools 控制，明确图片请求仍校验。旧 275 及更早 profile、SQL、checksum 与精确恢复审阅不可变；profile 276 继续保留 downtime 和祖先 migration 301 的旧写者退出与 coordinated_restore 合同，全 Python/Shell/signer/备份/清理入口一致，回归 `test_profile276_release_contract.py`。profile 278 为 `0.2.20-baiyu`、parent 277、无新增 migration，保留为历史；profile 279 为 `0.2.21-baiyu`、parent 278、无新增 migration，保留为历史；历史 profile 280 为 `0.2.22-baiyu`、parent 279、无新增 migration；历史 profile 281 为 `0.2.19-baiyu`、parent 280，新增 305/306；未知 282 拒绝。最终敏感 blob 必须新审阅，未分类仍阻断，不以历史豁免或本地单测代替真实隔离恢复与签名 VM Gate。


统一可信度摘要保留历史 profile `280`：`0.2.22-baiyu`、parent `279`、`new_migrations=[]`。历史 279 的版本、parent、Gate、SQL 和checksum不回写；当时的 Python/Shell/signer/备份/清理入口接纳280并拒绝未登记281；历史281及283合同见后续说明。对外摘要与前后端协调切换，旧后台采样写者停止后启用新版；本地定向检查不证明VM Gate或生产发布。


## Profile 281 官方同步合同

历史 profile `281` 为 `0.2.19-baiyu`、parent `280`，固定官方目标为 `a9240d5016c226b341242a8c54a01a8605cbbc72`，版本直接继承官方源码 `VERSION=0.2.19`。历史 280 的 `0.2.22-baiyu` 及全部旧 profile、SQL、checksum 与精确恢复审阅保持不变。官方 247/248 与本地既有迁移冲突，仅将新增 SQL 原始字节重编号为 `305_scoped_admin_api_keys.sql`、`306_group_image_count_billing.sql`，按此顺序纳入 `new_migrations`；不回写本地旧 247/248 或数据库记录。

Python profile、VM validator、Gate/DR signer、自测 bootstrap、生产 prepare/context、祖先 297/298/299/301 manifest 断言、备份和清理入口同步接纳 281，当时未登记282继续拒绝。281 保留 downtime、旧写者退出及 coordinated_restore 合同；新增管理员作用域密钥和分组图片按张计费字段。登记与本地测试不证明 VM Gate、真实 PostgreSQL 升级、生产部署或线上行为；恢复敏感脚本变化仍按最终 blob/模式分类，既有精确审阅和豁免不扩张。

2026-10-29 的 profile 281 验收已完成 VM Gate、停机生产发布、`verify-result` 和 post-deploy doctor；candidate image 与运行 image 一致，VM 未扩容。postrelease capture 及后续 restore/review/sign/promotion 仍未完成，不得把已验证的应用发布写成已验证的灾备基线。

- `305_scoped_admin_api_keys.sql`：原始 SHA-256 `0c4c22f564f276fb305a54cf2d6c4b1a6179d748d5d8b74a3b99676282355bf6`；Gate strip checksum `03445774e2dfad32da9e23279193d1bca02953896bc3d3b8a87ba0b36b6ed577`。

- `306_group_image_count_billing.sql`：原始 SHA-256 `c91d6d31937658e71c68fa3af6a26fc47380f61243a681ac275aeb4706b242ab`；Gate strip checksum `a872dde339b19f311feb5fa6fd85c8ff7b11d69794c35a18e2086d9846b3499c`。

## Profile 282 用户默认分组倍率合同

历史 profile `282` 使用同版本 `0.2.19-baiyu`、parent `281`，`new_migrations` 精确为 `["307_user_default_group_rate_percent.sql"]`。307增加可空的 `users.default_group_rate_percent DECIMAL(20,10)` 与独立的 `user_group_rate_invalidation_outbox`；百分比有限且非负，NULL无默认、0明确免费，单组覆盖优先。旧profile、357份既有SQL、checksum及恢复审阅不回写；历史281仍为parent280和305/306。

Python/Shell/VM validator/Gate与DR signer/备份/清理/祖先297、298、299、301断言当时同步接纳282，拒绝当时未登记的283；该历史合同由profile283继续保留。保留downtime、旧写者退出及coordinated_restore，307的独立outbox避免旧认证worker吞新事件，identity revision防止旧ack删除重建事件；不新增恢复放行或通配豁免。候选仍用Go1.27.3，源码版本不因数据库迁移另增应用版本。

- `307_user_default_group_rate_percent.sql` 原始SHA-256：`43cc403117cc8971ee5e3e3b5eee60c1c927016e959f1cfb802658d644ba9237`；Gate strip checksum：`abbbef25b457f932ef7b8b6bec29336214ae8cba1c5b3446b7ce7f0ce36f6abc`。
- 静态迁移与profile测试核对历史bytes、planner、真实Bash/jq正反例与current-only边界；`userdefaultpg`真实隔离PostgreSQL测试必须提供 `SUB2API_USER_DEFAULT_RATE_TEST_DSN`、`SUB2API_USER_DEFAULT_RATE_TEST_ISOLATED=1`，且库名包含test。缺失或非隔离配置直接失败，不得skip冒充数据库验证。数据库测试覆盖0/NULL/非有限、事务rollback、RPM-only、legacy影子、条件ack/ABA/并发与父删除。
- 登记及本地/隔离数据库测试不表示签名VM Gate、旧镜像兼容、生产部署或真实流量验证；恢复敏感最终blob仍需新分类，历史精确审阅不扩张。

2026-11-05，profile 282 已完成 Full Gate、停机生产发布、`verify-result`、发布后 doctor 和完成收据校验；candidate 与运行 image 一致，claim consumed，共享 owner released，原本运行的 VM 保留 running/preserved。本轮 full 绑定同一目标与 helper 闭包的已签名真实加密恢复及中断续跑证据；不代表整套工具版本资格已完成，也不代表新 postrelease 灾备基线已晋升。阶段耗时与遗留项见上述发布经验。


## 官方 0.2.20 与 profile 283

固定官方目标 `6b4b37db43443b5e88e424fe3c69602cc3810dfb` 的源码版本为 `0.2.20`；历史 profile `283` 为 `0.2.20-baiyu`、parent `282`，仅新增 `308_mcp_oauth.sql`。该文件只对官方 `249_mcp_oauth.sql` 重编号，原始字节与 Git blob `8ba1595a7f61a4f4fc71535862692be84d0ef9b9` 相同；不覆盖 fork 历史249，也不重写历史278的同版本、282的307或任何历史profile/SQL/checksum。

308创建MCP OAuth grants、codes、credentials三表及索引，授权码和访问/刷新凭据仅存摘要；结构与CHECK保持官方SQL原字节。raw SHA-256为 `881ff2e8ecf430202c593c699b1441db1d2196ac2c312d8a3849acb6c97609e5`；Gate strip checksum为 `751a1dcee6108afcecbd580b6e3140cca3480853fecd2174861b02f3a71e54a1`，不得混用。

当时的 Python/Shell/VM/Gate/signer/备份/DR/清理和祖先297/298/299/301合同接纳283，current-only仅283、当时未知284拒绝；继续downtime、旧写者退出与coordinated_restore，不增加恢复审阅豁免。最低合同回归为 `test_profile283_release_contract.py` 和 `profile_283_migrations_test.go`，真实jq/Bash及最终release suite在合并树执行；本地测试不代表VM Gate或生产发布。

## 官方 0.2.21 与 profile 284

固定官方目标为 `530c5e3a4f9c73ca2b0881191d0ef8e0d82c5484`，fork 版本 `0.2.21-baiyu`。新增 current pending profile `284`，parent `283`，Gate schema 2，`new_migrations` 精确为 `309_add_usage_logs_api_key_cost_index_notx.sql`、`310_openai_cache_write_ttl.sql`。官方 249/250 原字节仅重编号；309 保留非事务后缀与无效索引重试清理，310 增加 OpenAI 30m/12h 缓存写入 token 和四个定价表的 nullable 12h 单价。

历史 283 及此前全部 70 个 profile、359 份 SQL、checksum 和精确恢复审阅保持不变；不得复用旧 279 的同名版本合同。所有 Python/Shell/签名/备份/清理入口追加 284、拒绝未知 285，正常 prepare/VM validator 仅允许当前 284。保留 downtime、migration 301 停止旧写者与 coordinated_restore，不增加恢复豁免。最终敏感 blob 仍需重新分类，本地合同测试不代表真实数据库升级、VM Gate 或生产发布。

最低回归包括 `test_profile284_release_contract.py`、`profile_284_migrations_test.go`、migration runner 非事务/无效索引清理、缓存 TTL 写入与定价 roundtrip、真实 jq 祖先断言和完整 release suite。历史 Responses orphan 分配测量隔离已由目标内官方 `2273a5d63` 完整覆盖，测试归官方维护，保留原 fork 提交历史。

## 官方 0.2.22 与 Profile 285

本轮固定官方目标为 `15871f904056f548dd874a1d069ffc6cdf777b78`，fork 版本为 `0.2.22-baiyu`。当前 pending Profile `285` 的 parent 为 `284`、Gate schema 为 2，新增迁移严格按顺序为 `311_group_force_openai_ultrafast.sql`、`312_group_usage_rollup_nonblocking_build.sql`。官方两份 `251_*` 仅原字节重编号；311增加按模型能力门控的强制 Ultra Fast 开关，312使分组日汇总重建登记与发布短锁化，保留无效化水位和过期下界。

全部71个旧 Profile、361份旧SQL、既有checksum与精确恢复审阅保持冻结；历史284仍为 `0.2.21-baiyu`、parent283、只新增309/310。Python、Shell、VM validator、Gate/DR signer、备份和清理入口同步接纳285、拒绝未知286，普通prepare与VM验证仅允许当前285。保留downtime、迁移301停止旧写者与coordinated_restore合同，不新增恢复审阅豁免。Go构建及fork VM依赖pin随官方统一为 `1.27.4`。

最低回归包括 `test_profile285_release_contract.py`、`profile_285_migrations_test.go`、Ultrafast与分组日汇总回归、真实Bash/jq祖先manifest正反例、完整release suite与修改Shell的 `bash -n`。本地回归及登记不代表真实PostgreSQL升级、旧镜像兼容、签名VM Gate或生产部署已完成；未来发布仍按最终blob/模式重新分类。
