# 变更分类与构建

## 目录

- [分类原则](#分类原则)
- [分类决策](#分类决策)
- [三层门禁映射](#三层门禁映射)
- [运维资产](#运维资产)
- [独立插件包](#独立插件包)
- [严格纯前端](#严格纯前端)
- [构建链改动](#构建链改动)
- [开发门禁改动](#开发门禁改动)
- [平台验证边界](#平台验证边界)
- [本地资源控制](#本地资源控制)
- [上游合并审计](#上游合并审计)
- [完整构建流水线](#完整构建流水线)
- [固定工作树与缓存](#固定工作树与缓存)
- [镜像身份与传输](#镜像身份与传输)

## 分类原则

分类只看最终 diff，不看分支名、提交来源、用户口述或“看起来只是前端”的文件名。无法确定时采用更严格的分类。远程写操作仍需先给出计划并获得用户确认。

应用产物类别必须保留生产旧容器，直到 candidate 构建、镜像身份检查、必要的 VM 验证和备份门禁完成。运维资产类别不生成 candidate，但必须完成本节定义的测试、确认和现场验证。

## 分类决策

```text
最终 diff
  |
  +-- 仅 skill 文档或固定字段只读巡检？ -> ops-readonly-assets
  |
  +-- 仅维护/备份/服务控制资产，且不进入应用构建或运行时？
  |       |
  |       +-- 是 -> ops-control-assets
  |       +-- 无法证明 -> dev-gated 或 build-chain
  |
  +-- 仅独立插件目录，且宿主协议/Manifest parser/管理壳/原生渲染器/API/migration/部署配置/包校验均未变化？
  |       |
  |       +-- 是 -> plugin-package
  |       +-- 无法证明 -> dev-gated 或 build-chain
  |
  +-- 所有文件均在 frontend/ 且只含纯 UI？
  |       |
  |       +-- 是 -> frontend-direct
  |       |
  |       +-- 否 -> 是否触及构建链或依赖？
  |                   |
  |                   +-- 是 -> build-chain
  |                   +-- 否 -> dev-gated
  |
  +-- 分类无法证明 -> dev-gated
```

### 产物流向

```text
frontend-direct:
  本地前端检查 + Vite 代理 VM Gate smoke
    -> 生产节点 完整构建 -> 生产节点 生产切换

ops-readonly-assets:
  本地验证 -> review -> commit/push -> 固定字段只读巡检

ops-control-assets:
  本地/隔离验证 -> review -> 用户确认 -> 目标资产更新或维护操作 -> 现场验收

plugin-package:
  干净完整源码 SHA -> 插件单测/UI 构建 -> Linux amd64/arm64 签名包
    -> VM8211 插件安装/升级/回滚 Gate -> 用户确认 -> 生产管理 API 上传
    -> 逐实例恢复与 Health 核验

普通 dev-gated:
  生产节点 完整构建 -> 按 image ID 传 VM -> sub2api-dev 验证
                     -> VM Gate 浏览器/接口验收 -> 使用同一 image ID 切换 生产节点

build-chain:
  VM 完整构建 -> sub2api-dev 验证 -> 按 image ID 传 生产节点
              -> VM Gate 浏览器/接口验收 -> 生产节点 使用同一 image ID 切换
```

禁止为了“重新构建”而破坏同一镜像身份；验证通过的镜像就是生产候选。同一 commit 重新构建也可能得到不同 image ID，same commit 不等于 same candidate；只有同一 release 的 Gate、归档和 image ID 三者同时匹配，才可称为复用 candidate。

## 三层门禁映射

三层门禁按最终 diff 叠加到变更分类上，预算不是超时：

| 最终变更 | `fast` 0–2 分钟 | `specialized` 5–15 分钟 | `full` 20–60 分钟 |
| --- | --- | --- | --- |
| 纯文档、固定字段只读巡检 | 适用 | 不适用 | 不适用 |
| 纯前端、独立插件包、普通无迁移后端 | 适用 | 仅既有分类要求的 VM/插件 Gate | 定期演练逾期只告警 |
| migration、数据库或 Redis 行为、Compose、部署配置 | 适用 | 强制 | 定期；恢复格式或信任链变化时强制 |
| 已审阅的 profile 白名单、版本元数据、自测目录和入口兼容扩展 | 适用 | 强制，含当前 helper 的真实隔离恢复 | 不强制重复；不改变恢复算法、格式或信任链 |
| restore、cleanup、reconcile、backup、ingress 事务、发布状态机和 helper | 适用 | 强制并包含受影响边界的故障注入 | 恢复算法、备份格式或信任链变化时强制；未分类的关键变化先阻断审阅 |
| 真实恢复事故后的修复 | 适用 | 强制复现事故边界 | 修复进入生产前强制 |

`fast` 至少验证完整 SHA、变更分类、文档/manifest 引用、shell/Python/YAML 语法、helper bundle 闭包和适用的定向测试。`specialized` 必须使用当前 commit 的同一 helper 原子版本，在 VM 或批准的隔离环境执行真实 PostgreSQL/Redis/Compose 恢复以及幂等断点续跑。`full` 使用真实加密恢复资产完成端到端恢复、验真和临时材料销毁，不得用 fixture 或 signer 自测代替。

完整灾备演练建议至少每 30 天一次。逾期不阻塞普通 frontend、plugin-package 或兼容元数据扩展，但必须在报告中明确 `full_gate_status=overdue`。只有恢复算法、备份格式、信任链变化或真实恢复事故修复要求当次完整演练；不能仅凭恢复目录路径或 helper checksum 变化触发。

分类器对恢复关键文件的未知变化采用 `full/recovery_change_requires_review`，在准备恢复包之前阻断发布，显式 `--recovery-gate-mode full` 不可绕过。已审阅兼容批次按同路径的旧/新 Git blob 和文件模式精确匹配，命中才为 `specialized/reviewed_profile_compatibility_changed`；附加修改、删除、跨路径复用或模式变化立即失效。新增批次须审核实际差异和负向测试，不得自动学习候选内容或豁免整个目录。

终结后的候选归档保留和回执验真使用 `specialized/reviewed_terminal_archive_retention_changed`。本批从生产基线 `b8982cda4a18a33c0fa42c6d9353d30b40ab9dba` 到 `db919593eaf3f7861bd7320a3cee7b0e7c237fe5`，仅审阅 `release/` 下 `production-capture-clean.py`、`production-space-clean.sh`、`production.py`、`production_cleanup.py` 和 `supervisor.py` 的净差异。专项验证覆盖归档清理计划、受保护 release、退役回执验真和恢复后收口。后续不同的 Git blob 或文件模式需要重新审阅。

VM 电源与所有权的受审扩展单独使用 `specialized/reviewed_vm_lifecycle_changed`，精确限定 `release/cli.py`、`release/supervisor.py` 与 `release/vm_lifecycle.py`；不能把生命周期实现归入 profile-only。新增文件要求旧路径不存在，未来只修改生命周期文件也触发敏感审阅。Profile 263 与生命周期的两个路径组仅绑定 `218772daab271bb32df2ac6f9969ace0c9ccbce0` → `8499d5343c5a4510f88a3b13feb58f242d4cdd13` 的已审 blob/mode，仍执行专项真实恢复。

仅分类策略与只读身份解析的已审阅修复可登记为 `reviewed_gate_policy_changed`，仍按精确 blob 和模式匹配，不可涵盖恢复 helper。按镜像 digest 启动时，生产基线 commit 从运行镜像唯一完整 SHA 发布标签解析；无法证明唯一身份则阻断，不使用未知基线绕过重大变更检查。

新增迁移的断言接线可登记为 `reviewed_migration_gate_changed`，仅限明确列出的 VM validator、migration planner、Gate verifier、生产 hook 调用和该迁移断言文件；不允许覆盖 restore、备份格式或信任根。先审阅当前生产基线到断言提交的净差异，再以独立提交登记完整 before/after SHA。匹配必须同时核对路径、Git blob 和模式，额外修改、删除或跨路径复用均不继承审阅；仍执行 specialized 真实隔离恢复，不能以登记代替行为测试。

## 运维资产

Profile 265 的精确审阅为 `aeb410bccc524164bdafbd3db865d4f5f588aced` → `6f5daaaed6e0cbfae2011cfa55b47688f33634eb`：35 项 profile 接线与两项停机奖励 postflight 各自冻结路径集，分别标为 `reviewed_profile_compatibility_changed` 和 `reviewed_reward_cost_postflight_changed`。仅匹配同路径 before/after blob 与模式；不涵盖未修改的 `production.py`、恢复算法、备份格式、ingress、信任根或 VM 生命周期。未来漂移仍阻断，最终提交须重新分类并执行 specialized 真实 PostgreSQL/Redis/Compose 隔离恢复。

Profile 265 候选构建与失败租约的第三批精确审阅绑定 `aeb410bccc524164bdafbd3db865d4f5f588aced` → `99d9fcf97125ef6efc6543692697e85e27412396`，理由为 `reviewed_vm_preflight_recovery_changed`，独立集合 `_PROFILE265_BUILD_RECOVERY_REVIEW_PATHS` 仅含 `release/cli.py`、`release/supervisor.py`、`release/vm-validate.sh`。审阅覆盖这三项完整净 blob：显式 candidate-build 收口、持锁 audit-only 前后核验及零正式状态写、失败证据保留与原 owner 最后提交；validator 同时包含 265 白名单/版本/parent/迁移 290 接线、奖励 postflight 的 264|265 条件及 Go 1.27.2 对齐，不能视为只有 Go pin。旧 35 项兼容和两项 postflight 审阅的 SHA 与路径集保持不变，三组取并集为 39 条净敏感路径。未来 blob、mode、删除、改名和基线漂移，以及未登记的 restore、ingress、信任根等变更仍阻断；显式 full 不能绕过。登记不代替真实专项恢复、完整门禁或生产验真。

Profile 265 镜像代理例外的第四批精确审阅绑定 `aeb410bccc524164bdafbd3db865d4f5f588aced` → `67545c6d6e02f5210574ced9ea5c366688d28b87`，理由为 `reviewed_vm_preflight_recovery_changed`。独立集合 `_PROFILE265_REGISTRY_PROXY_REVIEW_PATHS` 仅含 `scripts/release/vm-validate.sh`，锁定完整净 validator 的 `100755:49dbe1513aafe049a76c5ae7425ae5f8824d73eb` → `100755:242622e8aa9db7d3a911b47031540d4acdc6eef3`；审阅包含既有 265/290 接线、奖励条件、失败收口与 Go 1.27.2 合同，以及仅对构建子命令添加镜像／匿名令牌两个精确主机例外。旧 35+2 批与 `99d9fcf97125ef6efc6543692697e85e27412396` 三路径批完全不变，净敏感路径并集仍为 39。未来 blob、mode、删除、移动、基线漂移与未登记 restore、ingress、trust 均阻断，显式 full 不绕过；登记及本地 Bash 回归不证明镜像在线可达、新 VM Gate、真实专项恢复或生产发布通过。

### Profile 268 精确恢复审阅

本批经用户明确授权，固定生产 BASE `9bf9801a40c4e6732fa81fedbf6ad52f2fa06c62` → 已审 TARGET `bd00d35ebc0b4182070510375ee6878101cfbc7a`。三个互不重叠的冻结路径组共 41 条，路径前缀统一为 `.agents/skills/sub2api-production-deploy/scripts/`：

| 冻结集合 | 数量与范围 | 分类理由 |
| --- | --- | --- |
| `_PROFILE268_COMPATIBILITY_PATHS` | 35 项兼容接线，包含下列 18 条固定路径与 17 条祖先断言 | `reviewed_profile_compatibility_changed` |
| `_PROFILE268_POSTFLIGHT_PATHS` | 2 项：`maintenance/release/activity-reward-cost-postflight.sh`、`maintenance/release/switch.sh` | `reviewed_reward_cost_postflight_changed` |
| `_PROFILE268_FINALIZATION_REVIEW_PATHS` | 4 项：`release/cli.py`、`release/finalization.py`、`release/supervisor.py`、`release/vm_lifecycle.py` | `reviewed_consumed_finalization_changed` |

35 项兼容闭包的固定路径为 `maintenance/181/mask-backup-units.sh`、`maintenance/181/restore-backup-units.sh`、`maintenance/release/context.sh`、`maintenance/release/prepare.sh`、`maintenance/release/promote-backup.sh`、`release/bootstrap_backup_dr_assets.sh`、`release/bootstrap_vm_signer.sh`、`release/gate.py`、`release/profiles.py`、`release/production-recovery-retention-clean.sh`、`release/production-space-clean.sh`、`release/production_cleanup.py`、`release/production_recovery_retention.py`、`release/promote-dr-baseline.sh`、`release/sign-dr-evidence.sh`、`release/sign-gate.sh`、`release/vm-only-validate.sh`、`release/vm-validate.sh`。17 条祖先断言为 `maintenance/release/migration-{number}-assert.sh`，`number` 严格限定 195、232–245、254、285。

第三组独立覆盖 consumed-release 后置 doctor/VM 收口，不得描述为 profile-only；它不改变 PostgreSQL/Redis 协调恢复算法、备份格式或信任根。匹配必须同时核对同路径 BASE/TARGET 的 Git blob 与文件模式；未来内容、模式、删除、改名、额外路径及生产基线漂移均拒绝，不是目录或祖先豁免。最终提交重新分类，未来批次仍需实际审阅及负向测试，不能自动学习候选。

命中本批仍强制 `specialized` 当前 helper 的真实 PostgreSQL/Redis/Compose 隔离恢复、旧 image 兼容及正式签名 Gate。profile 268 保持 `0.2.16-baiyu`、parent 267、仅 migration `296_upstream_cache_guard.sql`；旧 profiles、SQL/checksum 不回写，未知 269 拒绝。最低登记回归为 `.agents/skills/sub2api-production-deploy/scripts/tests/release/test_profile268_recovery_review.py`；登记不证明回归、VM Gate 或生产部署通过。

### Profile 269 精确恢复审阅

用户确认的实际生产 BASE `c4d857235cecdc3458c21b5eec9411f1fd115674` → 已审 TARGET `f14ca8f65e3526370bf24a2fa0bca3ec490448ab`，净变更的 41 条敏感路径按相对 `.agents/skills/sub2api-production-deploy/scripts/` 的同路径 Git blob/mode 精确冻结；权威登记在 `scripts/release/recovery_gate.py`，本地逐项审阅材料另见 `.tmp/account-cache-guard/deployment-sensitive-review.md`：

| 冻结集合 | 数量与范围 | 分类理由 |
| --- | --- | --- |
| `_PROFILE269_COMPATIBILITY_PATHS` | 35 条接线：下述 18 条固定路径和 17 条祖先断言 | `reviewed_profile_compatibility_changed` |
| `_PROFILE269_POSTFLIGHT_PATHS` | 2 条：`maintenance/release/activity-reward-cost-postflight.sh`、`maintenance/release/switch.sh` | `reviewed_reward_cost_postflight_changed` |
| `_PROFILE269_FINALIZATION_REVIEW_PATHS` | 4 条：`release/cli.py`、`release/doctor.py`、`release/finalization.py`、`release/vm_lifecycle.py` | `reviewed_consumed_finalization_changed` |

35 条的固定路径为 `maintenance/181/mask-backup-units.sh`、`maintenance/181/restore-backup-units.sh`、`maintenance/release/context.sh`、`maintenance/release/prepare.sh`、`maintenance/release/promote-backup.sh`、`release/bootstrap_backup_dr_assets.sh`、`release/bootstrap_vm_signer.sh`、`release/gate.py`、`release/profiles.py`、`release/production-recovery-retention-clean.sh`、`release/production-space-clean.sh`、`release/production_cleanup.py`、`release/production_recovery_retention.py`、`release/promote-dr-baseline.sh`、`release/sign-dr-evidence.sh`、`release/sign-gate.sh`、`release/vm-only-validate.sh`、`release/vm-validate.sh`。17 条祖先断言仅为 `maintenance/release/migration-{number}-assert.sh`，number 为 195、232–245、254、285。此闭包的净变化接入 profile 269，版本 `0.2.16-baiyu`、parent 268、仅迁移 `297_upstream_cache_guard_account_scope.sql`；历史 268/296 不回写。

postflight 两条只扩展 269 的停机奖励成本钩子条件，仍在旧写者退出后、新写入前执行并保持失败协调恢复；最后四条是独立发布终结及 doctor 语义，不得与 35 条 profile-only 合并。`cli.py` 的显式 preserve 模式、`finalization.py` 的 schema 2/证据绑定、`vm_lifecycle.py` 的同 boot 活体/所有权检查及 `doctor.py` 的谓词拆分须单独执行正负向验证；本批不含 `supervisor.py`。历史 268 审阅的生产 BASE、TARGET、blob/mode 与第三组 `supervisor.py` 保持冻结，不因该批登记而扩张。

新增/删除/改名、额外敏感路径、任一 blob/mode 或 BASE 漂移仍报 `full/recovery_change_requires_review`；`--recovery-gate-mode full` 不解除阻断。本批净差异未触及协调 restore、快照、备份格式或信任根，仍强制 `specialized` 当前 helper 的真实 PostgreSQL/Redis/Compose 隔离恢复、旧镜像兼容及正式签名 Gate。最低登记 `scripts/tests/release/test_profile269_recovery_review.py` 与后置收口、doctor、postflight 故障回归；登记不证明 VM Gate 或生产发布已完成。

### `ops-readonly-assets`

只有以下条件全部成立才适用：

- 最终 diff 仅包含 skill 文档、reference、测试，或固定字段的只读巡检脚本。
- 脚本不接受任意远程命令，不写远端文件，不修改数据，不控制服务，不读取或输出 secret。
- 不进入 Dockerfile、Compose、应用二进制、systemd unit、生产安装流程或自动备份入口。
- 对最终 diff 执行引用检查、脚本测试、严格 review、skill 校验和 `git diff --check`。

该类别不构建镜像、不切换应用、不创建数据库恢复点。提交推送后只做适用的只读健康检查；镜像、VM、迁移和切换字段写 `not_applicable`，不能伪造 candidate。

### `ops-control-assets`

任何具备以下能力的资产至少属于本类别：

- 远程写文件、修改配置、数据或备份。
- stop/start/restart/mask/unmask systemd 或容器。
- 执行 migration、恢复、清理、晋升或生产维护动作。
- 位于 `deploy/` 且不能证明属于应用构建链，但可供人工操作生产。

`rg` 未发现运行时引用不能把控制脚本降级为只读资产。该类别只有在证明不进入应用构建、镜像或运行时后，才可免应用镜像构建和切换；仍必须：

1. 给出生产写操作方案并获得用户确认。
2. 执行 shell/Python 语法、故障注入、幂等和失败恢复测试。
3. 经过严格 reviewer 批准。
4. 按影响面执行备份、恢复点、停写和回滚门禁。
5. 更新目标资产时记录旧文件 checksum、目标 checksum 和恢复步骤。
6. 现场验证受影响服务、备份和双路径健康。

`cleanup-production` 是本类别的固定维护入口：它不安装运行时资产、不切换应用，但会删除精确计划内的旧 full-SHA image 或无容器引用的 dangling layer，并执行容量有界 BuildKit GC，因此必须先 dry-run，并以同一 `plan_sha256` 绑定 apply；不能替换成 `image prune` 或 `system prune`。

涉及 Dockerfile、Compose、build/install 脚本、当前自动化入口或应用 runtime 的变更，不属于纯运维资产，必须回到 `build-chain` 或 `dev-gated`。任何不确定情况从严处理。

## 独立插件包

只有以下条件全部成立，才允许 `plugin-package`：

- 最终产品改动限定在一个独立插件目录及其插件私有测试、来源锁、许可和维护文档。
- 不改变 `backend/pkg/pluginapi/`、宿主 `plugin_*` service/repository/handler、Manifest parser/schema、Admin UI API、`/admin/plugins/:pluginKey` 路由、原生声明式渲染器、宿主前端插件壳、v1 iframe 兼容、migration、`plugins.*` 配置语义、Dockerfile 或 Compose。
- 新包声明的 Host API、protocol、transport、UI Bridge、`admin_ui` 和全部必需 host features 已由当前生产宿主实现；Native 页面只能使用已发布的受控组件和绑定能力。
- 插件版本独立递增；宿主 `VERSION` 和 release profile 不因纯插件包变化而改变。
- 插件自己的 `go.mod/go.sum`、UI `package.json/pnpm-lock.yaml` 和包内打包工具仍可属于 `plugin-package`；它们只构建插件产物，不能被误判为宿主 Docker build-chain。共享工具链或根 workspace 变化仍从严升级分类。

该类别的正式产物是受信签名的 `.s2plugin`，不是应用镜像。纯插件包发布不构建宿主镜像，不新增 release profile，也不生成应用 candidate image。必须：

1. 从干净、已提交且可追溯的完整 40 位 SHA 构建，记录插件 ID、版本和来源锁。
2. 构建 Linux amd64、arm64 两个包，核对 manifest、逐文件 SHA、`SHA256SUMS`、架构、许可证和敏感文件排除；若声明 Manifest v2 Native UI，核对 `ui.definition` 位于 `ui/`、进入签名哈希、通过大小/深度/节点/文本/图标/绑定/动作校验，且两架构定义语义一致。
3. 使用工作区和输出目录之外的 Ed25519 PKCS8 私钥签名；报告只记录 `key_id` 和验证结果，不复制私钥或公钥原文。
4. 在 VM8211 当前兼容宿主上验证首次安装保持 disabled、按 UI 类型选择入口、v1 iframe 回归、Native 单页深链接/停用态/错误态/草稿与 Action、秘密隔离、enable/disable、升级排空、失败回滚、数据库原包恢复和每个模拟实例的版本/binary SHA/Health。
5. 生产远程写前单独取得授权。首次安装先通过 list/Get 证明同插件 ID 不存在，再使用 `POST /api/v1/admin/plugins/upload`；升级使用 `POST /api/v1/admin/plugins/:id/upgrade`，multipart 字段均为 `plugin`。即使当前宿主允许部分非运行状态的同 ID upload，也禁止用它绕过维护升级。
6. PostgreSQL artifact/installation 是跨实例权威状态，本地 `plugins.data_dir` 只是校验后运行副本；不手工逐机复制包，但必须逐实例核验恢复完成。
7. 保留上一已验证包、版本、SHA 和恢复证据。升级前不得主动停用 Scoped 插件来解除 strict；失败时确认旧 installation 快照、旧包、受管范围和运行态恢复。

当前 `scripts/release.py deploy-*` 不实现插件包发布，不得用应用 Gate、candidate image 或 release profile 冒充插件包 Gate。

上传包、保存秘密、启用插件、启用具体账号/模型和执行真实采集是不同授权。未获后续授权时，首次安装止于 disabled，升级只恢复原启用状态和原受管范围，不扩大配置。生产默认 `plugins.allow_unsigned=false`；禁止为安装开发包临时放宽。

若 Host API、必需 feature、Manifest parser/schema、`admin_ui`、管理接口、`/admin/plugins/:pluginKey` 路由、原生渲染器、宿主 iframe、migration、包校验或运行目录规则随插件一起变化，`plugin-package` 不成立。先按 `dev-gated` 或 `build-chain` 发布宿主，再对兼容插件包执行本节流程。

## 严格纯前端

只有以下条件全部成立，才允许 `frontend-direct`：

- 每个变更文件都在 `frontend/` 下。
- 变更只涉及 UI 实现、样式、静态资源或严格前端测试。
- 不涉及 API client、请求/响应序列化、共享 API 类型或生成契约。
- 不涉及登录、OAuth、JWT、refresh token、session 或运行时配置语义。
- 不涉及 `package.json`、`pnpm-lock.yaml`、workspace 或 package manager 配置。
- 不涉及 Vite、TypeScript、代码生成、Docker、构建脚本或工具链。
- 不包含难以审计的 upstream merge、大量生成文件或异常大删除。

即使是纯前端，也必须：

1. 在 生产节点 `${APP_SOURCE_DIR}` 用完整根 `Dockerfile` 构建。
2. 执行类型检查和相关前端测试。
3. 记录 `candidate_image_id`、`pre_switch_image_id` 和可用的 `older_fallback_image_id`。
4. 在生产切换前用本地 Vite 加载页面，但将 `VITE_DEV_PROXY_TARGET` 指向 VM Gate；验证登录、变更页面、静态资源、关键 API 和浏览器 console。
5. 切换后再次验证生产页面；本地 Vite 不得启动或依赖本地后端。

`docs/legal/`、根目录配置或任何前端构建依赖变化都不满足“所有文件均在 `frontend/`”的条件。

## 构建链改动

以下任一变化均属于 `build-chain`，必须先在 VM 构建和验证：

- 根 `Dockerfile`、`deploy/Dockerfile`、镜像 stage、基础镜像参数。
- build script、编译器、工具链、workspace 或安装脚本。
- `backend/go.mod`、`backend/go.sum`。
- `frontend/package.json`、`frontend/pnpm-lock.yaml`。
- pnpm、Go、Node、包管理器版本或依赖安装逻辑。

VM 构建规则：

- 使用 VM `${APP_SOURCE_DIR}` 固定工作树。
- 构建完成后必须在 `sub2api-dev` 完成完整验证。
- 从 VM 导出已经验证的 `candidate_image_id`，传到 生产节点。
- 若 profile 已接入 skill 发布入口，使用 `python .agents/skills/sub2api-production-deploy/scripts/release.py deploy-start --profile <profile> --commit <full SHA> --mode blue-green|downtime`，再用 `status/wait/verify-result` 收口；候选只在 VM 构建，生产节点 只验签、导入和核对 image ID。
- 生产节点 不得重新构建同一个候选。
- VM 空间或依赖无法安全满足时停止，不得退回 生产节点 未验证构建。
- 构建链在 VM 至少执行五次空间门禁：构建前、构建后、导出前、导入前、导入后；同时检查 Docker Root Dir、containerd、`/tmp` 和传输临时目录。
- 构建峰值必须包含镜像层、解压空间、压缩归档、缓存增长、开发数据库恢复副本、migration 临时空间和旧镜像回滚预留。任一空间不足时停止，禁止自动重建或改到 生产节点 构建。

## 开发门禁改动

以下改动属于 `dev-gated`：

- `backend/`、数据库行为、migration、配置语义或共享契约。
- 非严格纯前端的 fork/upstream 同步。
- 前后端混合改动。
- 分类无法确定的改动。

统一代理绑定从旧双字段迁移到 `accounts.proxy_id -> proxy_bindings.id` 时，属于 migration 加跨 API 契约变更，必须执行 specialized 数据门禁与 VM Gate。迁移 `284_unified_proxy_bindings.sql` 已纳入 pending profile 257 的 `new_migrations`；当前 SQL 原始字节 SHA-256 已登记为 `de0adde07c5dd930aa1cccf9e68d6c55958fd7ea16323d746019c7c97481afe3`，修改 SQL 必须重算；测试和 Gate 未通过前不得误称已发布。历史 `279_proxy_ip_groups.sql` 不可修改。已检查的本地、VM、生产与备份目录未见 256 资产，但不能证明从未签名或发布；保守保留 256 原合同，当前 profile 257 的 parent 为 256。

不触及构建链的普通 `dev-gated` 可以在 生产节点 构建一次，生产继续运行旧镜像，然后按确切 image ID 传给 VM 验证。验证通过后，生产只使用 生产节点 已构建的同一镜像。

开发联调阶段直接使用 VM Gate 的 candidate 服务验证前后端契约。允许在本机执行 Go、TypeScript、Vitest 等静态/unit 门禁，但禁止启动本地后端来替代 VM Gate；前端页面也不应指向一个不存在的本地 API。

### 浏览器服务目标检查

开始浏览器 smoke 前必须记录以下脱敏事实：

- 页面地址和 API 代理目标属于本机 Vite + VM Gate，或两者都属于 VM Gate；
- 页面显示的版本与 candidate/version evidence 一致；
- 关键 API 至少有一次真实成功响应，且响应不是前端缓存或空状态兜底。

本机 `3000` 页面在没有后端（常见为 `8080` 未监听）时可能保留登录状态、展示旧版本号或把接口失败渲染为空列表。此时只能记录为“前端壳 smoke”，必须切换到 VM Gate 重新验收，不能报告功能通过。

## 平台验证边界

本地主机缺少目标平台工具时，不得把“命令无法执行”写成通过，也不得临时改用语义不同的 shell。特别是 Windows 本地没有 `bash` 时：

- Go、TypeScript、Vitest 等可跨平台检查继续在本地执行。
- `bash -n`、Caddy/Nginx shell 测试、Linux 权限和容器运行时测试必须在受控 Linux 环境执行；需要 VM Gate 的发布优先放入同一 candidate 的 VM 验证阶段。
- 报告分别记录 `local=not_checked (tool unavailable)` 和 `vm=pass|fail`，不能用 VM 结果伪装成本地执行结果。
- 若 Linux-only 检查没有进入自动 Gate，必须在提交或生产切换前显式执行并保存结构化证据；无法执行则停止，不得因脚本来自 upstream 而跳过。

## 本地资源控制

本地开发机默认使用低峰值模式，避免 Go 编译、测试和前端门禁同时抢占 CPU 与内存：

- 开发阶段只运行受影响包，保留 Go 测试缓存，不加 `-count=1`：

  ```text
  go test -p 2 -parallel 2 ./internal/<affected-package>/...
  ```

- 最终 Go 全量门禁在 `backend/` 目录执行一次：

  ```text
  go test -p 2 -parallel 2 ./... -count=1
  go test -tags=unit -p 2 -parallel 2 ./... -count=1
  ```

- 全量 Go、unit-tag、Vitest、typecheck 和前端生产构建必须串行执行，不使用并行工具调用同时启动。定向轻量检查可以并行，但不得与上述重量级门禁重叠。
- reviewer 或测试产生修复后，先用缓存运行受影响包；工作树稳定后再执行最终全量门禁。最终全量发现问题并修复时仍须重新跑完整门禁，不能用资源限制跳过验证。
- `-p 2` 限制并行包数，`-parallel 2` 限制包内并行测试；它们不降低测试覆盖。正式 Linux server 仍由 VM 根 `Dockerfile` 构建，本地不额外生成生产二进制。

CI、VM 和生产构建不得继承本地 `GOFLAGS`、`GOMAXPROCS` 或进程优先级设置。本规则只约束本地命令参数，不修改用户级或系统级 Go 配置。

## 上游合并审计

fork/upstream merge 的 reviewer 发现必须先归类，再决定是否阻断：

```text
发现
  +-- 合并冲突或融合代码新引入的回归 -> 修复后重跑门禁
  +-- 合并前 fork 与目标 upstream 均存在 -> 既有风险，按当前严重度决定是否阻断
  +-- 明确计划要求的行为             -> 用需求、实现和测试三方证据确认
  +-- 无法证明来源或影响              -> 从严视为当前阻断项
```

- “不是本次引入”不能自动放行 P0/P1；若风险会破坏本次迁移、数据、鉴权、调度或回滚，仍必须阻断。
- “官方也这样实现”不能替代 fork 行为验证；冲突文件要同时覆盖 fork 定制和官方新增能力。
- 明确设计行为不能仅凭口头解释排除，应有计划条目、代码路径和回归测试。例如复制上游账号是否保留绑定、是否默认可调度，必须按产品语义验证。
- 非阻断的既有技术债只在报告中简述影响和兜底，不混入大规模官方 merge；需要修复时另开小范围变更和并发/故障测试。
- 最终提交前再次核验固定 upstream SHA、merge parents、无冲突、生成文件幂等、迁移/依赖是否按计划变化，以及工作区无未暂存修复。

### 合并提交门禁

fork/upstream merge 在创建提交前必须完成以下检查：

1. 用 `git rev-list -n 1 <tag>` 解析目标 tag，并断言它等于固定的 upstream commit。该写法在 PowerShell 中也稳定；不要依赖可能被 shell 解释的 `^{}` 表达。
2. 合并期间记录 `MERGE_HEAD`；提交后用 `git show -s --format=%P HEAD` 断言第二父严格等于目标 upstream commit。
3. 除普通 `go test ./...` 外，先用 `rg -n '^//go:build'` 识别适用的 build-tag 测试。fork/upstream merge 涉及后端或测试接口桩时，在 `backend/` 目录执行完整 unit-tag 包集：

   ```text
   go test -tags=unit -p 2 -parallel 2 ./... -count=1
   ```

   普通全量测试不会自动包含 `//go:build unit` 文件，不能用它替代该门禁。
4. Ent/Wire 等生成文件先生成并暂存，再执行第二次相同生成命令；第二次生成后 `git diff --name-only` 和 `git ls-files --others --exclude-standard` 都必须为空，避免漏掉生成器新增的未跟踪文件。
5. 测试或 reviewer 产生任何后续修复后必须重新执行 `git add -A`。提交前同时满足：无 unmerged path、`git diff --name-only` 为空、`git ls-files --others --exclude-standard` 为空、`git diff --cached --check` 通过。
6. 分别核验 migration 和依赖差异。已发布 migration 不得漂移；新增 migration 必须符合重编号计划；计划声明无依赖变化时，`go.mod/go.sum/package.json/pnpm-lock.yaml` 的差异必须为空。

提交后再次执行父提交、目标 tag、migration 集合和工作区 clean 检查，再允许 push。不得复用修复前的暂存区或测试结论。

## 完整构建流水线

所有应用产物类别，包括 `frontend-direct`，都必须经过仓库根 `Dockerfile` 的完整多阶段流水线：

```text
frontend source
  -> pnpm install --frozen-lockfile（BuildKit cache）
  -> pnpm build
  -> dist 嵌入 backend/internal/web/dist
  -> Go release build（module/build cache）
  -> PostgreSQL client + runtime image
```

当前根 `Dockerfile` 使用固定缓存标识：

- `sub2api-pnpm-store`
- `sub2api-go-mod`
- `sub2api-go-build`

VM Gate v2、历史 Gate v1 与 VM-only 三个构建入口共用 `vm-build-common.sh` 的 `vm_build_docker`／`vm_build_candidate`。它从原环境一次合并 `NO_PROXY`／`no_proxy` 例外，仅添加既有镜像主机 `docker.m.daocloud.io` 与其匿名令牌主机 `m.daocloud.io` 两个精确例外，不使用域名通配或公司后缀，将相同列表以两种大小写传给构建子命令；父环境与 HTTP/HTTPS/ALL 代理保持原样。该范围同时覆盖 BuildKit 客户端的匿名 token 请求，不替代 daemon 的网络配置。发布脚本不得自动重启 Docker、清空全局代理、动态切换基础镜像来源或降低 Go 版本。当前固定官方来源继承既有官方域名代理规则，不新增 Docker Hub 的 NO_PROXY 例外；旧镜像站两个精确例外仅保留兼容。显式获批的 VM 出口维护与发布脚本分离，须先记录精确配置差异、服务影响、回退和实际 builder 验证结果。metadata EOF 应先以只读 manifest 对照区分代理传输问题、权限错误和缺失镜像，不能仅凭匿名 token 请求失败推断 401/403。回归以真实 Bash 覆盖三个入口、原例外合并、父环境隔离和失败退出码；validator 新 blob 仍须在源码提交后独立精确审阅，历史批次不回写。

`deploy/docker-compose.dev.yml` 的 build context 指向仓库根，并使用根 `Dockerfile`。`deploy/Dockerfile` 与根 Dockerfile 的差异本身属于构建链改动，不能在不分类的情况下切换。

禁止：

- 只构建前端 layer。
- 跳过 Go 后端 release build。
- 把本地 `frontend/dist` 直接复制到生产。
- 用不同构建主机重新生成“等价”镜像来代替传输已验证镜像。

## 固定工作树与缓存

发布进程身份与构建依赖前置修复另经独立审阅，精确绑定生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` 到实现 TARGET `1a6271af98027b67e63dfb24915aaf11ab395974`。`_PROCESS_BUILD_PREFLIGHT_REVIEW_PATHS` 仅登记 `release/{cli.py,finalization.py,observer.py,plugin_supervisor.py,process.py,supervisor.py,vm-build-common.sh,vm-only-validate.sh,vm-validate.sh,vm_build.py,vm_validate.py}` 十一条同路径旧/新 Git blob 与模式，理由为 `reviewed_process_build_preflight_changed`。两项新 helper 的旧状态必须不存在；历史 48 条 profile274 登记原样保留，其中两个 validator 因新字节不再命中旧登记。当前净敏感闭包为 57 条：旧登记仍匹配 46 条，本批精确匹配 11 条。未来 blob、模式、删除、改名、额外路径和生产基线漂移继续阻断。该登记只允许当前实现进入 specialized 真实专项恢复与新签名 Gate，不证明构建、Gate、生产发布或完整灾备基线通过。

固定路径以 [architecture-and-current-state.md](architecture-and-current-state.md) 为唯一事实源。构建任务必须先读取该文档，再使用其中定义的 生产节点/VM 源码、部署和 `data-dev` 路径；本文件不单独维护第二份路径表。

构建前确认：

- `.sub2api-deploy-worktree` marker 存在。
- `origin` 是用户 fork。
- 除 marker 外没有 tracked/untracked 改动。
- 已选择完整 40 位 commit SHA。
- 不创建每个 commit 一个新源码目录。
- 复用实际构建主机的 BuildKit 和依赖缓存。

发布流程禁止执行 `docker system prune`、缺少缓存上限或保留量的 builder prune，禁止删除数据库、Redis、data、backup 或仍被容器引用的 image。VM 空间在白名单对象清理后仍不足时，唯一允许的缓存回收是版本化清理器执行一次 `--all`、`max-used-space=1gb`、`reserved-space=1gb` 的容量有界 BuildKit GC；`--all` 不得脱离后两项边界单独使用。

## 镜像身份与传输

使用唯一 full-SHA tag，例如：

```text
sub2api:baiyu-<base-version>-<full-commit-sha>
```

构建后记录：

- 完整 commit SHA。
- full-SHA tag。
- `candidate_image_id=sha256:...`。
- `docker image inspect` size。
- 构建时间、应用版本和构建主机。

跨机传输必须：

1. 按 image ID 执行 `docker save`，不能依赖浮动 tag。
2. 对准确的 gzip 压缩字节计算 SHA-256。
3. 目标端校验传输 SHA-256。

传输前后还要核验临时归档所在文件系统和 Docker/containerd 空间；不得把 Docker Root Dir 的可用量当作 `/tmp` 或 containerd 空间的替代证明。
4. 捕获 `docker load` 后的 loaded image ID。
5. 断言 loaded ID 等于 `candidate_image_id`。
6. 在目标端显式执行 `docker tag <candidate_image_id> <full-sha-tag>`。
7. 最终断言源端和目标端 full-SHA tag 都指向同一 image ID。

导入前目标 Docker Root Dir 可用空间至少为镜像 inspect size 加 `2 GiB`；导入后至少保留 `2 GiB`。使用 `/tmp` 中间文件时，单独检查其所在文件系统。空间不足时立即停止，只能清理过期 `/tmp` artifact 或已证明无容器引用的单个旧 Sub2API image。


## Profile 274 的精确恢复审阅

当前 profile 274 保持 `0.2.17-baiyu`，parent 为 273，仅新增 `301_upstream_cache_guard_admissions.sql`；历史 273 及全部旧 SQL/checksum 保持不可变，下一未登记 profile 275 拒绝。

本批实际生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` 到已独审 TARGET `aca670e896ffa0e0e54204f1e6c33c205d5160f5` 的 48 条敏感净差异，按三组显式路径和同路径旧/新 Git blob、文件模式冻结：41 条 profile 兼容接线、5 条 migration 301 Gate 接线、2 条停机奖励 postflight 接线。权威登记为 `recovery_gate.py` 的 `_PROFILE274_COMPATIBILITY_PATHS`、`_PROFILE274_MIGRATION_GATE_PATHS`、`_PROFILE274_POSTFLIGHT_PATHS`；新增 301 helper 的旧状态必须不存在。任何未来字节、模式、删除、改名、额外敏感路径或基线漂移继续阻断，历史登记保持不变。

本批不改变恢复算法、备份格式或信任链，按 `specialized` 执行当前 helper 的真实隔离恢复与新的签名 VM Gate。301 将会话 JSON 的逐请求 admissions 迁出，必须先停止旧写者，只允许 `downtime`，失败采用 `coordinated_restore`；旧镜像健康 smoke 不代表旧镜像可继续写新结构，也不代表可直接回退镜像。VM 的旧镜像健康步骤不豁免，301 仍须有 checksum、preflight、postflight、vm_semantics、verified_replay 证据。

回归入口 `test_profile274_recovery_review.py` 固定 48 条 literal 对象、互斥分组及全部历史登记，并验证每条路径的 blob、mode、delete、rename、BASE 漂移和额外恢复/信任/传输文件拒绝。登记与本地测试不能替代最终 SHA 的完整 release suite、真实专项恢复、生产验真或灾备基线晋升。


### 进程存活身份与构建依赖前置合同

应用 runner、独立插件 runner 与 consumed 发布 finalization 统一使用 `release.process.process_identity`。Windows 显式声明完整 HANDLE 和 Win32 调用类型，使用同一句柄在读取创建时间前后执行 `WaitForSingleObject(handle, 0)`：已终止返回无存活身份，等待超时才允许返回原格式的创建时间 token。保留进程句柄不代表进程仍存活；真实退出码 259 也不能以 `STILL_ACTIVE` 数值推断存活。访问拒绝、等待失败或时间查询失败按未知阻断，取得的句柄最终关闭。Linux 的不存在 PID 和僵尸/退出状态没有存活身份，权限、格式和读取异常继续阻断。三入口不得各自维护弱化实现；finalization 保持既有未知身份错误合同。

五个固定 registry 依赖统一使用 Docker Hub 官方来源：`docker.io/library/node:24-alpine`、`docker.io/library/golang:1.27.2-alpine`、`docker.io/library/alpine:3.21`、`docker.io/library/postgres:18-alpine` 及 `docker.io/docker/dockerfile:1.7`。四个基础镜像的声明与严格证明校验必须同步，旧镜像站引用即使与 pinned ref 自洽也拒绝；不在失败时自动切回镜像站。每个角色仅按 tag 读取一次原始 index，严格校验 JSON、mediaType 和 4 MiB 上限，以完整原字节的长度及 SHA-256 派生 root descriptor，再按该 digest 独立复读并核对原字节。禁止使用 `imagetools inspect --format '{{json .Manifest}}'` 获取描述符：已验证的 Buildx 会先加载全部平台的 config、SBOM、provenance，并重复解析 tag；metadata 阶段不得请求 blob。随后获取唯一 `linux/amd64` 子 manifest，严格核对独立描述符的精确长度、mediaType、原字节 SHA-256 和 config/layer 描述。首个 tag 原字节不裁剪 LF、不重排 JSON；digest 复读仅在独立预期长度加一且末字节为 LF 时允许去除工具追加的一个 LF，文件原生尾 LF 始终参与原始摘要。

准备生产恢复输入前，使用现有 `docker` driver、显式 `default` builder 和 `linux/amd64` 平台完成一次无 `RUN` 的真实 BuildKit solve。最终 scratch stage 从四个基础镜像分别 `COPY /etc/os-release` 并导出核对，所有来源均可达；frontend 通过同一 digest 的 `BUILDKIT_SYNTAX` 被实际执行。config/layer 内容由 BuildKit 的内容寻址校验承担。该检查证明 resolver 和文件物化，不证明后续 apk/npm/Go 下载、编译或镜像站持续可用。

有界只读 proof 绑定 release、完整 commit、Dockerfile/helper SHA、五角色 index/manifest digest 与 config/layer 描述、四份物化文件 SHA，以及 builder、daemon/context/endpoint 的非秘密身份摘要。proof 以 canonical JSON 加 LF 形成 SHA，严格校验后一次绑定 manifest 并纳入 Gate 签名。Gate v2、历史 Gate v1 的新执行和 VM-only 均消费同一合同；发送候选前只复核 proof、源码和实际 builder/platform 身份，不重复 solve，也不重新解析 tag。正式候选通过 `buildx build --load` 使用同五个 pinned ref；调用方只能提供 COMMIT/VERSION/DATE/tag，不能通过后置参数覆盖依赖、平台、builder、Dockerfile 或 exporter。历史签名证据保持原字节，不补字段。

依赖和候选均不自动重试、不切换镜像源、不修改正式 daemon/global 代理。诊断仅返回固定原因码、阶段、角色、已知 HEAD/GET 或 unknown，以及 `retry_count=0`；成功的 5/5 必须同时有一次 solve 的完整 proof。raw metadata、stderr、身份端点和构建日志仅留远端私有目录（0700，日志0600），本地只接收有界白名单 proof。依赖失败与 `candidate_build` 分开记录，未取得正式收口资格时继续阻断；原本运行 VM 的 validator 内部 proof 阶段失败使用精确 `reconcile-vm-preserve --failed-stage build-dependencies`；CLI 早期依赖检查尚未启动 validator、远端 Gate 和 raw log 均不存在时使用既有 `pre-validator` 分支。正式入口仍须复核原 worker 退出、同 owner/boot、无候选/签名/生产副作用后保留 VM 并释放租约，不按同名阶段猜测收口资格，不扩宽旧 candidate 合同。


### BuildKit 依赖证明的精确审阅

经独立审阅，本批固定生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` → 实现 TARGET `89e105dc1618e05018a26a8053f5a8b710db8e98`，仅冻结 `release/cli.py`、`gate.py`、`manifest.py`、`supervisor.py`、`vm-build-common.sh`、`vm-only-validate.sh`、`vm-validate.sh`、`vm_build.py`、`vm_only.py`、`vm_validate.py` 十条同路径 Git blob 与模式。权威组为 `_BUILDKIT_DEPENDENCY_REVIEW_PATHS`，理由 `reviewed_buildkit_dependency_proof_changed`；其中两个新 helper 的生产旧状态必须不存在。原 `_PROCESS_BUILD_PREFLIGHT_REVIEW_PATHS` 及全部历史 TARGET 不回写，其他未变化的路径继续匹配各自历史审阅。

本批覆盖五角色 digest 锁、一次真实物化、proof 下载/绑定及签名验证、三入口消费、早期生产快照绑定与严格 proof 失败收口；不修改生产数据恢复算法、备份格式或信任根。最终候选仍须 `specialized` 真实隔离恢复、新签名 VM Gate 及生产验真。`test_buildkit_dependency_recovery_review.py` 固定十项 literal 对象与历史登记，逐项拒绝 blob、mode、删除、移动、BASE 漂移和额外敏感路径。登记不自动学习未来候选，不以目录或祖先关系豁免；本地测试与真实依赖 solve 均不能替代应用构建或生产发布。

### 官方镜像来源的精确审阅

官方来源变更单独冻结生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` → 实现 TARGET `3dcb4c0de414bfc2165b55722e22599287a20b80` 的两个 helper：`release/vm-build-common.sh`、`release/vm_build.py`。权威组为 `_OFFICIAL_REGISTRY_SOURCE_REVIEW_PATHS`，理由 `reviewed_official_registry_source_changed`；两条路径在生产 BASE 均须不存在，候选逐项匹配精确新 blob 与模式。源码仅将四个基础镜像前缀改为 `docker.io/library/`，版本、frontend、平台、builder、digest 校验、一次 solve 和三入口合同保持不变。

旧十路径 BuildKit 登记和十四路径 Windows 状态登记均保持冻结；额外敏感路径、删除、改名、模式、BASE 或任一 blob 漂移继续阻断。该来源变更仍走 `specialized` 真实隔离恢复及新 Gate，不要求因切源重做 Full DR。获批 VM 出口维护另以精确计划执行，不进入自动发布脚本；维护、离线 fixture 或官方依赖物化均不能替代应用构建、签名 Gate 和生产验真。

### 原始 index 解析的精确审阅

`_RAW_INDEX_RESOLUTION_REVIEW_PATHS` 独立固定生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` → 实现 TARGET `32aeb69419151beb04610e7ae4452b955c17bf3e`，仅 `release/vm-build-common.sh` 的旧状态不存在、新对象 `100644:789b66786b903716d2756b328891688e193ebf33`，理由 `reviewed_raw_index_resolution_changed`。以 tag 原字节派生初始内容承诺，再按同仓库 digest 复读逐字节确认，不冒称独立 tag-header descriptor 校验。旧官方来源、BuildKit、Windows 与历史登记不回写，未来对象、模式、删除、移动、BASE 和额外敏感路径继续拒绝。回归 `test_raw_index_resolution_recovery_review.py` 固定 literal 对象和历史前缀；最终完整 release suite、specialized 真实恢复、新候选、新签名 Gate 及生产验真仍必需，不因该修复重做 Full DR。


### 隔离 probe 所有权与失败保留的精确审阅

独立登记 `_VM_FAST_FIXTURE_PRESERVE_REVIEW_PATHS` 固定实际生产 BASE `c88f06e57a829438595263d524e02219aa2f5a2e` → 实施 TARGET `85d7274703ad07570403e501ecb9b66c8f0218ea`，仅三条同路径 Git blob 与模式：

| 相对 skill scripts 路径 | BASE 对象 | TARGET 对象 |
| --- | --- | --- |
| `release/cli.py` | `100644:c7b1c9b4bb633a7474bc9761b3d9b4f3a710558e` | `100644:0a28894545be615437e07bc94ae1c4b83cb993ff` |
| `release/vm-validate.sh` | `100755:e45e1bbd9d972f16823b64054646500c91c5ea90` | `100755:840a1eda0a603c13fa9d941edfddbfee46e81d00` |
| `release/vm_fast_fixture_preserve.py` | 不存在 | `100644:b651bbeb4020a740afb504dddb13e606cefeb3f8` |

分类理由为 `reviewed_vm_fixture_ownership_preserve_changed`。完整净 validator 同时包含应用角色恢复对象、配置角色核验和同族失败退出码/输出先持久化修复；新增 helper 是专事故保留收口，不修改生产 PostgreSQL/Redis 协调恢复算法、备份格式或信任根。该 helper 已明确列入恢复敏感文件，不按目录、祖先或事故类型豁免未来变化。

历史各路径集合和登记前缀保持冻结；任何未来字节、模式、删除、改名、BASE、额外敏感路径及新增 helper 旧状态不为空均拒绝，显式 full 不能解除未知变化阻断。`test_vm_fast_fixture_recovery_review.py` 独立固定 literal 对象、逐项负例和当前分类 AST 的唯一登记增量；旧 raw-index AST 在其固定登记提交验真，不把新登记写回历史。最终仍须新完整 SHA、干净推送、新候选、新签名 VM Gate 及生产验真；精确登记与本地/隔离回归不等于发布完成。


## 可选图片工具与 profile 276

历史 profile `276` 使用版本 `0.2.18-baiyu`、parent `275`，仅新增 `303_group_strip_optional_image_tools.sql`。新字段默认 false；禁图组自动清可选声明，允许组由 strip_optional_image_tools 控制，明确图片请求仍校验。旧 275 及更早 profile、SQL、checksum 与精确恢复审阅不可变；profile 276 继续保留 downtime 和祖先 migration 301 的旧写者退出与 coordinated_restore 合同。profile 278 为 `0.2.20-baiyu`、parent 277、无新增 migration，保留为历史；profile 279 为 `0.2.21-baiyu`、parent 278、无新增 migration，保留为历史；历史 profile 280 为 `0.2.22-baiyu`、parent 279、无新增 migration；历史 profile 281 为 `0.2.19-baiyu`、parent 280，新增 305/306；未知 282 拒绝。


统一可信度摘要保留历史 profile `280`：`0.2.22-baiyu`、parent `279`、`new_migrations=[]`。历史 279 的版本、parent、Gate、SQL 和checksum不回写；当时的 Python/Shell/signer/备份/清理入口接纳280并拒绝未登记281；历史281合同见后续说明；当前282见末节。对外摘要与前后端协调切换，旧后台采样写者停止后启用新版；本地定向检查不证明VM Gate或生产发布。


## Profile 281 官方同步合同

历史 profile `281` 为 `0.2.19-baiyu`、parent `280`，固定官方目标为 `a9240d5016c226b341242a8c54a01a8605cbbc72`，版本直接继承官方源码 `VERSION=0.2.19`。历史 280 的 `0.2.22-baiyu` 及全部旧 profile、SQL、checksum 与精确恢复审阅保持不变。官方 247/248 与本地既有迁移冲突，仅将新增 SQL 原始字节重编号为 `305_scoped_admin_api_keys.sql`、`306_group_image_count_billing.sql`，按此顺序纳入 `new_migrations`；不回写本地旧 247/248 或数据库记录。

Python profile、VM validator、Gate/DR signer、自测 bootstrap、生产 prepare/context、祖先 297/298/299/301 manifest 断言、备份和清理入口同步接纳 281，当时未登记282继续拒绝。281 保留 downtime、旧写者退出及 coordinated_restore 合同；新增管理员作用域密钥和分组图片按张计费字段。登记与本地测试不证明 VM Gate、真实 PostgreSQL 升级、生产部署或线上行为；恢复敏感脚本变化仍按最终 blob/模式分类，既有精确审阅和豁免不扩张。

- `305_scoped_admin_api_keys.sql`：原始 SHA-256 `0c4c22f564f276fb305a54cf2d6c4b1a6179d748d5d8b74a3b99676282355bf6`；Gate strip checksum `03445774e2dfad32da9e23279193d1bca02953896bc3d3b8a87ba0b36b6ed577`。

- `306_group_image_count_billing.sql`：原始 SHA-256 `c91d6d31937658e71c68fa3af6a26fc47380f61243a681ac275aeb4706b242ab`；Gate strip checksum `a872dde339b19f311feb5fa6fd85c8ff7b11d69794c35a18e2086d9846b3499c`。

## Profile 282 用户默认分组倍率合同

当前 profile `282` 使用同版本 `0.2.19-baiyu`、parent `281`，`new_migrations` 精确为 `["307_user_default_group_rate_percent.sql"]`。307增加可空的 `users.default_group_rate_percent DECIMAL(20,10)` 与独立的 `user_group_rate_invalidation_outbox`；百分比有限且非负，NULL无默认、0明确免费，单组覆盖优先。旧profile、357份既有SQL、checksum及恢复审阅不回写；历史281仍为parent280和305/306。

Python/Shell/VM validator/Gate与DR signer/备份/清理/祖先297、298、299、301断言同步接纳282，未知283拒绝；正常prepare和VM验证仅接受当前282。保留downtime、旧写者退出及coordinated_restore，307的独立outbox避免旧认证worker吞新事件，identity revision防止旧ack删除重建事件；不新增恢复放行或通配豁免。候选仍用Go1.27.3，源码版本不因数据库迁移另增应用版本。

- `307_user_default_group_rate_percent.sql` 原始SHA-256：`43cc403117cc8971ee5e3e3b5eee60c1c927016e959f1cfb802658d644ba9237`；Gate strip checksum：`abbbef25b457f932ef7b8b6bec29336214ae8cba1c5b3446b7ce7f0ce36f6abc`。
- 静态迁移与profile测试核对历史bytes、planner、真实Bash/jq正反例与current-only边界；`userdefaultpg`真实隔离PostgreSQL测试必须提供 `SUB2API_USER_DEFAULT_RATE_TEST_DSN`、`SUB2API_USER_DEFAULT_RATE_TEST_ISOLATED=1`，且库名包含test。缺失或非隔离配置直接失败，不得skip冒充数据库验证。数据库测试覆盖0/NULL/非有限、事务rollback、RPM-only、legacy影子、条件ack/ABA/并发与父删除。
- 登记及本地/隔离数据库测试不表示签名VM Gate、旧镜像兼容、生产部署或真实流量验证；恢复敏感最终blob仍需新分类，历史精确审阅不扩张。

## 官方 0.2.22 与 Profile 285

本轮固定官方目标为 `15871f904056f548dd874a1d069ffc6cdf777b78`，fork 版本为 `0.2.22-baiyu`。当前 pending Profile `285` 的 parent 为 `284`、Gate schema 为 2，新增迁移严格按顺序为 `311_group_force_openai_ultrafast.sql`、`312_group_usage_rollup_nonblocking_build.sql`。官方两份 `251_*` 仅原字节重编号；311增加按模型能力门控的强制 Ultra Fast 开关，312使分组日汇总重建登记与发布短锁化，保留无效化水位和过期下界。

全部71个旧 Profile、361份旧SQL、既有checksum与精确恢复审阅保持冻结；历史284仍为 `0.2.21-baiyu`、parent283、只新增309/310。Python、Shell、VM validator、Gate/DR signer、备份和清理入口同步接纳285、拒绝未知286，普通prepare与VM验证仅允许当前285。保留downtime、迁移301停止旧写者与coordinated_restore合同，不新增恢复审阅豁免。Go构建及fork VM依赖pin随官方统一为 `1.27.4`。

最低回归包括 `test_profile285_release_contract.py`、`profile_285_migrations_test.go`、Ultrafast与分组日汇总回归、真实Bash/jq祖先manifest正反例、完整release suite与修改Shell的 `bash -n`。本地回归及登记不代表真实PostgreSQL升级、旧镜像兼容、签名VM Gate或生产部署已完成；未来发布仍按最终blob/模式重新分类。
