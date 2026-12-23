# 运维巡检与在线状态

## 目录

- [运维原则](#运维原则)
- [状态记录格式](#状态记录格式)
- [白名单采集](#白名单采集)
- [Windows 经 中继节点 发布 SSH](#windows-经-中继节点-发布-ssh)
- [日常检查矩阵](#日常检查矩阵)
- [发布前巡检](#发布前巡检)
- [发布中巡检](#发布中巡检)
- [发布后验收](#发布后验收)
- [备份状态](#备份状态)
- [故障分层](#故障分层)
- [证书、入口和磁盘](#证书入口和磁盘)

## 运维原则

本文规定如何检查状态，不重新定义机器角色、IP、端口或目录。拓扑和最近快照以 [architecture-and-current-state.md](architecture-and-current-state.md) 为准。

“当前在线”“健康”“空间足够”“备份最新”都只能表示任务时刻的观测结果。每次发布、回滚、恢复、备份核验或故障排查都必须重新采集，不得复制上一次任务的绿色结论。

## 状态记录格式

每条结果至少包含：

```text
component: 组件或节点角色
environment: 生产节点 | 中继节点 | backup | vm
assertion: 具体断言
result: pass | fail | not_checked
status: healthy | degraded | failed | unknown | not_checked
checked_at: ISO-8601 with timezone
method: 只读命令、HTTP、容器 health 或 checksum
evidence_summary: 脱敏的版本、布尔、计数、大小或错误摘要
freshness: fresh | stale | unknown
```

开始新任务时，历史状态自动变为 `stale`，直到本任务重新核验。无法连接或没有证据时写 `unknown`，不要推断。

## 白名单采集

允许记录：

- 节点角色、主机名、公开 IP、服务名和容器名。
- commit SHA、full-SHA tag、image ID、版本、镜像大小。
- HTTP 状态码、health 状态、迁移名/checksum、计数。
- 文件名、文件大小、mtime、SHA-256、剩余空间。
- service active/enabled、监听端口、证书到期时间。
- `pass/fail/not_checked`、`healthy/degraded/unknown`、时间和脱敏错误摘要。

禁止记录：

- `.ssh.local` 内容、密码、私钥、token、Healthchecks URL/token。
- `.env`、数据库 DSN、Redis 密码、解密后的配置或数据值。
- 完整容器 environment、完整 `docker inspect`、展开后的 Compose。
- `systemctl cat` 原始内容、宽泛日志和可能含凭据的请求体。

## Windows 经 中继节点 发布 SSH

生产节点 的 Windows 巡检和生产发布统一使用 中继节点 中继。固定脚本为：

```text
python .agents/skills/sub2api-production-deploy/scripts/生产节点_readonly_status.py --config .ssh.local
```

运行约束：

- 依赖必须与 `scripts/requirements-readonly-status.txt` 精确一致；缺失或不一致时停止。只允许在获批的本地受控环境预装，生产巡检期间禁止临时联网安装。
- 路由由 `.ssh.local.servers` 与 `.ssh.local.deployment` 决定。发布器先验证配置的 observer 和 target node，再按 `deployment.relay_probe.listen_address`、`listen_port` 及 server 连接信息建立 SSH/HTTP CONNECT；配置漂移或任一路由失败都必须停止。
- 生产节点 命令、SFTP 上传下载、恢复包和镜像传输都复用同一 `SSHRunner.connect` 路由；不得只给 doctor 走代理而让写操作直连。
- 旧本机 `connect.exe` SOCKS 配置仅保留解析兼容，不是当前生产发布路径；当前路由禁止回退到本机代理、直连或 中继节点 8888。
- 使用 PySocks socket 后，SSH host key 仍按 生产节点 原始 `host:port` 从用户 `known_hosts` 校验；未知或不匹配立即停止，禁止 `AutoAddPolicy`。
- 禁止直连 fallback。中继节点 SSH、1080 或 HTTP CONNECT 任一失败均写 `unknown/failed` 并停止发布；不得用公网健康掩盖发布通道失败。
- 脚本只输出固定枚举、HTTP code 和 image ID。任何 stderr、异常详情、host、user、代理 endpoint、密钥路径或原始远端输出都不得进入报告。

代理连接、SSH 认证、内部应用检查和公网 HTTPS 是不同层。某层失败只报告该层，不能用公网 200 掩盖内部未知，也不能用 SSH 客户端错误宣告业务下线。

采集应从源头使用字段级 allowlist，不要先抓完整输出再事后打码。

## 日常检查矩阵

### 生产节点

- Sub2API 容器 health 和实际 image ID。
- PostgreSQL、Redis health 和可连接性。
- Nginx active、证书有效期、`443` 和内部 `configured relay target port` 监听。
- 根文件系统、Docker Root Dir、构建缓存和生产 data 空间。
- `sub2api-backup.service` 与 timer 状态。
- 最近本地加密 artifact 的文件名、mtime、大小和 checksum。

### 中继节点

- HAProxy active/enabled 和版本。
- `sub2api-tinyproxy.service` active/enabled，configured listener 监听在 WireGuard 地址，允许 中继节点/生产节点 WireGuard 对端，并允许 CONNECT 到 生产节点 管理端口；旧 `tinyproxy.service` disabled/inactive 且 legacy proxy port 不监听。
- `80/443/1030` 监听。
- 从外部或允许的检查点验证 中继节点 HTTPS `/health`。
- 确认它没有数据库、Sub2API 容器或备份 artifact。
- 正常发布不修改 中继节点 配置；只在单独获批的运维控制变更中维护 configured relay listener。

### 备份节点

- 最近加密 artifact 和 checksum 是否成对存在。
- 本地/远端 SHA-256 是否一致。
- 可用空间是否达到当前现场阈值。
- `candidate` 和 `verified` 指针是否存在且状态可解释。
- 最近一次真实 PostgreSQL/Redis 隔离恢复演练时间和结果。
- 不执行生产 health 检查，不把备份机当业务节点。

### 本地 VM

- `sub2api-dev` health、实际 image ID 和版本。
- VM 本地 PostgreSQL/Redis 健康。
- `${VM_DEPLOY_ROOT}/data-dev` 存在且没有生产挂载。
- 没有 生产节点 地址、生产 DSN 或生产 SSH 隧道端口。
- Docker Root Dir 在构建/导入前后满足空间门禁。
- 同时检查 Docker Root Dir、containerd 根目录、`/tmp`、源码目录的 `df` 可用空间和 inode；按构建峰值而不是单一镜像大小判断。
- 记录构建缓存、镜像、容器和临时 archive 的分类大小；`du` 和 `docker system df` 仅用于观察。
- 记录 `vm_expansion_status=not_required|required|completed|failed`。扩盘后必须重新执行完整 `doctor`，不能续跑中断阶段。

## 发布前巡检

发布前重新检查：

1. Git 状态、完整 SHA、fork 推送和最终 diff 分类。
2. 应用产物发布检查 生产节点/VM fixed worktree marker、origin、clean 状态；运维资产按分类写 `not_applicable`。
3. 应用产物发布记录当前生产 `pre_switch_image_id` 和可用的 `older_fallback_image_id`；运维资产不伪造镜像字段。
4. PostgreSQL、Redis、应用和入口 health。
5. 备份 service/timer、远端 checksum 和空间。
6. 需要 VM/image 的类别检查 Docker Root Dir、containerd、`/tmp` 和源码文件系统的峰值空间、inode 和回滚预留；导入前后重新采集，不以 image size 加 `2 GiB` 作为唯一门禁。
7. 当前状态均带本次 `checked_at`，旧快照不直接继承。
8. 记录本次 `gate_tier`、`gate_trigger`、预计耗时和完整灾备演练是否到期；`full` 逾期不阻塞普通发布，仅恢复算法、备份格式、信任链变化或真实恢复事故修复未完成当次演练时必须停止。精确审阅的 profile 兼容扩展仍通过专项隔离恢复。
9. 校验恢复 helper 原子 bundle 的完整 commit、文件闭包和 SHA-256；orchestrator、restore、cleanup、reconcile 任一不属于同一 bundle 时停止。

### 三层门禁在线字段

每次发布或恢复至少投影以下白名单字段：

```text
gate_tier: fast | specialized | full
gate_trigger: 脱敏摘要
estimated_gate_minutes: 0-2 | 5-15 | 20-60
actual_gate_minutes: 实测值 | not_finished
full_gate_status: pass | fail | overdue | not_due | not_required | not_checked
last_full_drill_at: ISO-8601 | not_available
next_full_drill_due_at: ISO-8601 | not_defined
recovery_helper_bundle_sha256: 小写 64 位 SHA-256 | not_applicable | not_checked
```

`full_gate_status=overdue` 对普通发布是可见告警，不得伪造为 `pass`；对恢复算法、备份格式、信任链变化或真实恢复事故修复是 blocker，不因 profile 白名单、版本元数据或入口兼容扩展触发。时间预算不是 timeout，runner 是否继续只由结构化阶段、原命令 timeout 和进程状态决定。

## 发布中巡检

- 旧生产容器保持运行。
- 记录 `candidate_image_id`、tag-to-ID、transfer SHA-256 和 loaded ID equality。
- 只更新应用 image，除获批迁移外不重启 PostgreSQL/Redis。
- 不兼容 migration 记录 `writes_frozen=true`，直到验收或恢复结束。
- 任一 gate、checksum、空间、health 或 auth 失败即停止。
- 前台调用超时后先检查原 runner PID 和结构化状态；原进程存活时禁止再次启动 deploy。
- SSH stdout 必须与调用端 allowlist 完全一致。出现 undeclared/missing field 时先复核远端 committed state，不能假设动作失败并重复执行。

allowlist 合同修复必须同时更新远端脚本 stdout、Python allowed set、release asset checksum/manifest 和自动化测试。测试至少覆盖字段完整成功、额外字段拒绝、缺失字段拒绝，以及“远端 marker 已提交但调用端解析失败”不重复写操作。现场只读核验字段限定为目标 committed marker、容器 image/status/health、Nginx、backup units、迁移 checksum 和本次动作的布尔/计数结果。

### 远端失败与超时诊断

- runner 返回非零且隐藏 stderr 时，先按入口能力重建事实：后台发布 runner 读取唯一 PID 和结构化状态文件；同步 SSH runner 不假定存在这些文件，只核对该入口实际具备的 committed marker、pointer、目标 checksum 和受影响服务状态。不存在于该入口合同中的对象不作为阻断项；不得仅凭客户端异常重复执行 bootstrap、晋升、迁移或恢复。
- 诊断脚本必须保持与生产脚本相同的 `set -Eeuo pipefail`、权限和 allowlist；只能在一次性测试根使用临时 `bash -x`/失败命令回显，诊断完成立即清理。生产资产、`.ssh.local`、完整环境、原始 stderr 和 secret 不得进入输出。
- 若远端 stdout 已经包含成功字段但随后 exit nonzero，按“动作可能已提交”处理：先核对现场状态，再修复调用端断言或 allowlist；不能把后置测试误报当成未提交并再次写入。
- 测试脚本的文件集合断言必须固定 `LC_ALL=C` 排序并匹配命令真实输出；任何“晋升成功、测试失败”的组合都要单独记录并修复测试，不能降低现场门禁。

## 发布后验收

逐项记录：

- 应用运行 image ID 和 health。
- 生产节点 direct `/health`。
- 中继节点 `/health`。
- login/auth 不泄露 token。
- Codex streaming 未被 Nginx buffer。
- underscore headers。
- direct/PROXY v2 real client IP。
- 安全 `2 MiB` 未认证请求没有被 Nginx 413 拦截。
- 启动日志没有 panic、fatal、migration、Redis auth 或 DB connection loop。

纯前端发布还需浏览器登录、变更页面、静态资源和 console smoke。

## 备份状态

daily 备份状态至少区分：

- 生成成功或失败。
- 本地/远端同名和 SHA-256 是否匹配。
- 远端空间是否足够。
- Healthchecks 是否配置。
- 最近一次真实恢复演练是否通过。
- 最近一次 `full` 演练时间、下一次到期时间、实测 RTO、helper bundle SHA-256 与是否逾期。

另行明确授权的版本基线演练按以下状态记录。日常发布填写 `baseline_status=not_required` 和 `baseline_blocker=not_applicable`。

```text
candidate -> restore pending -> restore passed -> verified
candidate -> restore failed -> partial，旧 verified 保留
```

candidate 已上传不等于 verified。

## 故障分层

| 现象 | 状态表达 | 处理原则 |
| --- | --- | --- |
| 生产节点 direct 通过，中继节点 未测或失败 | 线路降级或未知 | 不报告生产完全健康，先修复/核验 中继节点 |
| 生产验真通过，独立版本基线演练恢复失败 | 演练 `partial` | 保留旧 `verified`、candidate 和失败证据，停止晋升 |
| 备份成功但无 Healthchecks | 外部告警不完整 | 如实报告，不伪装成完整监控 |
| 旧快照健康但本次无法连接 | `unknown/stale` | 重新建立观测，不继承旧结论 |
| VM 磁盘不足 | `degraded/failed` | 停止构建或导入，不执行 prune 破坏性清理 |
| 流式能力未验证，内部健康 | `not_checked` | 不发送模型请求；继续按 health、迁移、备份和恢复合同判断发布 |
| 发布动作可能成功但 stdout 解析失败 | `unknown` | 从 marker 和现场状态重建事实，修复 allowlist 合同后再继续 |
| active claim 存在且 runner 已退出 | `blocked_reconciliation` | 不重跑 deploy、不删 marker；继续同候选验收或协调恢复并原子收口 |
| 普通发布但 `full` 演练逾期 | `overdue` | 允许继续并明确告警；不能报告灾备基线新鲜 |
| 恢复算法、备份格式、信任链变化或真实恢复事故修复且 `full` 未通过 | `blocked` | 生产前完成完整演练，不得以普通 VM health 或 VM Full 参数代替 |
| recovered release 只有 `verify-result` | `blocked` | 使用独立 `verify-recovery-result`，不得放宽候选验真器 |

## 证书、入口和磁盘

- 证书检查只记录域名、SAN、到期时间和链验证结果，不记录私钥。
- Nginx 检查 `underscores_in_headers on;`、SSE 不缓冲和长超时是否生效。
- 中继节点 检查 HAProxy PROXY v2 到 生产节点 `configured relay target port` 的连通性。
- 生产、VM 和备份机磁盘检查都记录文件系统、总量、可用量和时间。
- 同时记录 Docker Root Dir、containerd 根目录、`/tmp` 的总量、可用量、inode、清理前后 `df` 差值和扩盘状态。
- Docker cache 同时观测大小、创建/最近使用时间和是否可复用；containerd snapshotter 下逻辑共享大小不能当作物理可释放量。发布流程仅允许版本化清理器在空间不足时执行一次 `--all`、`max-used-space=1gb`、`reserved-space=1gb` 的容量有界 BuildKit GC，禁止缺少缓存上限或保留量的无界 prune。
- 生产维护清理另走 `cleanup-production`：记录 verified release、dry-run/apply、`plan_sha256`、full-SHA image/dangling layer 候选与删除数量、migration 证据容器数量、BuildKit policy/record 数和根/containerd 文件系统 `df` 差值。逻辑候选字节不得命名或解释为 reclaimable bytes。
- VM 扩盘必须保存分区表 checksum，确认分区连续后按“扩分区 -> `partprobe` -> 文件系统 resize -> `df` 复核”执行；任一步无法验证即停止。
