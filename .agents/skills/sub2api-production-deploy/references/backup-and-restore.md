# 备份与灾备恢复

## 目录

- [恢复目标](#恢复目标)
- [三机分工](#三机分工)
- [三类恢复资产](#三类恢复资产)
- [每日备份](#每日备份)
- [不兼容迁移恢复点](#不兼容迁移恢复点)
- [Redis 认证与 TTL 对账](#redis-认证与-ttl-对账)
- [受限接收与原子晋升](#受限接收与原子晋升)
- [备份 Unit 维护模式](#备份-unit-维护模式)
- [版本基线状态机](#版本基线状态机)
- [恢复演练](#恢复演练)
- [RPO、RTO 与保留](#rpo-rto-与保留)
- [密钥与告警](#密钥与告警)
- [备份密钥自动准备](#备份密钥自动准备)

## 恢复目标

保护以下内容：

- PostgreSQL 全量逻辑数据、globals、owner、权限、migration 和序列。
- Redis RDB、完整 AOF 目录及其 manifest。
- `.env`、Compose、`data/config.yaml`、模型价格文件、Nginx/证书配置和恢复 manifest。
- 应用 commit、不可变 image ID、镜像版本和所有 SHA-256。

Compose 备份必须保存完整的文件引用闭包：基础 Compose、`.env` 中 `COMPOSE_FILE` 引用的所有 override（包括存在时的 `docker-compose.release-active.yml`）、`include`、`env_file`、本地 config/secret 引用、路径映射、override 缺失标记、选择状态摘要和渲染后的 config checksum。不能只备份一个基础 Compose 文件。

发布恢复点还必须保存 Nginx 受管配置闭包：主配置与 sites-enabled、`sub2api-release-*.conf`、ingress snippet、专用 upstream logrotate，以及 `/etc/nginx/sub2api-release-backups` 中的历史站点快照。缺失的可选资产必须用明确 absent marker 表示，不能把缺失与备份遗漏混为一谈。

备份成功只表示 artifact 已生成并复制；只有在隔离环境中真实恢复 PostgreSQL 和 Redis，才能把版本基线标为 `verified`。

## 三机分工

```text
生产节点
  ├─ 生产 PostgreSQL / Redis / Sub2API
  ├─ 生成本地加密 daily 包
  ├─ 生成发布 recovery point，另行授权演练时才生成版本基线 candidate
  └─ 受限上传 artifact + checksum
             |
             v
${deployment.backup_upload.node}
  ├─ 接收加密 daily 包和版本基线
  ├─ 校验文件名、checksum、空间和保留策略
  ├─ 保存 candidate / verified 指针
  └─ 只向外部隔离恢复环境提供密文，不解密、不承载生产

中继节点
  └─ 做 HAProxy/ACME 线路转发，并可作为发布 SSH/加密产物的受限传输中继；不接收、不保存、不恢复备份

本地 VM
  └─ 可做 sub2api-dev 验证或一次性隔离恢复，不是生产备份副本
```

生产三机不是三份热数据库副本。生产节点 是生产数据源，备份机是加密 artifact 存储，中继节点 是线路机。

解密和真实恢复必须发生在本地 VM 或另一个批准的一次性隔离环境。解密私钥、明文配置、临时 PostgreSQL 和 Redis 都不得进入 ${deployment.backup_upload.node}。

## 三类恢复资产

### 每日加密包

由 生产节点 的 `sub2api-backup.service` 生成并上传备份机。用于日常数据保护和常态 RPO 观测。

### 发布恢复点

后端、数据库、migration、配置或 fork 发布前生成。它必须包含 PostgreSQL、Redis、配置和镜像身份。当前停机发布先在线完成恢复点，再停写并复核迁移条件。正常蓝绿发布保留原在线备份合同。不得为备份重启 Redis、Nginx 或 active 应用。

### 版本基线

日常发布无需新增版本基线。仅在另行授权演练时，按[版本基线状态机](#版本基线状态机)生成包含 image/config 与 recovery point 引用的加密 candidate。完成 PostgreSQL/Redis 真实隔离恢复、独立审阅和签发后，才可原子晋升为 `verified`。

纯前端发布可以免除新的数据库协调恢复点，但不能免除 Compose 备份、candidate image ID 和回滚镜像记录。

## 每日备份

生产的 `sub2api-backup.service` 在既有全局备份锁 `sub2api-backup-global.lock` 下运行 `/usr/local/sbin/sub2api-backup`，脚本来源是 `scripts/daily/backup.sh`。上传目标、专用 SSH key 路径和端口来自仅 root 可读的 `/etc/sub2api-daily-upload.json`，省略端口时使用 22。

1. 核对当前 active 槽位、容器身份及 Nginx 和应用健康。新发送器在生产归档文件系统核对 1 GiB（`1073741824` B）最低余量。整个备份期间应用、Nginx、PostgreSQL 和 Redis 保持在线。
2. 在线采集配置和 data，复制前按文件实际分配粒度预留。取得 PostgreSQL 的调度 outbox 清理锁后采集并校验 Redis RDB。根据 Redis 已用内存估算容器临时文件上界并设置文件大小上限，按实测 RDB 字节数复核生产归档盘后再复制。导出 PostgreSQL 只读事务快照并释放调度清理锁，数据库 dump 和元数据查询共用该快照，globals 独立读取。PG dump 逐块检查待写分配量，包内声明 `backup_capture=online` 和 `cross_store_writes_frozen=false`。
3. 在私有临时目录生成并校验 `SHA256SUMS`。暂存树仍在盘上时先算 tar 和 age 封装的并存峰值，再用已登记的生产 recipient 加密，密文流逐块复核可用空间后落盘。生产包写入 `/opt/sub2api/backups/automated`，退出时清理临时文件。
4. 新发送器在上传前发出 `check scheduled-v1`。收到精确的 `READY scheduled-v1 1073741824` 后，用 `upload scheduled-v1 <name> <sha256> <size>` 上传。复验本地 SHA-256、余量和在线状态后，用 `confirm scheduled-v1 <name> <sha256> <size>` 确认，再核对在线状态。两份收据都必须匹配文件名、摘要和字节数。新帧使用 1 GiB（`1073741824` B）备份余量，已包含上传余量。只有探测收到旧接收器约定的明确拒绝，才按原 5 GiB 门槛使用 `upload scheduled` 和 `confirm scheduled`。
5. 确认通过后，仅轮换 `sub2api-YYYYMMDDTHHMMSSZ.tar.age` 格式的生产包，保留最新两份。带 release ID 的资产在轮换范围之外。上传或确认失败时保留生产副本和旧包，输出失败阶段。

备份机唯一受限入口为 `/usr/local/sbin/sub2api-backup-receiver`，脚本来源是 `scripts/daily/receive.py`。`upload baseline` 转交既有的 `/usr/local/libexec/sub2api-backup-receiver-legacy`。发布传输继续支持历史 `upload daily` 和[受限 release-v2 接收](#受限接收与原子晋升)，两者均不触发日备轮换。

`scheduled-v1` 和旧 `scheduled` 分别按对应策略，在 retention 锁下验真。上传时核对待写空间、密文头、字节数和 SHA-256，再发布成对的密文与 `.sha256`。`scheduled-v1` 按实际分配粒度预留密文、校验文件及暂存目录，写入时复核剩余分配。确认时重新读取同一对文件并核验内容，复用由 `release/backup-retention-clean.sh` 安装的 `/usr/local/libexec/sub2api-daily-retention`。新帧传入 `MINIMUM_FREE_BYTES=1073741824`，旧帧沿用原门槛。清理计划绑定本次名称与摘要，确认该包为最新一组后，同一 `plan_sha256` 才允许 apply。备份机保留该组，旧包按[备份机容量清理合同](#备份机容量清理合同)处理。

接收端使用 Python 3.11 或更高版本。调度清理按顺序独占晋升锁和 retention 锁，二者均由 root 持有，单链接。对 `.release-promotion.lock` 仅给受限上传用户添加读取 ACL，权限显示为 `0640`，所属组无读取权。`.backup-retention.lock` 使用 `0644`。正式发布期间继续冻结生产定时备份。新发布的暂存目录位于 `releases`，与 `daily` 隔离。

手工触发时记录起始时间，先确认 service 未运行且 timer 未正在激活。服务成功后，核对新包 mtime 晚于起始时间、异地同名密文与校验文件存在、本地及异地 SHA-256 相同。结果只记名称、字节数、mtime、摘要及状态。若 `/etc/sub2api-backup.env` 未配置 Healthchecks URL，报告 `backup completed, external alerting incomplete`。

回归入口为 `test_daily_backup.py`、`test_daily_receive.py` 和 `test_backup_retention_clean.py`，分别覆盖在线采集与失败保留、协议和接收校验、同摘要清理。现场验收以实际服务退出状态、健康检查和异地同摘要收据为准。

旧的 `backups/latest` 流程已废弃。中继节点只承担到生产节点的加密传输。

## 不兼容迁移恢复点

签名资产包含 `stop-downtime.sh` 时，按以下顺序执行。历史签名只有 `downtime.sh` 时仍按先停写再备份的旧证据验真。

1. `freeze` 仅冻结备份任务并保存旧槽位、容器、镜像、配置及迁移清单。业务保持在线。只用已验证不会重启服务的备份入口。
2. 采集前取得调度器的 `scheduler_outbox_cleanup` 清理锁，允许业务写入和消费，防止待重放事件被提前删除。先取 Redis RDB，记录 `redis_started_at` 和采集前后调度水位。再由 PostgreSQL 只读事务导出快照，立即释放清理锁，记录 `postgres_snapshot_at`。`pg_dump --snapshot`、核心表计数和内容摘要、迁移与数据库元数据共用该快照。集群 globals 独立读取，序列只作水位上界。配置与 data 在线复制并记录 `files_copied_at`。跨存储没有原子快照，回执应为 `backup_capture=online`、`cross_store_writes_frozen=false`、`traffic_preserved=true`。
3. 按签名资产选择备份协议。`release-v2` 在采集前完成受限握手。校验并封存本地 tar 和 age 后上传同一密文，只有密文发送可以在采集脚本内重试。收到精确回执后记录 `backup_completed_at`。主控失联先核对本次完整回执，禁止重跑采集。异地晋升必须验证 release、checksum 与剩余空间。失败时保持旧服务在线，按原合同恢复备份任务并收口，证据不明保留 claim。
4. `backup_verified` 后核对回执与本地恢复点，记录 `drain_started_at`。持久化本次排空意图后只发一次 Nginx QUIT。入口在 600 秒内须确认 `inactive`、无残留 Nginx 进程、排空中的 worker 和已建立的应用连接均为零。追平 outbox 后重验入口和写者，记录容器 ID、镜像和启动时间。按完整容器 ID 优雅停止，Docker 不设强杀倒计时，客户端最多等 65 秒。确认正常退出，无其他应用写者、PostgreSQL 客户端或预备事务及额外 Redis 客户端，复核调度水位，记录 `stopped_at` 与 `writes_frozen=true`。超时或观测不明停止发布。
5. 迁移前在锁内重验同一容器、退出证据、槽位、配置、镜像、迁移清单、停写状态和晋升回执对应的本地 tar、age。生产数据计划基于停写时的实时数据。正常升级与应用回退均保留 PostgreSQL、Redis 和 data。

仅在确认现库无法修复且获独立灾备授权后，才协调恢复 PostgreSQL、Redis、配置、data 和 `pre_switch_image_id`。各自快照至排空停写间的写入可能损失。恢复后核对 PostgreSQL 计数与摘要，Redis 初始水位须位于采样区间内且不领先数据库序列，旧应用启动后须追平快照及当前 outbox，方可恢复入口。尝试公开后禁止直接套用本恢复点。

生产机只保存加密 recipient，不保存解密私钥。`local_restore_point_ready=true` 对应的临时明文 tar 不上传异地、不进入 Git 或日志，发布成功清理明文状态时必须销毁。长期保留的恢复资产仍为加密包。禁止让生产 `restore.sh` 依赖不存在的解密私钥。

### Compose 恢复合同

恢复启动前必须在临时目录恢复 `.env` 和完整 Compose 文件集合，不继承宿主机的 `COMPOSE_FILE`，也不依赖部署目录残留文件。显式渲染：

```text
docker compose -f docker-compose.yml [-f docker-compose.release-active.yml] config --format json
```

必须满足：

1. `COMPOSE_FILE`、override 存在/缺失状态和恢复点摘要一致。
2. override 不存在时有经过校验的 `no-release-active-override` 标记。
3. 渲染后的 `sub2api` image、volumes、ports、network 和关键环境摘要与恢复点一致。
4. Compose 渲染 image、`docker inspect` 运行 image 和恢复点 image 三者一致。

`.env` 恢复后不得无条件删除它引用的 override；状态不明时停止，不得先启动后判断。

## Redis 认证与 TTL 对账

Redis 恢复时不能假设密码位于环境变量。先从目标 Redis 容器的受限启动参数中解析 `--requirepass`，通过一次性进程的 stdin 传给 `redis-cli` 或恢复 helper；密码不得进入命令行参数、stdout、状态 JSON、日志或报告。解析不到密码、出现多个冲突参数或认证失败时立即停止。

恢复验收必须同时记录以下脱敏计数：

```text
redis_backup_dbsize
redis_backup_expiring_keys
redis_restored_dbsize
redis_restored_expiring_keys
```

Redis 会惰性清理已经逻辑过期的键，恢复后 `DBSIZE` 与 TTL 键数不保证同步下降。恢复验收必须满足以下单调不等式：

```text
redis_restored_dbsize <= redis_backup_dbsize
redis_restored_expiring_keys <= redis_backup_expiring_keys
(redis_restored_dbsize - redis_restored_expiring_keys)
>=
(redis_backup_dbsize - redis_backup_expiring_keys)
```

第三条保证备份中的永久键没有丢失；前两条允许备份生成与隔离恢复期间自然过期及惰性清理。该判定不能替代 artifact checksum、`redis-check-rdb`/AOF 完整性、认证来源、Redis 启动、`PING` 和 keyspace 可读性。任一计数缺失、为负数、类型错误、永久键减少或单调不等式不成立时，`redis_ttl_reconciliation` 必须为 `fail`，旧 `verified` 基线保持不变。

### 完整灾备的确定性 TTL 边界

完整灾备不能依赖生产快照中恰好还有待惰性清理的过期键。解密、PostgreSQL 复核、Redis 加载和健康延迟均可能已消耗全部短 TTL；重新捕获快照也不能保证现场自然删除。新版完整灾备测量在原 Redis 字段之外同时增加 `source_observation` 与 `boundary_probe`，两者缺一、字段未知、类型错误或身份不符均拒绝；旧字段集继续使用原严格验证分支，旧签名证据不改写。

- `source_observation` 只观察恢复的真实数据：同一 Lua 中 SCAN 前后分别读取 DBSIZE 与 expires，非零数据库有键时拒绝。`restored_dbsize`、`restored_keyspace_keys` 和 `restored_expiring` 均来自 SCAN 后同刻计数；SCAN 前后总键减少必须等于 TTL 键减少，恢复永久键数必须与备份精确相等。自然删除可以为零，甚至备份和恢复均无 TTL；`lazy_expiry_observed` 如实记录真实 source 是否发生自然删除。
- `boundary_probe` 使用同一隔离 Guest/Docker Engine 内、与实际恢复 Redis 同一不可变 image 的独占随机容器。容器为 network-none、只读 rootfs、`/data` tmpfs，无宿主绑定、端口和 volume；只有该 canary 允许关闭主动过期。写入一个永久 sentinel 和一个 2000ms TTL sentinel，真实等待至少 2200ms，再用原子 Lua SCAN 观察 `2/1 -> 1/0`，核对 TTL 缺失与永久 sentinel 前后 SHA-256 相同。实际删除容器且 inspect 确认不存在后，才能记录清理成功。
- 两项测量绑定 drill、release、Guest engine、rootfs 和实际 source image，使用真实时间及计数；canary 明确 `production_source=false`，不得把其计数或成功布尔覆盖真实 source。探针失败、超时或清理不明保持阻断，旧失败现场保持不变。
- 旧 schema-1 基线签发/晋升的 Redis TTL 差值等式保持原样；新版用真实 source 的同刻计数满足它，不借 canary 放宽等式。完成源码修复仍须新的提交、helper/授权、完整灾备、独立签名和 VM Gate；单独探针成功不能视为完整灾备或生产发布通过。

## 受限接收与原子晋升

签名 manifest schema 2 中 `maintenance/release/backup.sh`、`backup-upload.sh`、`promote-backup.sh` 的 SHA-256 与本地实字节和协议标记共同决定是否使用 `release-v2`。容量策略由签名 helper 闭包版本决定。新闭包选择 `production-backup-capacity-v1`，生产和备份最低余量分别为 1 GiB（`1073741824` B），备份的 1 GiB 总额已包含上传余量。历史签名闭包按原工具、原预算和原验签合同执行。profile 编号不能单独切换协议或容量策略。混用资产、助手摘要漂移或握手失败即停，禁止回退 `upload daily`。

`daily/backup.sh`、`daily/receive.py`、`daily/release_transport.py`、容量策略、受管安装入口及 `release/production_recovery_points.py` 的恢复敏感变更沿用 `full` 分类、独立恢复演练和签名审阅。手工指定 `full` 不能代替审阅。历史签名证据按原合同验真。

### 接收端准备顺序

1. 先核对备份机 Linux、Python 3.11+、`/proc/self/fdinfo` 和 `renameat2(RENAME_NOREPLACE)` 支持。`/srv/sub2api-backups` 及 `releases` 由 root 所有，组和其他用户不可写。`daily` 仍归非 root 受限上传用户，权限 `0700`。预置[两把锁及其权限](#每日备份)，保留既有 `scheduled`、`upload daily` 和 `upload baseline` 入口。
2. 在备份机先安装 `/usr/local/libexec/sub2api-release-transport-capacity-v1`，保留旧 `/usr/local/libexec/sub2api-release-transport-v2`。两个助手均为 `root:root 0755` 的普通单链接文件，父路径由 root 控制，禁止符号链接。按受信完整提交的 Git blob 原字节计算 SHA-256，并用相应版本的接收器、`backup-upload.sh`、`promote-backup.sh` 及安装后的目标文件逐一核对摘要，任一不符即停。核对 `daily` 属主对新助手的非交互 sudo 权限，sudoers 中该命令必须显式限定空参数 `""`，不得准许任意参数、`--promote`、解释器或 shell。保留 `SUDO_UID` 及标准输入原字节。核对原日备轮换器支持 `MINIMUM_FREE_BYTES`。
3. 在备份机使用 `visudo -f /etc/sudoers.d/sub2api-backup-capacity-v1` 安装受限授权。该文件为 `root:root 0440)，只含下方一行，将 `<upload-user>` 替换为 `daily` 的实际属主。先校验全局 sudoers，再更新唯一强制命令 `/usr/local/sbin/sub2api-backup-receiver`。安装器复核该文件原字节、全局语法、指定账户可无参调用两代助手，且带 `--promote` 受拒。最后更新生产 `/usr/local/sbin/sub2api-backup` 发送器，再启动使用匹配签名资产的发布。两端更换脚本时核对原字节及 `root:root 0755`，保留同目录的 `.<basename>.before-capacity-v1` 原件和 `.<basename>.capacity-v1.receipt` 安装记录。

```sudoers
<upload-user> ALL=(root) NOPASSWD: /usr/local/libexec/sub2api-release-transport-capacity-v1 ""
```

将完整目标提交的受信 Git 原字节暂存到两端的私有目录，以下 `$scripts` 指向该提交的 `scripts` 子目录。按所注节点依次执行，同一批次先完成独立 Full DR 和审阅签名。安装器在备份机依次持晋升锁和 retention 锁，在生产机依次持 production-release 锁和全局备份锁，再确认无活动 claim。外层排除并发发布，安装命令自身取得这些锁。正式发布在生产写入前重新核验两端受管资产，脚本混装或摘要漂移即停。

```bash
# 备份机，先安装助手，再按上文安装并校验空参数 sudoers。
python3 -I -B "$scripts/release/install_backup_capacity.py" backup-helper "$scripts"
python3 -I -B "$scripts/release/install_backup_capacity.py" backup-receiver "$scripts"
# 生产机，备份机接收入口验真后执行。
python3 -I -B "$scripts/release/install_backup_capacity.py" production "$scripts"
```

回退前先对账未决上传和晋升结果，确认当前运行不再要求新协议。生产执行 `production "$scripts" --rollback`，随后备份机执行 `backup-receiver "$scripts" --rollback`，均通过同一个安装器。原 `release-v2` 助手保留原位，新暂存目录按原版本核对。

### 一次生成与传输

`backup_upload_init` 在全局备份锁内、采集前完成下列握手。`minimum` 是签名闭包对应的备份总余量，新版本为 `1073741824` B，已包含上传余量。历史 `release-v2` 闭包按 profile 最低容量加 512 MiB。`next_daily` 单独预留，两个容量字段都使用十进制字节。响应必须精确匹配相应助手的摘要、仅有一个末尾换行且退出码为零。

启用前核对发送端与受限上传脚本的超时约定。握手和每次发送前都须从同一截止时刻计算剩余秒数，以 `RELEASE_TRANSFER_TIMEOUT_SECONDS` 约束整次 SSH 调用。等待和重试消耗同一预算，不能只限制连接时间或重置整段时限。预算耗尽、字段无效或回执不明时不得推断成功。该值只在发送端使用，不增加远端协议字段。

```text
check release-v2 <release_id> <minimum> <next_daily>
READY release-v2 <release_id> <helper_sha256>
upload release-v2 <release_id> <name> <sha256> <size> <minimum> <next_daily>
OK <name> <sha256>
```

- 停机或蓝绿在线备份的采集标识固定为 `<release_id>-1`。在 `backups/release-state/<release_id>` 私有目录中只生成一次 tar。源文件校验、tar 内容及成员双向比较、同步落盘和校验通过后才能移除采集工作目录。仅对这份 `recovery-point.tar` 加密一次，发布 `recovery-point.age` 和各自校验文件。生产不另写 `automated` 发布副本。`artifact` 是 `sub2api-<release_id>-<UTC>.tar.age` 语义名，`transport_artifact` 是 `sub2api-YYYYMMDDTHHMMSSZ.tar.age`，两者对应同一密文。
- 采集脚本只允许在同一锁和执行预算内重试上传，首次失败后依次等待 5 秒、15 秒，合计最多三次。每次复核文件身份、摘要、recipient、快照元数据和在线状态，从头发送同名、同长度、同 SHA-256 的原密文。回包丢失不重新采集、打包、加密或换名。主控失联后核对 `backup-result`、`backup-transfer` 及校验文件。正常返回或对账成功后，传输次数和 tar 长度单记 `backup_transfer_verified`，不扩展长期五件集合。
- 受限入口校验助手身份后只转交标准输入。助手再验调用 UID、帧、age 头、长度、EOF 和摘要，依次独占晋升锁及保留锁。在 `releases/.upload-<release_id>` 内写入私有临时文件。未完成时按原请求核对已落盘前缀，仅续写余量。已完整接收或已晋升的重传仍须读完输入并复验现存四件。拒绝冲突、异常链接、跨挂载或暂存与目标并存。残留目录需对账，不得手工覆盖或先删后试。
- 另由受信 root 晋升脚本核对助手并调用 `--promote <release_id> <name> <sha256> <size> <minimum> <next_daily>`，标准输入为空。锁内复验后在同一挂载上无覆盖改名为 `releases/<profile>/<release_id>`，同步父目录并回读文件身份、摘要及实余空间。已有完全相同目标只复验。禁止向上传账号授权晋升。独立异地加密副本和本地协调恢复点都必须保留，晋升成功仅证明收存完整。

### 独立演练 Guest 临时存储

经独立授权的发布前 Guest 可用 `guest_restore_capacity` 显式选择 `guest-private-temporary-storage-v1`，配置同时固定剩余待写预算 `required_free_bytes` 及分配单位 `allocation_unit`。原始密文已经复制到本轮私有 `/opt/sub2api-full-recovery-input/artifact.tar.age`。解密并核验完整档案后，只在同挂载、同设备、root 私有父目录下，通过 Linux `RENAME_NOREPLACE` 将 Guest 副本移到本轮状态目录的 `recovery-point.age`，复核 inode、单链接、所有者、权限、大小和签名授权中的密文 SHA-256，再同步两个父目录和校验文件。本机和 VM 外层原件继续留存，未匹配该授权分支的演练继续执行原操作。

发布前生产基线采集可以启用 `full-dr-capture-v1`。调用方持既有生产发布锁，传入 `CAPTURE_CAPACITY_POLICY`、`CAPTURE_CAPACITY_DEVICE`、`CAPTURE_CAPACITY_BLOCK_BYTES`、`CAPTURE_CAPACITY_BOOT_SHA256`、`CAPTURE_CAPACITY_SAMPLE_NS`、`CAPTURE_CAPACITY_PEAK_BYTES` 和 `CAPTURE_CAPACITY_REQUIRED_INODES`。采集助手在拿到全局备份锁后、建工作目录及导出前复核同设备、分配单位、可用字节及 inode。路径涵盖系统根、Docker、containerd、发布目录、工作根、输出目录、PostgreSQL 数据和 WAL，以及 Redis 可写挂载及 RDB 临时落点。PostgreSQL 必须使用默认表空间，临时排序文件留在当次工作目录。预算样本必须属于当次启动且至多 300 秒前，实际可用量至少覆盖待写峰值及 1 GiB。成功的采集收据附带 `capacity_recheck` 实测值。导出独立核算并在同等互斥下检查。既有调用省略整组输入以继续原合同。

首次正式 `restore.sh` 前，Guest 先完成恢复准备和重启上下文核验，读取归档 Compose 摘要、迁移清单与核心行数，再确认本轮 `source-inventory` 的 inode、挂载及独占文件树，移除并同步父目录。明文 tar 保留给正式还原和已有中断复验。发生目录替换、跨挂载、目标已存在、校验错误或中断时停止，保留现有证据。恢复收口复验该临时目录仍不存在。

Guest 写出只读动作收据 `guest-temporary-storage.json`，按演练、release、目标提交、helper 闭包、rootfs 和 boot 身份关联密文移动、临时提取清理、分配字节和首次还原前的实测余量。外层在销毁 Guest 前另存收据。验收须用同一最终提交核对外层密文摘要、Guest 记录及真实恢复阶段的同盘余量，独立审阅后才可依实测调整峰值估算。正式恢复阶段的检查点、中断续跑和签名审阅仍使用原合同。

执行要求：

- 上传前先核验 receiver 实际允许的 transport class 和文件名；不得反复用不被接受的 release 名碰撞接口。
- maintenance 输出同时记录 transport name、release name 和 SHA-256，但不得记录 secret。
- maintenance/release recovery point bundle 必须精确包含 `artifact.tar.age`、`artifact.tar.age.sha256`、`manifest` 和 `bundle.sha256`；其中 `bundle.sha256` 固定三行，按该顺序逐项校验。
- 版本基线 candidate 使用独立合同：bundle 必须精确包含 `artifact.tar.age`、`candidate.tar.gz`、`gate.json`、`gate.sig`、`manifest`、`SHA256SUMS` 和 `bundle.sha256`；其中 `bundle.sha256` 固定六行，按前六个文件的顺序逐项校验。
- 两类合同都必须逐行校验精确 basename、64 位小写十六进制和实际文件 SHA-256，并拒绝额外文件、重复字段、symlink 和路径穿越；禁止把三行与六行合同互换，也不能简化为只校验 artifact 的单行 sidecar。
- artifact、checksum 和 manifest 全部在 staging 中验证后，在同一挂载用一次目录 rename 原子提交，禁止逐个移动 artifact/checksum。
- 已存在目标只有在 exact-content 校验完全一致时才视为幂等成功；冲突目标立即停止。
- 原子提交后，stdout 断开等报告错误不能把已经提交的状态伪装成未提交；最终报告从现场重新核验 bundle。

### 晋升测试与诊断合同

- 测试 candidate 必须用 `install` 显式设置 root owner、目录 `0700`、敏感文件 `0600/0400`，并保留真实六行 bundle；`cp -a` 产生的权限或 link count 不得作为生产合同。
- 集成测试必须同时覆盖所测资产对应的三行或六行 bundle 逐项匹配、锁 symlink 拒绝、candidate/verified 冲突、失败保留旧 verified、成功重放和临时文件清理。文件集合排序必须固定 `LC_ALL=C`（二进制安全路径使用 `LC_ALL=C sort -z`），避免不同 locale 造成真实晋升成功后的测试误报。
- 结构化 SSH runner 的 stderr、stdout 和字段集合是接口合同。失败诊断只能在临时测试根启用，不能把原始远端日志、环境或 secret 带入报告；只允许按原身份执行有界幂等复验，禁止因 stderr 被隐藏就重新生成或覆盖资产。

## 备份 Unit 维护模式

当 unit 文件位于 `/etc/systemd/system` 时，`systemctl mask --runtime` 只写 `/run`，不能可靠覆盖 persistent unit。停写维护必须使用经过审计的 persistent mask/restore 流程：

1. 修改前严格校验固定 state root、直接子目录、canonical path，并拒绝 symlink 和 `..`。
2. 先快照全部 unit 文件及 `is-enabled/is-active` 状态，生成并验证 checksum，再修改 systemd。
3. 同时 stop 所有相关 unit，把 persistent unit 替换为 `/dev/null`，`daemon-reload` 后验证 inactive + masked。
4. mask 任一步失败时恢复全部原文件和原状态；恢复失败时必须 fail-closed，重新 mask，不能留下混合状态。
5. restore 前验证 snapshot、marker 和全部文件，任一步失败时重新 mask，使同一 state 目录可重试。
6. committed/restored marker 只在全部验收后原子写入；重复调用必须做现场幂等验收。

禁止手工分步删除两个 unit、禁止无快照 unmask、禁止在备份完成前恢复 timer。

## 版本基线状态机

当前完整恢复审阅发布使用独立的每次 release recipient：签名 Gate 中
`recovery_gate.full_recovery_evidence.payload.source.approved_recipient_sha256`
约束公开 recipient，`approved_identity_sha256` 约束本机持久 identity。
执行器自动取回匹配 identity 并自检，只把公开 recipient 写入该 release 的
`backup-recipient.txt`；正式 `backup.sh` 再次核对指纹，显式用于本次备份。
这不改变 daily recipient，也不把解密 identity 复制到生产或备份机。

下列版本基线步骤仅用于另行明确授权的演练。日常发布完成生产验真、适用业务抽验和正常清理后收口。

停机发布的四文件恢复点晋升，与版本基线的七文件 candidate 是两个合同。
`full-recovery-capture.sh` 在停机切换完成、candidate 已成为运行镜像后，以
`CAPTURE_PURPOSE=postrelease`、同一正式 `RELEASE_ID` 和
`EXPECTED_PRE_IMAGE_ID=<candidate_image_id>` 新建加密恢复点；其 receipt 必须记录
`capture_purpose=postrelease`、`captured_image_id`、artifact 字节数和
`cross_store_writes_frozen=false`。将该 artifact、receipt、已验签 Gate、Gate 签名和
candidate 归档放进私有 staging 后执行
`stage-dr-baseline-candidate.sh <release-id> <private-input-dir> <artifact-sha256>`。
脚本拒绝旧四文件 pre-switch 恢复点、image/Release 不匹配或 receipt 缺失，只组成新的
candidate；不会更新 `verified`。随后使用 `full_recovery_drill.py` 在隔离 Guest 中真正
解密和恢复本次 release 资产，并在同一 Guest 加载 Gate 绑定的 candidate 镜像。恢复旧
镜像成功不能替代 candidate 镜像加载观察。

`python -m release.postrelease_baseline build-evidence` 验证本次独立签名完整恢复
报告、精确 candidate bundle、同 Guest 的实际 image-load receipt 及审阅摘要，
再输出旧 signer 要求的 schema 1 证据；不能使用 Gate 前的另一个 capture 冒充
发布后的资产恢复。若旧晋升器要求的 Redis TTL 差值等式不成立，保留旧 verified，
不得把当前永久键下界不等式强行映射成旧合同成功。完成后用该模块的
`sign-promote` 子命令调用既有 signer 和 `promote-dr-baseline.sh`，签名存在时先验真再续跑。
配置型 profile 签名前须保留该 release 在 VM `/opt/sub2api-deploy/release-gates/<release-id>/output`
的 `gate.json` 和 `gate.sig`。签名器在签署 DR 证据前核对 Gate 签名、候选镜像、归档和迁移摘要。生成 key、candidate staging、单元测试或来源解密本身均不是基线晋升证明。

```text
candidate-created
  -> encrypted-and-checksummed
  -> uploaded-as-candidate
  -> isolated-restore-started
  -> PostgreSQL-restored
  -> Redis-restored
  -> manifest-and-counts-verified
  -> temporary-material-destroyed
  -> atomically-promoted
  -> verified
```

执行要求：

1. 在 生产节点 创建唯一命名的加密 candidate。
2. manifest 必须包含 `candidate_image_id`、恢复点引用、版本和 SHA-256。
3. 上传到备份机的 `candidate` 名称，不覆盖当前 `verified`。
4. 在本地 VM 或另一个批准的非生产、非 中继节点、非备份机的一次性隔离环境拉取并解密 candidate。
5. 加载镜像，loaded image ID 必须等于 `candidate_image_id`。
6. 把配置恢复到临时目录，逐项验证 manifest checksum。
7. 使用版本匹配的临时 PostgreSQL 创建空库，执行 `pg_restore --exit-on-error`，按需恢复 globals/owners，并要求零错误。
8. 使用版本匹配的临时 Redis 加载 RDB 和完整 AOF 目录，要求 Redis 启动、`PING` 成功、keyspace 可读，但禁止输出值。
9. 对比 PostgreSQL/Redis key count、migration/checksum 和 manifest 关键断言。
10. 销毁临时数据库、Redis、解出的 secret、配置目录和测试镜像，只保留白名单结果。
11. VM 把白名单结果写入固定 `dr-evidence/<release-id>/<drill-id>/evidence.json`；文件必须包含严格 schema、候选与迁移 checksum、全部恢复断言、时间字段以及 Redis TTL 对账等式。只允许通过 `/usr/local/libexec/sub2api-sign-dr-evidence` 使用既有 signer 身份签名，禁止直接调用私钥。
12. 操作端使用仓库 trust key验签，备份机再次核对 evidence/signature checksum、candidate pointer 和全部绑定字段；任一不一致停止。

独立版本基线演练按以下顺序执行。

```text
独立演练授权已核实，正式发布与运行镜像已复核
  -> CAPTURE_PURPOSE=postrelease fresh full-recovery-capture
  -> stage-dr-baseline-candidate (artifact + receipt + Gate + candidate archive)
  -> full_recovery_drill optional postrelease_candidate
       -> Guest 内真实 docker load/inspect
       -> Guest 销毁前保留 candidate-load.json
  -> same-Guest/rootfs/engine/time 校验
  -> full-review findings 绑定 candidate-load receipt
  -> build-evidence -> sign-promote
```

没有 `postrelease_candidate` 时只能输出 `candidate_load_status=not_required`，该路径不
得声称已完成版本基线；pre-Gate full DR 不得复用为 postrelease candidate load。
13. 全部通过后原子晋升 candidate 并原子更新 `verified` pointer。
14. 晋升完成前保留旧 verified baseline。

任何步骤失败时，独立演练记为 `partial` 并记录实际阻塞。保留旧 `verified`、已有 candidate 和原始证据。

### 真实恢复的前置阻断

在开始下载或解密前，先验证隔离环境具有按 [备份密钥自动准备](#备份密钥自动准备) 规则复用或自动生成的 age 解密身份、恢复 helper，并能在不接触备份机明文的前提下使用。用户已授权发布或演练即包含新备份专用 identity 的自动准备，不要求用户另行提供 key 或存放路径。已有密文必须与原 identity 匹配；缺失时保留旧资产，明确记录本次未取得匹配 identity、旧资产恢复验证未完成，并为当前验证自动准备新 identity 与新备份。只有 `candidate`、对应解密身份可用、镜像和恢复点来源一致时，才能进入 PostgreSQL/Redis 恢复。只有 signer 自测证据、VM fixture、合成计数或人工填写的 `pass` 字段时，必须保持 `restore pending`；不能把 bootstrap 自测证据复制成真实 drill，也不能向备份机晋升 `verified`。

## 恢复演练

独立完整灾备演练通过 `scripts/full_dr.py` 运行。每场冻结当期目标、在服签名原件摘要、用户授权原件和作用域，分别取得执行独审和测量独审。[完整灾备操作手册](full-dr-runbook.md) · [采集前门禁](full-dr-precapture.md)

恢复演练分为 `specialized` 与 `full`：前者在恢复相关变更时执行受影响链路，正常预算 5–15 分钟；后者使用真实加密恢复资产完成端到端灾备验证，正常预算 20–60 分钟。预算仅用于计划和报告，不是强制超时。

`full` 不阻塞普通发布，建议至少每 30 天一次；只有恢复算法、备份格式、信任链变化或真实恢复事故修复时，`full` 升级为生产前硬门禁。仅 profile 白名单、版本、自测目录及入口兼容扩展经精确内容审阅后执行 `specialized`，不重复完整演练。未知恢复关键变化先阻断审阅，不能用显式 VM Full 参数解除。每次演练必须绑定完整 commit、恢复 helper bundle SHA-256、恢复资产 checksum 和唯一 `drill_id`。

发布入口的 `--recovery-gate-mode full` 只完成完整门禁的 VM 恢复部分：绑定 `full` 分类、传输真实生产恢复包和旧镜像，并执行隔离 PostgreSQL/Redis 恢复与兼容检查。它不自动生成独立灾备 `drill_id`，也不替代下述生产级故障注入、RTO 测量和最终演练验真。

恢复演练至少覆盖：

- 解密 key 可用性。
- 镜像 load 后 image ID。
- 配置和 manifest checksum。
- PostgreSQL 空库恢复零错误。
- Redis RDB/AOF 启动和 keyspace 可读。
- Redis 密码来源可证明且未泄露，备份/恢复 `DBSIZE` 与 TTL key 数严格对账。
- 关键计数、migration 和版本一致性。
- 临时材料销毁。
- PostgreSQL、Redis、Compose、应用、Nginx、备份 units、claim 与 state cleanup checkpoint 均可幂等恢复；已完成阶段复核后跳过。
- orchestrator、restore、cleanup 和 reconcile 来自同一原子 helper bundle，不调用历史 release 内的旧版本。

演练只能记录版本、时间、大小、checksum、计数、状态和耗时，不记录数据库值、token、DSN 或解密后的配置。

## RPO、RTO 与保留

技能不擅自制定业务 SLA。每次备份或演练记录以下字段：

```text
target_rpo: 已确认数值或 not_defined
measured_rpo: 本次实际测量或 not_measured
target_rto: 已确认数值或 not_defined
measured_rto: 本次实际测量或 not_measured
checked_at: ISO-8601 with timezone
drill_id: 恢复演练编号
gate_tier: specialized | full
gate_trigger: 脱敏触发原因
estimated_minutes: 5-15 | 20-60
actual_minutes: 本次实测
recovery_helper_bundle_sha256: 小写 64 位 SHA-256
last_full_drill_at: ISO-8601 with timezone | not_available
next_full_drill_due_at: ISO-8601 with timezone | not_defined
```

“每日生成”不能自动推导为“已达成 24 小时 RPO”；RTO 必须来自真实恢复演练。

报告 daily、release recovery point、candidate、verified 和 previous verified 的实际保留数量或时间时，以现场核验为准。未核验的字段记为 `unknown`。清理前须确认目标 artifact 未被回滚或 verified 指针引用。

### 单独退役可重建的传输副本

```text
python .agents/skills/sub2api-production-deploy/scripts/release.py cleanup-production-duplicate-backups --mode dry-run
python .agents/skills/sub2api-production-deploy/scripts/release.py cleanup-production-duplicate-backups --mode apply --plan-sha256 <plan_sha256> --cutoff-epoch <cutoff_epoch>
```

上述入口只处理 `automated` 中含发布号的旧式发布副本。核对该次发布的签名、备份事件、终态和独立的 `release-state` 原件，保护当前、上一版、回退、计费及未决引用。已收口的历史还原须核原始凭据和对应检查点。预演和执行持有发布与备份锁，在写入意图前核查原件、进程引用和整批计划。核对退役凭据和磁盘实际变化。未收口的退役意图须先人工核对，不重复执行。该命令不删除恢复点、日备、异地包或演练证据。

备份机独立读回中断时，可用受管 SSH 在备份机调用 `backup-retention-clean.sh retire-readback-parts`。仅当传输任务已经退出，保留的完整包已提交，绑定文件、四件清单和密文都与独立记录一致时，才可退役 `.readback` 分片。执行器从已登记的 `backup_upload.user` 设置 `SUB2API_READBACK_UPLOAD_USER`。按顺序传入模式、计划摘要（预演用 `-`）、还原证明目录名、绑定文件记录的摘要、包清单摘要、密文摘要、密文字节数、分片目录名摘要。两次均须持原有两把锁，核对占用与逐字节一致性。执行只接受同一预演计划。执行后复核原包、删除数量和可用字节，结果不明时停止。保留还原证明原件和失败回执，分片校验不代表独立还原完成。

### 迁移阶段的容量观测

当生产快照、完整迁移目录、校验策略和签名资产对应已核对的 298 到 300 或 301 的停机计划时，容量报告的 `migration_capacity_estimate` 另列 256 MiB 预算下的逐盘结果。此项限定在 319–329 全部待执行、369 份既有记录匹配的情形。初次估算使用现有镜像，取得候选包后按实测归档和解包大小重算。生产最低余量按签名闭包版本选取，下一轮日备继续单列预算。VM 和独立 Full DR 仍执行各自的容量与保护门禁。

`diagnostic_only` 表示预算测算。发布执行器仍读取顶层状态。独立完整灾备另需校验新采集的压缩流、镜像和恢复库同盘峰值。

仅对 298 到 301 的精确停机计划，完成独立 Full DR 签名核验后，`vm_measurement_pending` 允许按 256 MiB 预留迁移增量进入 VM 验证。VM 仍需容纳完整恢复库。Gate 从本次在线采集的新备份还原数据库，核对已有 369 条迁移，采样覆盖 319–329、空计划复放、迁移后检查及应用健康检查。共享 PostgreSQL 实例不强制执行全局检查点。

生产采用 256 MiB 前，验签器要求同次 Gate 的 `evidence.migration_capacity` 绑定来源、镜像、迁移顺序、计数与完整采样窗口。数据峰值、WAL 和临时文件三个分量相加，后两者各取观测增长与累计生成量的较大值。实测超额时保留原始观测并按整库预留。签入无效字段会拒绝 Gate。缺少该字段或生产侧复核不匹配时按整库计算。复核包括迁移历史、存储设备、PostgreSQL 参数、待新建表不存在，以及 users、activity_draw_requests、extra_cost_entries 和 redeem_codes 的行数没有超出演练范围。停旧后执行迁移前再次核对。历史 Gate 和蓝绿模式不能借用这份预算。

在线快照采集后仍可能有新注册、抽奖和记账。为验证这部分增量，演练机在第一轮应用健康检查和容量采样结束后，停止本次应用探针并释放本轮临时库。再次校验同一备份摘要，串行恢复到新的隔离库，核对原始四表行数与迁移历史。仅向新隔离库的 users、extra_cost_entries、redeem_codes 各加入 1,024 行，向 activity_draw_requests 加入 4,096 行。用同一候选镜像实跑相同迁移和空计划复放，继续采样至增长库上的候选容器健康且本机 /health 返回 200。候选启动或健康检查失败时拒绝签发。第二轮准备时的临时库和造数占用计入演练机空间。

签名中的 `migration_capacity.growth_trial` 保留第二轮实测，原始行数和采样保持不变。两轮必须分别符合 256 MiB 上限，并匹配备份、数据库转储、参数、迁移顺序和候选镜像。领取前和停旧后的生产复核都逐表比较实际行数。仅在第二轮已验签时使用该轮实测行数，超出任意一表就恢复整库预留。没有第二轮时只使用原始实测，不推算每行占用。

仅在与本轮来源匹配、已完成旧库恢复的独立 Linux 演练环境运行测量器。通过受管驱动提供四个阶段 `migration`、`postflight`、`startup` 和 `retry`，并限定在演练库和同一候选镜像上。参数与示例如下。

```text
python3 -B -m release.migration_peak --manifest <manifest.json> --snapshot <production-snapshot.json> --guest-receipt <guest-measurements.json> --driver <phase-driver.sh> --candidate-image <image_id> --output <migration-peak.json>
```

测量器将清单、生产快照、恢复结果、驱动与候选镜像关联，记录同盘空间、WAL 和临时文件的观测值。采样可能错过短时峰值。未获得独立审阅、签名及可验证上界前，现行容量算法继续按未确定迁移处理。

### 生产恢复点 retention

旧版 `164cdfc48` 对生产 `/opt/sub2api/backups/release-state` 保留最近 3 天全部有效点，至少 3 个，另保护当前、上一发布及未决点。新版只调整这里的常规数量，跨 profile 全局保留时间上唯一最新、证据完整且可验证的一份有效点，另保留下列保护项。`retention_days=0`、`minimum_keep=1`，实际保留数量可以超过一份。

对要求先清理再发布的批次，修复和验证通过后先审阅 dry-run。获准执行时原样带回两个值，核实清理收据、留存点和真实余量后再继续发布。无法判定影响、清理结果不明或余量不足时停止，不得靠缩减保护集放行。

```text
python .agents/skills/sub2api-production-deploy/scripts/release.py cleanup-production-recovery-points --mode dry-run
python .agents/skills/sub2api-production-deploy/scripts/release.py cleanup-production-recovery-points --mode apply --plan-sha256 <plan_sha256> --cutoff-epoch <cutoff_epoch>
```

1. `release/production_recovery_retention.py` 与版本化清理器、`release/production_recovery_points.py` 在本地运行锁和生产发布、全局备份锁下核对现场。入口同步上传并校验 `production-recovery-retention-clean.sh`、`production_recovery_points.py` 和 `maintenance/release/slot-identity.sh`，三件摘要与信任根一并纳入计划。先证明无活动 claim、发布、构建、备份或其他全局未完成操作。核对受管 Nginx 唯一目标和活动槽记录，用 `bg_slot_identity` 验证容器、端口和镜像。核对内部就绪探针、槽端口和指定 HTTPS 直连入口的实例身份及后台就绪状态，再查启动时间、消费标记和前序。当前和上一发布始终保护。同刻的前驱或无法排除的前驱一并保护。
2. 按该版本原始合同核对 `.consumed` 或 `.recovered` 终态、原 Gate 与受信 Ed25519 签名、清单、切换前镜像、实包、备份与晋升回执、明文清理凭据和时间。签名资产要求终态见证时复核原 runner、发布状态及收据。历史三件为 `recovery-point.age`、`recovery-point.age.sha256`、`pre-image-id`，以原签名清理器和当时的字段约定识别。五件另验 `backup-result` 和 `backup-result.sha256`。禁止给旧点补写新字段、虚构验证时间或把缺失的五件降为三件。路径、文件集合、单链接、属主、权限、字节数或摘要不符时保护原件。
3. 未决、未知、失败、回退、对账、占用、显式引用及检查点依赖均保护。历史受阻记录原样保留，禁止补写终态。只有能独立证明受阻仅影响自身、在服稳定、无全局未完成操作及跨点依赖，才在其余独立且已收口的完整点中选最新有效点。未知或受阻点不充抵有效名额。仅允许证据充分、严格更早且无依赖的点进入候选。不得凭 mtime、profile 或名称打破时序歧义。在服身份、时序、替代能力、未决影响或引用无法界定时，停止受影响的清理并说明原因。
4. **完整性可验证**依赖原签名、终态、实物与清单及回执一致。常规轮换沿用这一依据，不要求先为在服包补签一次 Full DR。**同包实际还原已验证**另需该密文真实隔离恢复及独立签名审阅。只有前一类证据时，明确记录还原性未验证，按下表保留最近已证实还原的有效点和最后恢复依据。受信签名或同包证据有冲突时阻断，禁止当作缺失忽略。异地同摘要、晋升成功、普通 VM 验真或同号另包 DR 均不能证明同包实际还原。
5. 同时检查工作区 `.tmp` 和发布记录父目录下的 `full-dr-*` 审阅目录，覆盖 `SUB2API_RUN_ROOT` 时仍须检查两处。逐份复核原始 Full DR 签名、审阅范围、来源和运行目录的独立副本，任一证据冲突即停。对 schema 2 `sub2api-full-recovery-review`，校验 `source.release_id`、声明与实测及归档清单中的密文 SHA-256、字节数、解密证明、切换前镜像、Compose 旧镜像和恢复完成、审阅批准、截止时刻的先后关系。清理入口不代办还原、签发或放行新发布。
6. dry-run 核对截止 `cutoff_epoch`、计划 `plan_sha256`、最新有效点、保护和未知数量、候选 `candidate_ids` 和 `candidate_bytes`，按下表区分完整性与同包还原证据。apply 须以同一截止和摘要在锁内重新盘点，逐点复核保留点、候选、文件身份、引用及凭据。每次写入退役意图后，在删除第一个文件前复验所有关联点和历次退役意图及回执的原始字节与文件身份。只处理已批准的具名文件和空点目录。新回执引用包含末尾换行的意图摘要，原有 v3 回执仍按原约定校验。任一漂移或中断即停并保留现场对账。按收据报告实际结果和根文件系统 `df` 前后差值，禁止按逻辑大小推断释放量。

| 计划字段 | 审阅方法 |
| --- | --- |
| `latest_id`、`restore_status` | `same_package_verified` 表示最新有效点通过同包实还原证据复核。`integrity_only` 表示最新点仅通过完整性核验，同包还原性未验证。`no_replacement` 表示本次未选出替代点，`latest_id` 为空，具体原因看 `retention_limit`。 |
| `inventory_sha256` | 盘点快照摘要。v4 的 `plan_sha256` 同时绑定快照、截止秒、候选及字节数、最新点、限制原因、保护集合与还原证据。 |
| `plan_restore_ids` | 盘点时通过同包还原审阅的发布 ID，可能包含较早的候选点。 |
| `restore_ids` | 预演时与 `plan_restore_ids` 相同。执行成功后只列仍保留的实证点，应等于盘点集合扣除已退役点。 |
| `unknown_ids`、`unlisted_unknown_count` | 前者列出能按发布 ID 标识的未知点，均属于 `exception_ids`。其数量与无法列名的未知点数之和须等于 `unknown_count`。有无法列名的点时禁止清理。 |
| `isolated_archive` | 仅记录完整匹配特定 243 回退到 242 的九件手工留档。要求旧槽位、两个镜像及后续 244 的原签、领取与消费记录一致。留档自身、关联发布及可能重叠的点原地保留，留档不计入有效点。 |
| `closed_checkpoint_ids` | 已有原生恢复收尾凭据并且逐项核实恢复阶段、镜像、签名及原始文件的检查点。检查点和所引用的恢复材料继续受保护。 |
| `exception_ids` | 除 `latest_id` 外受保护且符合发布 ID 格式的编号，与候选互斥。异常名称仍受保护，结合 `protected_count` 和 `unknown_count` 核对，不能仅凭该列确定所有未知项。 |

若最新点仅通过完整性核验，在有效且已证实同包还原的点中，按完成时间选最近一个。另保留该点以及终态时间不早于该点采集时间的其他实证点。若最新点自身已有同包实证，或另有时间上明确更新的实证点，较早实证点仍须逐一排除其他保护条件才可入候选。没有实证时如实记录缺口，不得把完整性核验当成还原通过。

历史 197 的原签与实际领取的 `restore.sh` 不一致。只有指定发布的全部原始摘要、后继签名见证、终态、密文与脚本差异均匹配时，才可界定受影响范围。该点始终受保护，历史签名和失败记录保持原样。五件布局仅缺一份校验文件时，若其余证据能独立确认完整内容和关闭时间，同样只可隔离。两种情形都保护受影响时段及引用相同密文或镜像的点。完整计划还核对旧重复副本的退役凭据。任一未识别文件、未闭合依赖或复核差异仍会阻止清理。

`retention_limit=none` 表示已选定替代点，候选仍可为空。以下任一限制均使本次计划没有替代点和候选。该字段只报告一项限制，仍须核对其余保护条件。

| `retention_limit` | 阻断条件 |
| --- | --- |
| `active_unproven` | 在服点的模式、消费终态或有效性不符。只接受已核实的停机受阻例外，原记录须为 `blocked_reconciliation` 且阶段为 `downtime_exposure_requires_reconciliation`，仍不充抵有效点。 |
| `scope_unproven` | 存在无法取得完整证据及包摘要的库存点，影响范围无法界定。 |
| `reference_unproven` | 对账、待回退、恢复检查点或重启动作尚未收口，或切换前镜像归属、前序及计费基线引用无法闭合。 |
| `restore_conflict` | 同包审阅归属、摘要、签名、来源或时间等验证冲突。其他有效审阅不能抵消冲突。 |
| `no_replacement` | 找不到完整有效的替代点。 |
| `order_unproven` | 无法证明其他点的终态严格早于最新有效点的采集。仅允许已独立界定、确已消费且采集严格晚于该有效点终态的受阻例外。 |

若锁、在服运行身份、路由、占用、证据归属或未完成退役意图等前置检查直接报错，可能没有上述字段。停止清理并对账，缺少输出不能解释为没有候选或已完成。

生产已消费 candidate 归档仍保留最近 3 天且至少 3 份，已恢复候选包另按原有[归档保留与凭据规则](release-doctor-and-recovery.md)处理。日备、备份机 release、独立异地基线及其密钥各走原策略。本入口不删 release 目录、Gate、镜像、数据库或 Redis。演练、计费、签名、恢复分类及部署验证要求继续独立执行。

### 备份机容量清理合同

备份机空间不足时只允许使用版本化脚本：

```text
.agents/skills/sub2api-production-deploy/scripts/release/backup-retention-clean.sh
```

固定策略：

- 只检查 `${BACKUP_ROOT}/daily`。手工运行且未设置 `VERIFIED_DAILY_NAME` 和 `VERIFIED_DAILY_SHA256` 时，默认清理文件名时间早于 15 天且超出最低保留数量的 daily 包，默认至少保留最新 2 组完整包及其 `.sha256`。可用 `RETENTION_DAYS` 和 `MINIMUM_KEEP_DAILY` 调整，最小值均为 1。
- `scheduled-v1` 和旧 `scheduled` 的确认都成对传入 `VERIFIED_DAILY_NAME` 和 `VERIFIED_DAILY_SHA256`，并设置 `MINIMUM_KEEP_DAILY=1`。清理器要求本次确认包是最新一组，至少保留最新 1 组，并把经验证的其余历史组列为候选。计划绑定包及 sidecar 的身份和摘要，apply 前复核同一计划。新帧以 1 GiB（`1073741824` B）复核，旧帧使用原 5 GiB。
- 不删除 `baseline`、`releases`、`candidate`、`verified`、`recovery`、`release-logs` 或备份机上的 profile 恢复包。生产机恢复点使用上方独立 retention 入口。
- 只接受属主及属组与 daily 目录一致、非 symlink、单硬链接且 checksum 匹配的成对 daily 文件。
- dry-run 生成候选文件、大小、mtime、checksum 和 `plan_sha256`；apply 必须携带同一 checksum，候选漂移即停止。
- apply 使用独立锁，逐文件复核后删除。删除后必须重新核对可用空间达到本次策略门槛。沿用默认设置的独立手工清理使用 5 GiB。
- 禁止 `rm -rf`、`docker/system prune`、手工删除 profile 235，或把 VM 清理器套到备份机。

标准流程：

```text
backup-retention-clean.sh dry-run
  -> 核对候选与保护集合
  -> 记录 plan_sha256
  -> backup-retention-clean.sh apply <同一 plan_sha256>
  -> doctor --node backup
```

如果没有超过 retention 窗口且超过保护下限的候选，或执行后仍无法达到本次门槛，必须扩容备份机或进入人工 retention 审核，不得扩大自动删除范围。

### 备份机宿主日志清理合同

按适用 daily 保留策略已无可清理候选，且备份机根文件系统仍不足以承接下一个上传时，先检查宿主机日志占用。只有 `/var/log/journal` 明确异常增长时，才使用以下入口。

```text
.agents/skills/sub2api-production-deploy/scripts/release/backup-host-space-clean.sh
```

固定策略：

- 只执行 `journalctl --rotate` 和容量有界的 `journalctl --vacuum-size=1G`。
- `journalctl` 的 stdout/stderr 原文只追加到备份机 root-only `release-logs/maintenance/backup-host-space-clean.raw.log`，结构化 stdout 不混入进度文本。
- 不读取日志内容，不删除 `/var/log` 其他文件，不触碰 `${BACKUP_ROOT}` 中的 daily、baseline、release、candidate、verified、恢复包或 release 日志。
- 宿主日志清理新计划 `backup-host-space-clean-v2` 绑定根文件系统设备、journal 上限（默认 1 GiB）和备份机 1 GiB（`1073741824` B）最低余量，上传余量已计入。apply 必须使用同版本 dry-run 的 `plan_sha256`。
- apply 同时获取备份晋升、daily retention 和宿主清理锁；任一锁忙、路径为 symlink、设备不一致或计划漂移均停止。
- 清理后必须同时满足 journal 容量上限容差和备份文件系统至少 `1073741824` B 可用空间。

标准流程：

```text
backup-host-space-clean.sh dry-run
  -> 核对只包含 journal vacuum
  -> 记录 plan_sha256
  -> backup-host-space-clean.sh apply <同一 plan_sha256>
  -> doctor --node backup
```

宿主日志清理不能替代备份 retention 或磁盘扩容。若 journal 已接近上限且空间仍不足，停止并扩容或单独审核 release retention。

### 备份机 release 证据清理合同

`${BACKUP_ROOT}/releases` 保存发布 bundle、manifest、checksum 和恢复证据，不能使用 `rm -rf` 或按目录大小直接删除。需要整理历史 release 时，只能使用版本化脚本：

```text
.agents/skills/sub2api-production-deploy/scripts/release/backup-release-retention-clean.sh dry-run
.agents/skills/sub2api-production-deploy/scripts/release/backup-release-retention-clean.sh apply <plan_sha256> <显式批准的 release ID> ...
```

固定规则：

- 在通过完整校验的包中，默认只保留最高版本 profile 的最新 1 个恢复包。只有密文非空、目录和 release ID 对应、四个文件的结构、清单及校验和全部核对通过，新包才可替代旧包。不完整或损坏的新包原地保留，不占保留名额。
- 默认 `KEEP_LATEST_PROFILE_ONLY=true`、`KEEP_RECENT_RELEASES=1`，符合条件的历史包不受 30 天窗口限制。显式设置 `KEEP_LATEST_PROFILE_ONLY=false` 时，每个 profile 至少保留 1 个通过校验的包。
- 该策略只作用于可验证且未被指针/恢复标记保护的 release bundle；`candidate`、`verified`、`current`、`previous`、`recovery`、`baseline` 等指针仍优先保护；
- 每次清理前仍须 dry-run、核对候选集合并使用同一 `plan_sha256` apply；
- 明确失败且超过 7 天的 release，在没有任何保护标记时可进入候选；
- 失败状态无法从脱敏发布日志明确证明，或日志同时包含成功与失败阶段时，继续保留；
- `candidates`、`promotion-input`、`verified-bundles` 等 profile 元数据目录跳过扫描，不当作 release bundle；
- `candidate`、`verified`、`current`、`previous`、`recovery`、`baseline` 指针指向的 bundle 永不进入候选；
- 含 `.prepared`、`.consumed`、`.recovered`、`.reconciliation`、`recovery-point.*` 或 `production-result.json` 的 bundle 永不进入候选；
- 只接受结构完整、manifest 与 bundle checksum 一致、非 symlink、单硬链接的 bundle；
- dry-run 输出候选 release ID、容量和 `plan_sha256`；apply 必须同时提供同一 checksum 和逐个明确批准的 release ID；
- 计划摘要绑定已验证清单、包的文件身份和摘要、保留名单、保护指针及其目标、候选列表。apply 持有独立 retention 锁和 release promotion 锁重新计算计划，删除前再次核对保留包和文件身份。证据漂移时停止。逐个复核获批候选的 mtime、大小、checksum 后只删除 bundle 内四个具名文件，再删除空目录。
- 脚本不得遍历或删除 `${BACKUP_ROOT}` 的其他目录，不触碰 daily、release-logs、candidate、verified、恢复包或项目外文件。

如果 dry-run 没有候选，或候选不足以满足发布上传余量，应扩容备份机或进行人工审核，不得扩大自动删除范围。

### 发布前自动容量维护

发布授权包含上述固定 release 保留策略下的自动维护。`vm-validate` 与 `deploy` 在备份节点 doctor 前调用 `release/backup_maintenance.py`；独立生产执行在上传资产、claim 和停写前再次核验。`doctor` 本身仍只读。

自动维护同时保护本次任务和当前在服 release。较新 profile 的备份可能已晋升但发布随后回退。清理计划预计能补足容量时，执行前在生产直连节点只读核对 `active-app`、运行镜像、健康状态、实例 ID、`.consumed/marker` 和已签名 Gate，排除 `.recovered`。将核实的 `active_release_id` 记入收据。身份不明、配置漂移或候选包含该 ID 时整份计划阻断，不改写候选集合或重新规划。需另行补足空间并对账。

上传前轻量检查 `/srv/sub2api-backups` 实际余量。新签名闭包的最低要求为 1 GiB（`1073741824` B，含上传余量），历史闭包仍使用 profile 最低容量加 512 MiB。达到该版本的最低要求时跳过历史扫描。自动维护只运行既有 `backup-release-retention-clean.sh`，先 dry-run，严格核对策略、计划摘要、唯一候选 ID、数量和容量，再用原样摘要和确切 ID 集合 apply 一次。当前 release 不能进入候选，所有指针、恢复标记及完整性保护继续优先。

- `release/capacity.py` 从近 48 小时有效日备及新旧位置的发布密文估算，结合数据、日志、Redis 和增长量。缺可信样本时保守使用数据库等物理量及各端已知大包。发布估计 `E = base + growth`，下次日备 `D = max(E, daily + 2 × growth)`。按设备合并同阶段并存项，再取各阶段峰值，保留 inode 和配置余量。
- `release-v2` 按签名闭包版本计生产最低余量。新闭包为 1 GiB（`1073741824` B），历史闭包沿用原生产门槛及峰值预算。在线工作目录与 tar 或 tar 与密文按两份发布载荷计算，回退解包按三份计算。`release_backup_phases` 将各盘载荷按分配粒度向上取整，再计工作目录、清单、收据和校验文件。另核镜像、候选、Redis、迁移和双实例开销。明文尚未清理时还要容纳下次日备的工作目录和两份日备载荷。采集前重测设备与余量，用新旧估计较大者提高预算。封存后再次核验，按原估计、实测 tar 和密文较大值复核后续开销，已落盘部分不重复扣减。
- 备份机在版本对应的最低余量之外计算待写预算。`release_store_phases` 在 `releases` 计一份向上取整的密文、暂存目录与三个元数据文件，另计可能缺少的 profile 目录。封存后只为尚缺的目录留空间，接收端按剩余写入量独立复核。`daily` 所在设备另留 `max(初始 D, 采集前重估 D, artifact_size)` 向上取整的密文，新策略再计暂存目录和校验文件各一块。同盘相加、分盘各验。写入前须逐盘按文件分配粒度核算，覆盖非整块密文、部分续传和日备预留，临界不足时应在落盘前拒绝。接收实现须在续传前缀比较后及后续每块追加前复查各盘余量、剩余分配及日备预留。双锁仅协调遵守同一锁的任务，外部写入仍可能在复查与写入之间抢占空间。发现不足或写入失败即停，保留已有数据对账，不得确认成功。晋升前后复查实际余量，无覆盖改名不再预留第二份密文。旧 `upload daily` 复制晋升仍另计准确 `artifact_size`，完全相同目标重验时不重复预留。新协议复测失败直接阻断，不在接收或晋升中追加清理。

每个 release 的本地运行目录保存 `backup-maintenance.json`，先记录计划和 apply 意图，再保存清理收据与实际容量复核；兼容既有固定最低容量身份，另记本次待写字节和实际要求。多入口复查保留既有 plan/apply 证据：旧复制路径此前未清理时可按准确待写量执行首次清理，已经清理成功则只复核容量，不追加第二次删除；`planned`、`applying` 或 `blocked` 收据必须先对账，不能自动重跑。候选不足、计划变化、配置变化、删除结果不明或清理后仍未达当前待写余量时在生产切换前阻断，禁止循环清理、放宽容量门槛或改删 daily/journal。

## 密钥与告警

- 加密私钥不得与密文包同库存放，不得进入 Git、日志、manifest 明文或最终报告。
- 公开报告、日志和演练证据只记录密钥存储类别、owner、版本/指纹、轮换/吊销状态和恢复演练可用性，不记录私钥路径和值；工作区外的受保护执行注册可保存私有位置引用，供后续自动定位。
- 解密出的 secret 只存在于临时恢复环境，验证完成后销毁。
- Healthchecks 只记录 `configured / missing / last_success / last_failure / checked_at`，不记录 URL 或 token。
- 没有外部告警不能抹掉已完成备份，但必须降级为 `external alerting incomplete`。

## 备份密钥自动准备

### 授权与用途

用户明确授权发布、停机部署或恢复演练后，执行器自行处理本次所需的备份加密密钥，不再询问“是否生成”、要求用户提供私钥或选择密钥路径。优先复用已登记、权限合格且 recipient 指纹匹配的专用 identity；没有可用 identity 时，使用 `age-keygen` 自动生成唯一版本的 age X25519 identity。执行器选择并建立符合下述权限要求的持久存储，不把常规密钥准备交回用户处理。

停机发布的独立灾备恢复可使用在线阶段校验的 root-only 临时明文恢复 tar，因此不依赖用户提供解密私钥。真实加密备份灾备演练和版本基线晋升另须证明新加密资产可被对应 identity 解密并完整恢复。备份解密 identity 与 VM Gate/DR 的 Ed25519 签名信任根是不同用途。自动生成只适用于新备份加密，不创建、替换或轮换既有签名信任根，也不生成虚假演练签名。

### 生成、保管与新资产绑定

1. 私钥在工作区外、当前用户独占的持久安全目录生成并保存；Linux 目录 `0700`、私钥文件 `0600` 且 owner 为执行身份，Windows 使用仅当前用户和必要系统管理主体可访问的显式 ACL，不能把 `chmod` 当作 Windows ACL 验证。拒绝 symlink、reparse point、硬链接及不安全父目录，采用独占创建，禁止覆盖现有 key。
2. 生成前选定与一次性 Guest、Gate 临时目录及单台 VM 生命周期分离的安全保管位置；需要向隔离恢复环境传入私钥时使用受控副本并单独验证其权限。私钥不得进入 Git、工作区 `.tmp`、日志、终端输出、生产机、中继节点 或异地备份机，也不得作为命令行参数或完整环境输出。
3. 登记 key 版本、生成时间、recipient 与 identity 的 SHA-256、权限检查结果和私有存储引用。公开报告和演练证据只保留版本、指纹、布尔状态及时间，不暴露私钥或存储连接资料；私有引用用于后续自动定位，不能只依靠当前进程记忆。
4. 使用新 key 做一次小型临时加密/解密自检并核对字节，随后销毁测试明文和隔离环境中的临时私钥副本。自检只证明 key 可用，不能作为真实 PostgreSQL/Redis 恢复、full DR 或版本基线通过的证据。
5. 只将公开 recipient 传给新建备份的受控加密步骤。使用唯一资产身份，将 key 版本与 recipient 指纹绑定到新资产来源证据，保留现有已签 manifest 原字节。新资产须绑定当前生产 image、完整 Compose/config 闭包与一致的 PostgreSQL/Redis 快照。发布前适用的恢复门禁及独立授权的演练须完成各自要求的真实隔离恢复和独立审阅，版本基线经受信签名后方可原子晋升。
6. 新 identity 无法解密旧密文。旧 key 缺失时，保留旧密文及原证据，明确记录历史恢复能力缺口；为当前发布新建并验证备份，不能把新 key 指纹写入旧 manifest 或将旧资产标为已恢复。更换既有 daily/生产备份 recipient 属于单独的密钥轮换，不能借一次演练静默修改。
7. 新 key 的持久主副本不属于 Gate/Guest 临时清理范围，至少保留到所有引用资产按既有 retention 合同退役。新基线真实恢复、独立签名和原子晋升完成前保留旧 verified 指针与旧 key；旧 key 的后续保留仍由其引用资产决定。

工具、权限、持久存储、备份创建或真实恢复失败时，执行器先处理其授权范围内的环境和实现问题，保留失败证据并报告具体阻塞；不能以“请用户提供密钥”代替可自行完成的新备份密钥准备，也不能因此放宽恢复或签名门禁。必须恢复某一旧密文且其原 key 确实缺失时，应说明该历史资产无法通过新生成 key 解密。

### 自动准备入口

在仓库根目录运行以下入口。它自动选择工作区外的持久存储，复用通过权限、registry、工具版本、recipient 和加解密自检的专用身份；没有专用身份时独占创建新版本。默认工具安装使用固定 `filippo.io/age` `v1.2.1` 与 Go checksum database，已有经验证同字节工具可通过 `--tool-dir` 指定。Windows 使用显式 ACL 并核验 owner，Unix 使用实际 owner/mode 核验。终端只输出版本、时间、SHA-256 与验证状态。

```powershell
$env:PYTHONPATH='.agents/skills/sub2api-production-deploy/scripts'
python -m release.backup_keys
```

入口不更改 daily recipient 或签名信任根。私有 registry 持久保存公开 recipient 和 key 引用；`PreparedIdentity.identity_path` 仅供执行器受控传输到隔离 Guest，不写入公开报告。`--expected-recipient-sha256` 用于查找特定历史资产的身份；未找到时明确拒绝，不能生成新 key 冒充匹配身份。新资产使用不带该历史指纹约束的自动准备流程。

已签 Full DR 的发布身份按签名 `drill_id` 定位到持久存储根下的同名目录。只在该目录不存在时兼容根下旧版 `age-x25519-*` 目录，不遍历其他演练。`--drill-id`、`--expected-recipient-sha256` 和 `--expected-identity-sha256` 同时传入可独立复核这一步。查找只读，核对私有权限、registry、工具版本和字节、身份原始字节和派生 recipient 的 SHA-256，执行内存加解密自检。没有唯一匹配、目录忙或校验失败时阻断，不补装工具、不创建密钥。单独通过身份检查不能代替签名和范围验真。

发布执行器按生产快照、目标提交差异、待迁移项和请求模式计算恢复分类。需要独立审阅时，显式 `--full-recovery-evidence` 优先，失败不回退。未指定时仅检查 `.tmp/full-dr-<profile>-<目标前12位>[-r正整数]/full-recovery-evidence.json`。候选须通过签名、24 小时时效、完整 BASE/TARGET、Git 文件清单、恢复工具包、分类、旧镜像和恢复测量校验。相同证据的多份副本按同一份处理，存在不同的有效证据时需显式指定。普通 fast、specialized 和仅手动升级的 VM 全量恢复不自动使用独审证据。

后台 worker 在申请 VM 租约前预检，自动选中的证据在本次发布目录内保留副本。正式绑定生产快照时重新验签、核对证据摘要和双指纹，再登记或核对原始收据。生产执行器在容量维护前和上传前分别核对身份，只将公开 recipient 写入发布资产。

`maintenance/release/full-recovery-capture.sh` 是 Gate 前的新基线捕获入口：绑定已核验的 active container/旧 image、持有备份全局锁、通过显式公开 recipient 加密新资产，保持应用和既有 timer 运行。PostgreSQL dump、counts、content digests 和迁移观察使用同一 export snapshot；globals 独立读取，Redis 使用独立 RDB，明确记录 `cross_store_writes_frozen=false`。这是灾备验证来源，不替代正式停写阶段的即时协调恢复点，也不发行 Gate 或恢复通过证据。

### Full DR 与发布后基线的可重跑调度串

以下命令使用执行器的 root-only staging，终端仅记录允许输出的摘要。发布前分类要求 Full DR 时，按以下顺序执行。

若当代受审编排使用 `hold`，先完成编排和来源传输两份独立审阅，均绑定同一次冻结意图。普通持锁只使用当期意图、双审和授权，旧 retained owner 的专项接管另按其当期授权与对账处理。正式执行前复核原始字节摘要、规范路径及其父卷、在服提交和镜像、VM 与共享租约身份，以及批准、容量采样和执行剩余窗口。以下是版本化入口。

容量按实际设备核验。逐份按所在设备的实际分配单元向上取整，再汇总同设备上同时存在的密文、明文、镜像、恢复库、WAL 和临时文件，复核可用字节与 inode。预留按同身份的近期变化为 dump、数据库、最大索引、应用 data 和 Redis 分别估算增长，锁内进采集前复测，越过预算或采样窗口即停。清理临时传输副本前，核对待清理件与独立保留副本的实测大小和摘要、可用保留位置、引用与锁；清理后以同设备的实际可用空间确认收益。

采集前失败时保全本次意图、阶段退出、容量检查、持有者与租约证据。只有证明未发生采集或写入副作用、原执行进程已退出、生产及 VM 状态可核并满足当期授权时，才收口该租约，复验原 owner 的释放、VM 状态和退出收据。遇到未知退出、残件或身份漂移，先保留现场、只读对账，再按适用的收口流程处理。

```text
backup_keys
  -> full-recovery-capture.sh (Gate 前，真实生产 source)
  -> full_recovery_guest stage (Guest manifest/images/units)
  -> full_recovery_authorization authorize-drill
  -> full_recovery_drill probe -> plan -> run
  -> full_recovery_authorization request (collector receipt + 独立 approval)
  -> full_recovery_authorization sign / sign-full-recovery-review.sh (同一签发入口二选一)
  -> deploy-follow --full-recovery-evidence (VM Gate / downtime deploy)
  -> verify-result、发布后 doctor、适用业务抽验、正常清理
```

另行明确授权上线后版本基线演练时，按以下顺序执行。

```text
复核正式 release 和运行镜像
  -> fresh CAPTURE_PURPOSE=postrelease full-recovery-capture.sh
  -> stage-dr-baseline-candidate.sh <release-id> <private-stage> <artifact-sha256>
  -> full_recovery_drill run (配置含 postrelease_candidate；同 Guest docker load/inspect)
  -> postrelease_baseline build-evidence -> sign-promote
```

`full_recovery_drill` 的真实 Guest runtime 前置必须同时满足 Docker `29.1.3`、`containerd-snapshotter`/`overlayfs`、daemon 配置 SHA-256 `583872318de5935ba5abd8b1e8b703bcc2d2e2f235661b3804f2334b0bccebbc`、Compose 插件 SHA-256 `5633cb21e06a7c88c7ca48a9334d3d0f7f892e9605ae9e9a45f9a095d4ffceb8`，并显式校验 `/usr/share/zoneinfo/UTC`。containerd snapshotter 下的私有 `runc-no-keyring` 必须声明 `runtimeType=io.containerd.runc.v2` 与 `options.NoNewKeyring=true`；`runtimeArgs=--no-new-keyring` 属于错误层级，不能作为替代。这些是 provisioning/runtime 前置观察，不能单独证明恢复通过；失败必须保留诊断并保持 `verified` 不变。

Guest 服务固定 `UMask=0077`，Guest 入口在处理私钥/明文前设置进程掩码，`age` 解密子进程也显式采用 `0077`；输出从创建时即为 `0600`，不依赖 systemd 默认掩码，也不以事后修改权限或放宽 `0400/0600` 来源校验补救。权限缺陷修复会改变 helper 字节，必须重新生成提交、闭包、授权和独立 drill；旧失败现场保持不可变。

恢复阶段的 PostgreSQL 内容指纹先将每行 UTF-8 JSON 转为 SHA-256，再以 `C` 排序固定长度摘要，保留重复行、表身份和管道失败传播；不再排序完整 JSON，以减少宽行验真的临时磁盘峰值。历史 checkpoint 仍按原 helper bundle 验真，新 bundle 不能解释旧摘要。Guest helper 非零退出的磁盘耗尽、PostgreSQL 恢复失败与命令超时分别输出固定 `storage_exhausted`、`postgres_restore_failed`、`command_timeout`，原始错误只留私有日志；任何分类都不允许自动清理、重跑失败 drill 或签发通过。

Guest Docker unit 使用 system containerd 的 `/run/containerd/containerd.sock`，离线镜像引用重建必须先核对 socket 的 Unix 类型、root owner、`0660` 权限及 Docker `ExecStart` 的 `--containerd` 地址，再连接同一 socket 和 `moby` namespace。`ctr images inspect` 是人类可读树形输出，不能当作 JSON；执行器直接 `ctr content get` 读取精确目标 OCI index、linux/amd64 manifest 和 config，逐项校验内容 SHA-256。只从与捕获摘要一致的现有引用重建 digest 引用，再以 `docker image inspect` 精确核验原引用的 image ID。禁止用当前 tag 猜测历史 descriptor、拉取、改写 Compose 或忽略摘要不匹配。当前 Guest 工具版本支持的 CLI 必须现场核验，不能以宿主工具的接口推断 Guest。

Guest provisioning 还须从已批准 rootfs 的 Nginx 运行数据提供 `/etc/nginx/mime.types`，保持 root `0644`、普通单链接文件，并绑定 3957 bytes 与 SHA-256 `632f37cafbdce8ebfba27f7d8264da1ea462880c4961c32354455c8ab722f7c3`；该摘要证明与批准来源同字节，不声称未取得的 dpkg 软件包来源。`stage` 与 Guest 系统准备都在服务写入前核验这一运行依赖。清空旧 Nginx 配置时不能连同运行数据一起遗漏，也不能修改捕获的生产主配置来隐藏缺失。正式 `nginx -t` 和恢复验真仍须执行；前置依赖通过不等于恢复通过。

隔离 Guest 按 `context.sh` 的 `downtime` 分支准备。先实测备份 timer 为 `enabled/active`、service 为 `inactive`，再由正式 helper 保存原状态并屏蔽两者。还原来源配置后只以 `--no-deps --pull never` 启动 PostgreSQL 和 Redis。`nginx -t` 只检查配置。调用 `apply-nginx-ingress.sh` 前验签并检查原单元快照及事务不存在，调用前后均核实 Nginx 停止、两个备份单元已屏蔽且停止、没有应用写入容器。仅接受本次新建的完整回执和与 release 匹配、校验通过的 `applied` 事务。意外运行、查询失败或状态漂移均阻断。`restore.sh` 在应用健康、来源配置验真后才启动 Nginx，随后 `recovery-finish.sh` 恢复备份单元、清理明文和核销 claim。

排查 `failure.json` 时按 `stage` 区分备份屏蔽、解密、解包、来源准备、Nginx 配置、离线上下文、停机检查、入口应用与回读。`reason_code` 保留磁盘耗尽、超时等已知类别，其他准备错误按阶段分类。禁止据此直接清理、重跑或签发通过。

发布后 candidate 必须来自同一 release 的 fresh postrelease capture，且在同一 Guest 产生实际 `docker load/inspect` receipt；`postrelease_baseline` 还要绑定独立 findings、candidate bundle checksum、engine/rootfs identity 与时间窗口。旧 Redis TTL 等式或任一恢复断言失败时，保留旧 `verified`，不得把健康发布报告成灾备基线完成。
