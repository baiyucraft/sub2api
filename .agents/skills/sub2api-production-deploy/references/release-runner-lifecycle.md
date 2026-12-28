# 发布 Runner 生命周期

生产发布必须由独立 runner 持续执行，调用端只负责启动、观察和验真。宿主工具的超时、断开 stdout 或会话关闭都不能终止 runner。

## Windows 状态读取与原子发布

`runner.json`、应用和插件 state、可变 manifest、production result、VM lifecycle/owner 及其正式哈希、字节快照使用同一共享删除读取合同。读取旧句柄可以继续得到旧的完整文件，新打开的句柄得到新的完整文件；不得混合两个路径读取结果或用部分 JSON 更新状态。路径、链接、大小、schema、owner 和代际检查继续执行。

Windows 共享读取必须与原生安全替换配套；单独调整轮询间隔或只增加共享删除标志不能证明替换可用。已有文件替换须保留独占旧备份并核对提交结果，首次创建不得覆盖竞争出现的文件。正常观察不能阻塞自身发布写入；外部不兼容句柄、ACL 或只读拒绝仍应报错。

失败可能发生在提交前、提交后校验或清理阶段，报告必须明确区分。Windows 替换错误可能留下中间文件状态，不能沿用无条件删除临时文件的清理方式，也不能把非零退出解释为“目标未变化”。保留可用的临时文件、原目标和备份，禁止通用重试、强制权限修复或重新启动 release。后续检查从实际文件和结构化状态重建事实。

新 runner 使用独占发布的成功见证绑定 release ID 和 terminal runner 原字节 SHA-256；完成状态提交、必需日志和资源收尾后才可发布。status、wait 和 verify-result 必须一致校验，缺失、损坏或字节不匹配不能判成功。这样即使 verified JSON 已替换而备份校验或清理失败，也不会被观察端误认为完成。历史 schema 保持原合同，不回填旧文件。

迁移前置检查失败不属于构建失败。`reconcile-vm-preserve --failed-stage migration-preflight` 仅收口已独审冻结的 profile 273/迁移 298 preflight 事故：精确源身份、失败与迁移计划、无 apply/后续产物、probe 清理、同 boot/owner 和生产尚未开始均证明后，双重复验再释放本地租约。原 failed 记录不改，不恢复数据、不关闭 VM、不复用失败 release；未知阶段或源字节继续阻断。详细条件见 [release-doctor-and-recovery.md](release-doctor-and-recovery.md#vm-电源与-cleanup-恢复)。

另一个精确冻结的 `273-1396fc89fe73-1792295582-80609bce` 第 681 行计划比较事故由独立 `reconcile-vm-failed-preserve` 收口：仅此事故允许本 release 启动的 retained VM 显式保留运行，原四文件及远端 Gate 事故证据不改。当前已提交推送 helper、原 worker 退出、同 boot/owner、双远端锁、probe 已清理及生产尚未开始均重复证明后，先写独立 checks/result，最后释放 shared owner。`verify-vm-failed-preserve` 只读重验；原 `reconcile-vm-preserve` 不扩宽。下一次发布使用新 commit、new release ID、新 candidate 和新签名 Gate；修改 validator/helper 后旧 manifest/Gate 资产 checksum 不再代表新字节，不得复用失败发布或覆写其事故目录。

通用 `reconcile-vm-pre-gate-preserve <release_id>` 收口在 Gate 前以 `init/not_started`、空 history 退出的失败 release。若 VM 由该 release 启动且仍在运行，入口持有原发布锁和 VM 身份锁，在原 worker 退出、boot/owner 精确匹配后重复只读核对任何 Gate、VM 隔离资源、生产 claim、状态及候选资源均不存在。生产镜像、迁移清单和 active route 取自实测观测，核对健康及两次观测一致。原失败证据保留，先验真独立 checks/result，再释放 shared owner。`verify-vm-pre-gate-preserve` 只重验已经提交的收口。VM 保持运行，后续发布使用新 release ID。

Full DR 的隔离 Guest 若在 `guest_restore_phases` 报 `storage_exhausted`，且原本地 holder、VM holder 与 Guest worker 都已退出，使用 `reconcile-full-dr-failure --directory <session_directory>` 生成精确清理计划。默认只预览：重新取得原全局发布锁、VM 身份锁和 VM 两把锁，复核 boot、owner、Guest 身份及挂载和进程引用，核对生产基线和外部资源指纹，将有界诊断存入工作区外私有目录。只有原样传入该计划的 `--plan-sha256` 才能应用；应用只移除计划绑定的失败 Guest rootfs，先保留诊断并读回验真，复查结果并写独立收据，最后释放 shared owner。未知失败类型、身份或资源漂移、结果不确定都阻断。该命令不签名、不恢复数据、不关闭 VM、不执行生产发布，也不重跑失败的演练。

## 已消费发布的后置完成

生产已 `production_verified` 且 claim 已 consumed、原 worker 仅后置检查失败退出时，使用正式 `finalize-consumed <release_id>` 入口。它属于独立 `ops-control-assets` 收口，不重发应用、不重新消费 claim、不恢复数据；原 runner 非零退出及原 manifest、Gate、production result、VM 生命周期事故记录保持原样。

入口独占发布全局锁与同 VM 身份锁，独立核对原 PID/进程启动 token 已退出，重新验签原应用 Gate，要求原 production result verified、无 active claim、远端 consumed 且运行镜像等于 signed candidate。全部节点 doctor 必须通过：本地检查绑定当前已提交且推送的 helper 完整 SHA，远端检查绑定原应用完整 SHA。两种提交分别登记，旧 Gate 仅证明原应用。

`finalization-checks.json` 保存白名单后置检查、原事故文件 checksum、当前 helper 完整 SHA/资产 checksum 和 VM 收口的证据绑定；`finalization-result.json` 独立保存完成结果。默认 `finalize-consumed <release_id>` 保持 schema 1 的关机合同：仅接受原本停止、确由本 release 启动的受管 VM，retained 所有权精确匹配 release、应用 commit、VM 身份、原 worker 和同 boot。清理限本 release 的隔离任务，随后 SSH 正常 poweroff 并用 vmrun list 核实停止。

原本运行的 VM 必须显式使用 `finalize-consumed <release_id> --preserve-running-vm`。该分支的独立 `finalization-checks.json`、`finalization-result.json`、`vm-finalization.json` 均使用 schema 2、`mode=preserve-running`；旧关机分支三份记录保持 schema 1 且无 mode。保留分支只接受原生命周期 `initially_running=true`、`vm_started_by_release=false`、`vm_cleanup_status=retained_failure` 且 `lease_status=retained`。原失败 runner、manifest、signed Gate、production result 和生命周期文件字节不改；独立记录绑定这些原始 SHA256、应用与当前已提交推送 helper 的完整 SHA/资产、原进程、VM 身份和同 boot。

显式保留分支仍持全局发布与跨 checkout VM 身份锁，复核原 worker 已退出、原签名 Gate 及 production result、远端 consumed、无 active claim、运行 image 等于原 signed candidate、双路健康及全节点 doctor。仅清本 release 的隔离任务，保持 VM 运行；完成及验真都通过只读 probe 核对 VM 的双远端锁、同 boot、健康及无在途任务。独立 VM 终值为 status=verified、vm_power_status=running、vm_cleanup_status=preserved、shutdown_requested=false、vm_started_by_release=false；checks 与 VM 完成证据先写入并验真，shared owner 的 released/running/preserved 作为生命周期最后提交标记；随后写 finalization-result 汇总。它不启动、关停 VM，也不部署、迁移、重发应用、重消费 claim 或恢复数据。任何前序失败保留原 owner，不能把 partial 写成 completed。

成功后 `verify-result` 必须同时验证原签名应用证据、独立 finalization 记录与 terminal VM 收口证据，并只读复核当前生产事实；不能仅将原 failed runner 视为成功。再次执行成功收口入口只验真既有结果，不重复清理或关机。schema 2 保留分支的重放及验真仍执行包含 VM 的全节点 doctor；schema 1 默认关机分支保持停止 VM 的原验真合同。未知 schema/mode、跨模式重试、原 worker 活跃、原失败文件/owner/boot 漂移、镜像变化、未消费或 doctor 失败均拒绝。未配置生命周期或身份未知也拒绝。

新增收口 helper 的测试及现场结果不能冒充新应用 Gate，也不自动豁免未来发布中的恢复敏感 blob 分类。

现场验收沿用正式 consume/verify 合同：internal、direct 公网及异地到 中继节点 的 `/health` 都核对唯一实例响应头和 Background-Ready，并核对 managed upstream 端口。生产清理后可以保留加密恢复点，按固定五文件（及格式受限的可选 backup-failure）、原备份结果、baseline image、权限和 checksum 只读验证；不能要求整个目录不存在，也不能删除正常保留的恢复证据。

当前验真严格要求执行 checkout 的 helper 完整 SHA/资产等于收口记录；后续 HEAD 改动后验旧结果应回到对应 helper 提交，不能拿其他代码静默复用历史完成记录。status/follow 保留原 failed runner，并单列 finalization verified；VM cleanup 结果不覆盖事故退出码。

发布 Python 与 scripts 下 README 使用 `.gitattributes` 固定 LF，使工作区执行字节与 Git blob 一致；信任公钥仍使用既有 `-text` 原字节合同。不能通过忽略换行或放宽 checksum 处理 Windows 自动 CRLF 漂移。

## 可选 VM 自动启停

公共配置位于 `.ssh.local` 顶层，与 `servers` 并列；下例是字段合同，不是对本地连接资料的读取或修改：

```yaml
vm_lifecycle:
  enabled: true
  vmrun_path: 'C:/MProgram/VMware/vmrun.exe'
  vmx_path: 'D:/vmu/Ubuntu.vmx'
  startup_timeout_seconds: 180
  shutdown_timeout_seconds: 180
```

未配置 `vm_lifecycle` 时保持既有人工电源管理行为。配置存在时必须验证结构、boolean、路径和正整数 timeout；启用时可执行文件与目标 VMX 必须可解析且存在。配置错误、`vmrun list` 失败或电源身份不明均 fail-closed，不能当作未配置、猜测 VM 已关机或绕过电源检查直接连接。

跨 checkout 复用已有 VM 时，在本机 `.ssh.local` 的同一 `vm_lifecycle` 下设置 `shared_dir`，值为原共享目录的规范绝对物理路径；末级目录必须是该 VM 的 identity，且已有原 `lease.lock` 和身份匹配的 `owner.json`。配置目录及父链拒绝链接或 reparse；缺失、身份冲突或在途 owner 继续阻断，禁止新建目录、复制 owner 或重建锁来绕过。机器路径只保存在 `.ssh.local`，不写入应用部署参数。

应用与独立插件后台发布 worker 共用以下电源合同；各自仍使用原有 Gate、生产写授权和验真入口：

```text
本地输入/身份/配置检查 -> 发布全局锁 + 跨 checkout VM 身份锁
  -> 持久所有权检查 -> vmrun list（首次 VM SSH/API 连接之前）
      已运行 -> 记录本 release 未启动，始终保留 VM
      已停止 -> 持久记录启动意图 -> vmrun start <vmx> nogui
                -> 有界等待电源及 SSH 就绪 -> 记录本次启动所有权
  -> 原有 VM Gate 与生产发布
      失败 / blocked / recovered / 崩溃 -> 保留 VM 和所有权证据
      成功 -> signed 验真 -> postdoctor / 插件逐实例验证
           -> 清理本 release 的 VM 隔离临时任务
           -> 本次启动且所有权一致：SSH 正常 poweroff
           -> vmrun list 核实目标 VM 停止
```

启动使用 `nogui`，不得弹出 VMware 窗口。启动等待受 `startup_timeout_seconds` 限制；电源已运行不等于 SSH、Guest 或 Gate 已就绪。启动失败、超时或结果不确定时停止发布并保留已落地的所有权证据，不能重复启动或自动关机。

### VM 身份锁与持久所有权

- 仓库 `.release.lock` 之外还须以规范化后的 VMX 身份建立跨 checkout 的主机共享锁；同一 VM 的应用/插件发布不得因工作区不同而并发。锁覆盖电源检查、启动、Guest 使用和最终清理/关机核实，不以锁文件存在与否判断是否持锁。
- 所有权必须跨进程和 checkout 持久保存，绑定 VM 身份、release ID、完整 commit、worker 进程启动身份、初始电源状态和启动/清理进度。启动前先留下意图，以便崩溃后能识别未完成操作；不能仅用内存布尔值或“VM 现在运行”推断本次所有权。
- 原本运行的 VM 记录 `vm_started_by_release=false`，无论发布结果如何都不关机。本次确认启动才记录 `true`，关机前重新核对同一 VM、release 和 worker 所有权。
- 锁随崩溃释放不等于所有权可接管。遗留、冲突、不完整或身份不一致的所有权使后续发布停止；不得自动删除、覆盖、接管或通过新 release 代为关机。先只读核对现场，再走获批的人工恢复流程。
- 正常收口后须持久记录完成结果并结束本次活动所有权，保留审计证据；原本运行的 VM 以保留运行的结果收口，本次启动的 VM 必须先核实停止。明确完成的历史记录不作为待恢复所有权接管；失败或状态不明的记录不得标成完成来放行新发布。

### 成功与关机分别验收

应用关机前必须完成同 release 的 signed `verify-result`、post-deploy `doctor`；插件必须完成 signed `plugin-verify-result` 和所有目标实例的版本、binary SHA、Health、受管范围验收。任何必要验收未通过都保留 VM。清理只限本 release 的隔离容器/任务、临时模拟配置、凭据和一次性材料；保留 PostgreSQL、Redis、`data-dev`、持久展示、回滚 image、Gate、marker 和失败证据。

满足上述条件且确属本次启动时，worker 通过 SSH 请求 Guest 正常 `poweroff`，在 `shutdown_timeout_seconds` 内反复成功读取 `vmrun list`，确认目标规范化 VMX 不再列出才报告停止。不依赖 VMware Tools，不使用 hard stop/强制关机。SSH 因关机断开不能单独证明成功；`vmrun list` 失败、目标仍运行或关机超时均单独报告 cleanup 失败，保留所有权和诊断证据。

生产发布事实和 VM cleanup 结果必须分开：关机失败不能回滚已成功的应用/插件、重跑迁移、重新上传/升级或再次发布。恢复旧版本的 `recovered`、失败、blocked 和崩溃均不进入成功自动关机分支；即使存在部分成功证据，也先保留 VM。

### 只读入口与独立验证

普通 `doctor/status/wait/follow/verify-result` 和插件对应只读入口不自动开机、关机、接管所有权或执行 cleanup。VM 已停止时，普通 doctor 的 Guest 检查会失败，不能当作通过；重新验真使用已签名 Gate/结果和生产事实，不为读取结果而启动 VM。worker 的 postdoctor 必须在关机之前完成。

`deploy-follow` / `plugin-deploy-follow` 仅负责启动一次 worker 后观察；关闭观察器、超时或 Ctrl+C 不影响后台 worker、锁与所有权。独立 `vm-validate`、`vm-only-validate`、`vm-only-switch` 和用户展示不进入发布成功自动关机分支，不自动关闭 VM 或展示容器。

## 单控制台观察规范

日常人工发布使用：

```text
deploy-downtime
status <release_id>
resume <release_id>
```

该入口只创建一个隐藏 runner，并在当前控制台读取同一个 release 的结构化状态。阶段变化和长阶段心跳使用中文输出；机器 JSON、Gate 字段和稳定 failure code 保持英文。观察器关闭、超时或 Ctrl+C 后，使用 `follow <release_id>` 重新 attach，不能再次执行 `deploy` 或创建第二个 runner。

Windows 下 runner、Python、OpenSSL、Git Bash 和 Go 子进程统一走 `scripts/release/process.py`。不得混用 `DETACHED_PROCESS` 和 `CREATE_NO_WINDOW`，也不得在发布路径中直接调用裸 `subprocess.run/Popen/check_output`。

```text
完整 SHA
  -> deploy-start（预分配 release ID、manifest、runner.json）
  -> 独立 worker（doctor/bootstrap/VM Gate/production 全程持锁）
  -> status 或 wait（只读、超时不 kill）
      ├ verified            -> verify-result
      ├ recovered           -> verify-recovery-result
      ├ running             -> 继续 wait
      └ exited unverified   -> reconcile-inspect
                               ├ claim_only_recover -> 用户确认后 reconcile --mode recover
                               ├ downtime_resume_old -> rollback --mode recover
                               ├ downtime_finish_old -> rollback --mode recover（仅完成归档和复验）
                               ├ preserve_live_data -> 保留数据及现场，优先修复或安全续跑
                               ├ coordinated_restore_required -> 核对已授权灾备的 checkpoint 和新增写入
                               ├ already_consumed -> finalize-consumed
                               └ 其他 -> blocked，人工完成证据审计
```

## 本地部署参数

`deploy-downtime` 可直接读取当前提交和已登记合同，无需本机参数文件。需要复用参数时，可在仓库根首次生成下列 Git 忽略文件。已有配置时先检查原有内容。

```powershell
$commit = (git rev-parse --verify 'HEAD^{commit}').Trim()
$contract = Get-Content -Raw '.release/contract.json' | ConvertFrom-Json
$config = @{ schema = 1; commit = $commit; profile = $contract.profiles[-1].profile; mode = 'downtime' }
New-Item -ItemType Directory -Force '.release' | Out-Null
[IO.File]::WriteAllText((Join-Path $PWD '.release/deploy.local.json'), ($config | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
```

配置只接受四个字段。`schema` 为整数 `1`，`commit` 为完整 40 位小写 SHA，`profile` 为已登记字符串，`mode` 为 `blue-green` 或 `downtime`。当前合同要求停机，版本、父链与迁移取自目标提交的 `.release/contract.json`。配置不能改写发布限制，也不能包含凭据、连接、命令或机器路径。重复键、未知字段和非法值在连接 SSH 前拒绝。

已有有效配置且版本、迁移和部署限制未变时，下次只替换 `commit` 为 `git rev-parse --verify 'HEAD^{commit}'` 的完整输出，保留其他三个字段。先确认工作区干净、适用业务回归绑定最终 SHA，且该 SHA 已推送到 `origin/main`。原有配置无效时停止处理，不能用整文件重建掩盖坏字段。

使用已准备好的发布 Python 解释器运行：

```text
python -I -S -B .agents/skills/sub2api-production-deploy/scripts/release.py deploy-downtime
```

默认配置取入口所在仓库的 `.release/deploy.local.json`；也可显式传入 `--config <文件路径>`。显式完整的 `--commit/--profile/--mode` 优先于配置，文件不存在时仍可沿用完整 CLI 参数；显式指定的文件缺失或损坏则停止。配置必须整体有效，不能靠 CLI 覆盖掩盖坏字段；重复 CLI 参数及参数缩写也拒绝。

`doctor`、`recovery-review-scope`、`vm-only-validate` 读取 commit/profile。`vm-validate`、`deploy`、`deploy-start`、`deploy-follow`、`deploy-downtime` 再读取 mode，仍由原命令完成其各自门禁。配置加载器只补齐参数。当前 deploy 后续仍可能校验或安装 VM validator/signer 和缺失的 `jq`。Gate、candidate、生产快照、备份、迁移、恢复和生产验真继续按本 release 的完整身份生成与核验，脚本发生变化时仍执行原审阅和验证。

发布启动一次后使用 `follow <release_id>` 重连，最后执行 `verify-result <release_id>` 和原后置 doctor。`status/follow/wait/verify-result/verify-recovery-result` 与内部 worker 不读取默认配置；这些入口不接受 `--config`，因此修改本地下一次发布参数不改变既有 release 的身份，也不授权重跑失败 release。

### 固定入口与环境预检

普通停机发布准备干净且已推送的完整 SHA 后，执行一次 `python -I -S -B .agents/skills/sub2api-production-deploy/scripts/release.py deploy-downtime`。无配置时默认使用当前 HEAD、`.release/contract.json` 的当前 profile 和 downtime。`deploy-downtime` 仅在未指定 `--config`、`--commit` 和 `--profile`、本地配置为停机模式且登记版本已过期时，核实旧提交属于 HEAD 历史，再同时选用当前登记版本与完整 HEAD。在启动时再次比对 HEAD。显式指定的目标、当前版本配置及其他命令沿用原有校验。worker 复用启动 VM 前同一锁内的本地 doctor。签名 Gate 前生产检查、领取后快照核对、备份容量检查、生产后验 doctor 和 VM 释放条件各自保留。`auto` 按最终 diff、生产基线与 pending migration 判断恢复层级，涉及恢复工具改动时仍需独立审阅的 Full DR 证据。

断线后 `status <release_id>` 读取原任务，`resume <release_id>` 只重新连接观察器。原 worker 已退出时先执行 `reconcile-inspect <release_id>`。`downtime_resume_old` 允许尝试 `rollback <release_id>`，等价于 `reconcile <release_id> --mode recover`。执行前复验原签名、进程退出、锁、旧镜像及未迁移证据，或验证已提交的签名空计划和现场完整迁移清单。普通 rollback 不提供数据恢复。仅确认现库不可修复后按[独立灾备流程](release-doctor-and-recovery.md#committed-state-恢复决策)处理。若已尝试公开流量，先核对新增写入及补偿方案。已 consumed 只允许按原合同 `finalize-consumed`，随后 `verify-result`。恢复后用 `verify-recovery-result` 独立验真，VM 另按原租约流程收口。

### 下次发布只调整输入

| 本次变化 | 调整位置与执行方式 |
| --- | --- |
| 同版本普通应用代码，无新增迁移或恢复敏感变化 | 只更新 `.release/deploy.local.json` 的完整 `commit`；沿用适用的 `profile/mode`，使用上述固定入口 |
| 地址、健康路由、备份上传或 VM 路径变化 | 修改本地 `.ssh.local` 的对应环境配置并核验；应用四字段配置不保存连接信息 |
| 新版本或新增迁移 | 在 `.release/contract.json` 追加记录，提交必要 SQL 和迁移断言，更新本地部署 profile，再执行应用及迁移回归。历史 profile 和证据保持冻结 |
| 工具、恢复算法、备份格式、信任或状态机变化 | 作为工具变更单独审阅和验证，再按最终分类提供所需的新恢复证据 |

`auto` 每次重新比较真实生产基线和目标；上一轮 `full` 不会变成下一轮的默认要求。分类以本次读取的生产快照、实际 diff 和 pending migration 为准，不能只凭 profile 编号或历史成功推断。若新 diff 再触及敏感能力或存在 pending migration，仍由原分类器升级，不能强制改成 fast。

停机只是部署模式，合入上游只是提交来源，两者本身都不要求 Full DR。profile 或版本接线可按明确的生产基线、前后 blob 和文件模式单独审阅；当剩余变更仅需针对性恢复验证（如存在 pending migration）时，走 `specialized`，仍须当前候选镜像、适用的真实隔离恢复和新签名 VM Gate。恢复算法、备份格式、信任链或其他未审敏感变化仍按原门禁判定。

备份节点和 VM 分别复用已有自动容量维护，生产磁盘由独立维护入口处理，doctor 始终只读。新签名 helper 闭包选择 `production-backup-capacity-v1`，生产和备份最低余量均为 1 GiB（`1073741824` B），备份总额已含上传余量。历史签名闭包沿用原 profile 容量策略和验签。启动 runner 前按实际文件系统分配粒度复核 candidate、镜像、恢复点、临时文件与下一轮日备的并存增量。需要生产空间维护时，先绑定当前已上线、生产结果 verified 且 Gate consumed 的 release，再使用原计划摘要执行对应清理。

```text
python -I -S -B .agents/skills/sub2api-production-deploy/scripts/release.py cleanup-production <当前已上线release_id> --mode dry-run
python -I -S -B .agents/skills/sub2api-production-deploy/scripts/release.py cleanup-production <同一release_id> --mode apply --plan-sha256 <dry-run原样输出的plan_sha256>
```

清理后重新执行生产 doctor 并核对余量；新 release 尚未完成生产验真时不能用其 ID 授权清理。当前/切换前和容器、恢复点引用的镜像均受保护，备份、恢复点与在用 Guest 不在这个清理入口的删除范围。空间仍不足就保留阻断结果，不扩大计划、删除保护资产或修改门槛。服务器、代理或磁盘问题按环境维护处理，普通应用发布不因此重写脚本。

### 预检与失败处理

首次使用新容量策略前，按顺序核对备份机助手和限空参数 sudoers、备份机接收器、生产日备发送器。安装与联调见[接收端准备顺序](backup-and-restore.md#接收端准备顺序)。本次工具敏感变更沿用 `full` 分类和独立签名审阅，VM、独立 Full DR 的容量保护及适用的 256 MiB 迁移预算按原门禁执行。

1. 按目标与生产快照分类。需要受信复审时，默认只查 `.tmp/full-dr-<profile>-<目标前12位>[-rN]/full-recovery-evidence.json`。核对签名、时效、完整提交、基线、在服镜像及工具范围。有多份不同的有效证明时用 `--full-recovery-evidence` 指明原件。显式路径无效时立即停止。按签名 `drill_id` 定位登记目录，核对接收方及身份双指纹和加解密自检。预检与正式使用之间有变化时重新评估。
2. 查看 `capacity-preflight.json` 的生产、VM 与备份文件系统峰值。候选生成后，`capacity-production.json` 根据归档及解压实测值复核生产和备份节点。`release-v2` 先逐文件按块向上取整，再按设备合并同阶段的待写开销及下一份日备。清理候选在实际释放前计入占用。
3. 五个构建角色先锁定平台与子摘要。命中缓存时核对镜像 ID 和仓库摘要，明确缺失才按摘要拉取一次。单次拉取最多 1800 秒，依赖预检共享 2880 秒。超时后先检查依赖阶段记录和租约，缓存命中仍要完成本轮构建和签名验证。
4. 停机发布在在线备份期间按 10 秒窗口观察持续连接。它只能提示可能存在长请求。查看 `downtime_waiting_for_requests` 和 `downtime_requests_checked`，额外等待约 120 秒后进入正式排空，继续核实入口和写者状态。发布通知应在进入排空前完成。
5. 原发布若仅从 `stage_assets` 进入 `failed_before_claim`，先用 `reconcile-inspect` 核实现场。对于受支持的 295、296 保留运行租约，核对原进程退出、双 owner、启动身份、基线和无领取无消费后，选择以下一个分支。每个命令均通过 `release.py` 运行，参数为原 release ID。
   - 放弃续办时执行 `reconcile-before-claim-preserve <release_id>`，随后 `verify-before-claim-preserve <release_id>` 核实释放及 VM 保持运行。
   - 同 Gate 续办使用 `resume-before-claim <release_id>`，要求签名、时效、目标和执行器仍匹配。新证据保存在 `before-claim-resume/`，原失败记录保留。中断后保留现场对账，禁止重复执行或移除尝试目录。
   - 续办中断后先按原 ID 执行 `reconcile-inspect`。仍无领取且现场与原观察相符时用 `close-before-claim <release_id>` 收口。已领取且允许恢复时用 `rollback <release_id> --mode recover`。已消费且生产验证成功时用 `finalize-consumed <release_id> --preserve-running-vm` 核实终态。共享 owner 已提交而终态回执缺失时，按既有提交证明核对后补回执。若续办新建的暂存目录归属无法核实，即使目录为空也保留租约和原件。意图或回执损坏、消费状态不明、需要协调灾备时同样停止自动收口。
6. 从 `release-report.json` 查看分段时长、迁移、镜像、备份、失败阶段和待核项。以签名、原生 `verify-result` 及发布后 doctor 判定结果。按[只读业务抽验](postrelease-business.md)核对适用的实际切流后样本，证据不足时记录缺项。正常清理完成后收口。版本基线演练需要独立明确授权，日常发布无需为该演练预留 VM、安排续查或自动重试。

普通发布不携带上一轮的 `--full-recovery-evidence`，也不调用 `.tmp/full-dr-*` 中的临时 driver。实际分类要求 full 时，先按 [Full DR 调度依赖](backup-and-restore.md#full-dr-与发布后基线的可重跑调度串) 完成当前目标、当前 helper 和新真实恢复资产的独审与受信签名，再将验真的新证据传给同一 `deploy-follow`；本次临时调度器仍绑定本代输入，尚不是可直接替换配置复用的正式入口。

Full DR 的大 scope/签名脚本通过短命令和 stdin 传输，保留原脚本摘要；不要把完整 scope 作为 SSH/Shell 的单个参数。参数超限及不确定调用的收口边界见 [配置复用与当前缺口](known-pitfalls.md#配置复用与当前缺口)。

Skill、references、Wiki 和扩展审计说明不在当前执行资产闭包内；普通复盘只更新这些说明即可。发布、后置收口和验真全部完成前，复盘草稿先放 `.tmp` 等 Git 忽略的隔离目录。Full DR 临时 driver、runner 的 postdoctor，以及 `finalize-consumed` 和其 `verify-result` 分支均要求本地 checkout 干净；后者还绑定记录中的 helper 完整 SHA。文档虽不改变执行闭包，也会触发 dirty 阻断。旧结果使用对应 helper 的干净 checkout 验真，不在检查中途应用文档、修改 HEAD 或绕过检查。不要为记录结果修改执行脚本、追加事故 ID 分支或补写历史审阅。当前恢复 bundle 仍含应用 commit，应用 SHA 改变时摘要可随正式公式变化；按实际工具文件摘要判断工具是否变化，不能手工沿用旧 bundle 摘要。

业务测试按最终改动选择；工具资产未变时复用既有工具验证，不因新应用 SHA 重跑完整工具测试。启动器先生成 manifest 和资产摘要再公告 release，首段暂时无输出或 manifest 尚未落盘不能当作 worker 失败；检查原启动进程，等待同一次调用完成启动，禁止再发 `deploy`。worker 启动后按原 release ID 观察。

VM 未启动时先只读核对 `VMAuthdService` 是否运行，再交给 runner 的既有自动启停；普通 doctor 不启动 VM，因此起步使用 `--node local`，完整 VM/远端 doctor 由 runner 执行。服务停止、身份不明或旧 owner retained 时先处理环境/归属，避免创建必然失败的 release。机器路径和连接仍从 `.ssh.local` 读取，不写入应用参数或临时改发布脚本。

| 现场 | 固定处理路径 |
| --- | --- |
| CLI 早期依赖失败，validator/Gate 尚未创建 | VM 须原本运行且非本 release 启动；核对 runner 已退出后，使用 `reconcile-vm-preserve <release_id> --failed-stage pre-validator`，入口继续证明同 boot/owner、远端无副作用及旧生产健康 |
| validator 已启动并在依赖 proof 阶段失败 | 使用 `--failed-stage build-dependencies`，严格绑定该 validator 的失败证据；不能仅凭本地阶段同名选择此分支 |
| 源码空间预检 exit 128，VM 缺目标 Git 对象 | 先只读核对对象、origin/main 和磁盘；若仍属 validator 启动前失败，走适用的 `pre-validator` 收口，再在原发布/VM 锁域下单独受控同步既有配置的 origin，并核对完整目标 SHA；不把 exit 128 直接认定为磁盘满 |
| VM 启动命令失败，原 lifecycle 没有 boot ID | 当前正式 preserve CLI 不覆盖此形态；保留原失败证据，独立受审维护先证明 worker 退出、远端无副作用、当前资源归属，再落盘验真证明、最后释放 owner；不得补造旧 boot 或改原初始状态 |

registry EOF 先核对失败 role/phase/method 和代理路由，用同 digest 的有界只读对照判断；单次 GET 成功不能替代完整 proof，不新建 release 碰运气。环境维护与发布分开；需要临时切换既有代理选择时绑定精确计划、保全原选择、复核成员与当前状态，完成后精确恢复，不改工具、镜像源或信任根。完整环境分流见 [普通应用 fast 发布与环境故障](known-pitfalls.md#普通应用-fast-发布与环境故障)。

工具和应用字节均未改变、失败发生在 validator/候选/生产执行之前且正式收口通过时，可沿用同一应用 SHA 创建全新 release；proof、candidate、Gate 和生产快照全部重新生成。工具字节或应用变更则提交并推送新的完整 SHA，再按新 diff 验证。一次性启动失败维护辅助不是正式收口 CLI 的通用能力，不能复制事故 ID 到下一次发布。

## 标准命令

```text
python .agents/skills/sub2api-production-deploy/scripts/release.py deploy-start --profile <profile> --commit <完整40位SHA> --mode blue-green|downtime
python .agents/skills/sub2api-production-deploy/scripts/release.py status <release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py wait <release_id> --timeout 900
python .agents/skills/sub2api-production-deploy/scripts/release.py verify-result <release_id>
python .agents/skills/sub2api-production-deploy/scripts/release.py verify-recovery-result <release_id>
```

两个验真入口禁止互相替代：`verify-result` 只验证 signed candidate 已成为生产运行版本；`verify-recovery-result` 只验证协调恢复已恢复恢复点绑定的旧版本、清除 claim、恢复入口与备份 units 并完成恢复状态收口。

`status` 只输出固定字段：release/profile/commit、runner 存活与退出码、VM/production 阶段、候选和运行镜像、claim 最终状态、更新时间，以及 `vm_power_status`、`vm_started_by_release`、`vm_cleanup_status`。三个新增字段分别表示电源观察、本次启动归属和独立 cleanup 结果，不替代 production/plugin 成功证据；未知不能投影成已停止或归属本 release。禁止输出 VMX/可执行文件路径、完整所有权文件、完整 JSON、argv、日志、secret 或远端原始回包。PID 必须同时匹配记录的进程启动 token，防止 PID 重用。

生产 runner 在远端 release 目录的 `logs/production.raw.log` 保存完整 stdout/stderr，并在最终接管脚本退出时追加稳定容器与临时候选容器最近 15 分钟的启动日志。目录权限固定为 `0700`、文件权限固定为 `0600`，只保留在生产机，不进入 Gate、备份 bundle、本地 `.tmp` 或报告。失败时先使用 `finalize_failure_phase`、行号、退出码和白名单错误分类定位；只有确需深入时才在生产机本地对原始日志做脱敏检索，禁止整文件回传。

`wait --timeout` 到期只返回 `still_running`，绝不杀进程、重启发布或并发执行第二个 `deploy`。成功不能由退出码、健康接口或 Gate 单项推出；`verify-result` 必须重新验签并核对持久化的 VM 状态、production-result、双链路、备份 units、claim 和 signed candidate image 证据。

普通成功 runner 的 `verify-result` 分支核对本地签名 Gate、终态 production result 和完成收据，不主动重新查询线上；不能把该命令的执行时间当作生产最新巡检时间。生产当前状态由同次 post-deploy doctor 或额外字段白名单只读检查证明，并记录实际 `checked_at`。独立 `finalize-consumed` 分支另有远端复核合同，不能与普通分支混同。

### 发布报告

后台 worker 结束时自动在本次 release 目录写 `release-report.json`。独立 `deploy` 和标准 Gate 目录的 `release` 也生成本地摘要。成功的 before-claim 续办将报告写在 `before-claim-resume/`，保留原失败报告。`follow` 在报告可读时附带展示摘要。报告写入失败不改变原退出状态，不触发重试。`status`、`follow` 和 `verify-result` 均不补写收据或报告。

`duration_seconds` 记录本地各阶段和生产里程碑耗时。`doctor` 扣除与构建依赖检查和 `postdoctor` 重叠的时间，缺少独立后验事件时 `postdoctor` 为 `null`。生产预检统计对应版本开始至验真完成的时间。

`backup_transfer_verified` 表明 release-v2 传输已验。若此后晋升失败，查 `failure.stage` 定位首次失败，`production_stage` 记录当前阶段。陌生阶段仍脱敏。仅有传输事件时 `backup.promotion` 为 `unknown`，`duration_seconds.backup` 为 `null`。须取得 `backup_verified` 才有正式晋升证据和备份结束时间。

`downtime_seconds` 单列请求等待、排空与停写、切换前检查、迁移与启动、开放前检查、入口开放确认、双路验真和收尾。`drain_and_stop` 优先采用生产机停写回执的 UTC `drain_started_at` 至 `stopped_at`，由 `drain_and_stop_timing_source=utc_receipt` 标识。回执缺失、格式无效或两个端点倒序时，使用控制端阶段时间估算。其余区间使用控制端生产历史的阶段时间，`downtime_timing_source=stage_estimate`。`nginx_reloaded` 表示控制端收到入口开放与直连健康确认，`drain_to_reopen` 和 `stopped_to_reopen` 是到该阶段的估算。`checks_before_expose` 从候选健康算至入口开放检查开始，`expose` 从该检查开始算至控制端收到确认。历史报告的顶层 `utc_receipt` 表示旧算法曾混用两台机器的时钟。生产历史按秒记录，零秒表示两个事件处于同一秒，区间端点缺失或倒序返回 `null`。这些区间有重叠，实际公网中断需要独立观测。

`migrations.profile_new` 与 `migrations.gate_pending` 分别列出版本增量与本次候选迁移计划。`verification` 只有在现有验真入口及镜像、claim 证据一致时才标为 `verified`。`outstanding` 原样保留，日常发布按[最终报告约定](final-report.md#版本基线)处理其中的基线证明标签。验收仍需原始签名和收据。

`failure` 汇总失败阶段、类别、退出码和处理建议。`full_dr_export` 表示按目标提交导出恢复工具包，`vm_validate` 表示 VM 子进程。生产发布保留异常发生时的阶段，另列最终生产状态，子进程退出码与远端退出码分开记录。报告不收集命令行、异常原文、原始日志或远端输出。

验收按原 runner 与独立收口两条路径记录：

- 正常 runner：已退出、terminal verified、exit 0，完成收据绑定 terminal runner 原字节，candidate/running image 一致，必需的 postdoctor 与 VM 收尾通过。
- 生产已 verified 且 claim consumed、原 runner 后验失败：先证明原 worker 已退出并处理失败原因，再执行 `finalize-consumed <release_id>`；原本运行的 VM 必须加 `--preserve-running-vm`。随后执行 `verify-result <release_id>`，同时核对原签名应用证据与独立 finalization、postdoctor、VM 和 owner 收口。保留原 failed/exit 1，不重发应用或重跑迁移。

原本运行的 VM 应为 running/preserved 且 lease released；事件名 `vm_shutdown` 只是通用阶段名，不能据此报告关机。未满足以上路径的失败，按其已发生的阶段使用本页对应的 VM 保留入口或 `reconcile-inspect`，身份或副作用不明时保持阻断。

`production_verified` 后仍会复验完整签名证据、工具资产和 candidate 归档摘要，再执行全节点 postdoctor 与 VM 收口；这一段可能暂时没有新的阶段事件。runner 仍存活时继续观察同一 release，不能把生产阶段完成当作 runner 终态，也不能另开一次部署或并发后验。

蓝绿生产阶段会依次记录 `candidate_started`、`candidate_healthy`、`nginx_reloaded`、`old_slot_draining` 和 `old_slot_drained`。`old_slot_draining` 默认 deadline 为 3900 秒（含命令余量），实际连接排空上限为 3600 秒。该阶段长时间无控制台输出属于预期，必须用 `status`/`wait` 观察，不得启动第二个 runner。

蓝绿发布路由已经切换但旧 slot 未排空时，失败恢复优先执行 `rollback-route.sh`，恢复 pre-release upstream、`nginx -t`、graceful reload、写回 active slot 并删除未使用 candidate。停机发布在 `freeze` 保存基线，在线备份晋升验证后才进入 `downtime_draining`，写者检查完成后记录 `downtime_stopped`。仅独立灾备恢复会重建数据库或恢复 Redis。

停机入口排空等待最多 600 秒。超时终止发布。自动恢复与 `rollback --mode recover` 共用签名的 `resume-old.sh`，在本次排空意图下另等最多 600 秒。`active` 和 `deactivating` 只表示仍需等待，禁止补发 QUIT 或强停。看到 `inactive` 后仍须核对进程、连接和应用状态。已发出 Docker 停止请求但尚未确认退出时，禁止向正在退出的同一代应用开放入口。旧应用已退出时，复核签名基线、迁移与路由、无其他写者后才能启动。入口恢复前复查旧应用健康和运行合同，未知状态、并发变化或再次超时保留现场对账。自动恢复失败后先按同一 release 查询 `reconcile-inspect`，按允许的恢复决策继续，禁止重发或回灌现库。

停机阶段及其 SSH 命令预算 1200 秒，自动恢复旧应用命令 1200 秒，恢复阶段和人工合并恢复命令预算 1800 秒。等待上限不保证应用请求有总时长上限，也不等同于总停机时间。排空循环的 systemctl、ps 和 Docker 只读采样各至多 5 秒，按剩余时间缩短，截止秒仍可取样，越界结果不采信。硬截止只终止发起采样的只读客户端进程组。应用仍由 `docker stop -t -1` 优雅停止。停止前后核对同一容器、镜像和启动时间。停止回执丢失后只接受已观察到该代退出的受控重启，恢复重入必须匹配已记录的运行代次。

结构化 SSH 命令与敏感输入命令从连接、中继握手和退避到命令确认、输入、双流读取和退出码共用单调时钟截止时间。持续输出不能延长期限。EOF 后必须取得退出码，通道已关闭且缺退出码按断线处理。停机命令遇到采样硬超时、SSH 超时或断线时，保留 claim 和 `blocked_reconciliation`，按原 release 的 `reconcile-inspect` 结果继续。禁止重发命令或把断线视为远端已经停止。正常收到入口排空到期的退出码 70 时仍可进入上述自动恢复。

`production-result.json` 的 `downtime_command_failed` 事件记录 `operation` 与 `downtime_failure_code`。退出码 70 至 78 依次对应入口超时、Nginx 观测不明、应用排空不明、排空状态变化、QUIT 失败、停止未确认、写者未证实、应用不健康、入口恢复失败。79 至 82 依次表示采样超时、旧实例或后台未就绪、outbox 未追平、实际入口未证实。SSH 超时记 `ssh_timeout`，断线或缺退出状态记 `ssh_disconnected`，其他未识别的非零状态记 `unknown`，不复制远端原始输出。恢复未证实则保留对账。

## 故障边界

候选构建失败的 Linux 故障注入通过版本化集成入口调用成对的 `audit_fixture`/`audit_only` 恢复审计 API。全程保留同一失败 release 的租约并持本地发布/VM 身份锁；远端持真实单元/Gate 锁后才创建唯一隔离 fixture，所有路径改写、容器及进程检查使用 stub。97 项检查及精确清理通过后，重新核对真实现场和原始本地证据；审计只返回 `audited`，不写 preserve 结果、lease、owner 或事件，不代表租约已释放。普通消费者的 `vm_guard` 拒绝保留租约规则保持不变，随后仍须用正式 CLI 重新审计收口。

VM Gate 的 `candidate_build` 已终止、生产尚未开始时，使用显式 `reconcile-vm-preserve <release_id> --failed-stage candidate-build`。默认入口仍只允许 validator 未启动。构建失败分支必须绑定本地与 VM 保留 manifest 的原始 SHA-256、严格验证构建阶段及 failure-category/line/detail、确认签名 Gate 与 candidate archive 不存在，并复核失败进程、同一 boot ID、VM 单元/Gate 锁、无在途 validator/构建、dev 健康、生产 release/claim 不存在及旧生产镜像一致。只接受原本运行且非本 release 启动的 VM。所有查询失败或任何后续阶段、身份及权限漂移均保留租约；收口仅写正式 preserve 证据并最后提交 released owner，保留失败状态、Gate 目录及原始日志，不清资源、不关机。恢复后使用新 commit、新 Gate、新 candidate 和新 release ID，不复用失败发布。

validator 尚未启动的失败使用独立 `reconcile-vm-preserve <release_id>`，不能调用依赖 Gate 的生产 reconciliation。此入口仅接受原本运行、未由 release 启动的 VM：失败 runner 已退出，manifest/runner/持久 owner 身份一致，本地无 Gate/生产 state，远端 Gate、生产 release 和 active claim 全部不存在，无 validator、构建或空间检查进程，VM boot ID/电源与 dev 健康可证明，生产 Nginx 和 backup timer 正常。入口在发布全局锁与跨 checkout VM 身份锁内重新核对，只把失败租约收口为 released/preserved，不改变失败状态、不删证据、不启动或关闭 VM。任何查询失败、状态漂移、已开始 validator/生产或本次启动 VM 都拒绝。owner 是最后提交标记，前序写失败保留原 owner，重新核对后才能收口。

`stage_assets_verified` 之后没有 `production_preflight`，且 runner 已退出时，归类为 caller/runner interruption。只有 active claim 精确匹配、没有 production state、旧应用 healthy、Nginx active、backup timer enabled 且没有危险阶段，才允许 claim-only recovery。任何状态不明、迁移或公开流量已开始，都保持 `blocked`，不得删除 marker 或手工编辑 JSON。

一次 release 只允许一个 worker、一个 active claim 和一个 candidate。`.release.lock` 是 OS 文件锁，不以锁文件是否存在判断是否持锁；worker 在本地检查后、首次 VM 连接前持锁，启用生命周期时同时取得跨 checkout VM 身份锁，保持到最终 cleanup/关机核实或失败收口。持久所有权不会因释放锁或 worker 退出而被自动接管。

## 恢复 Runner 原子版本与断点续跑

恢复 runner 必须上传并使用当前 commit 的单一 helper bundle，至少包含 orchestrator、restore、cleanup 和 reconcile。bundle 以小写 SHA-256 绑定到 manifest、runner state 和最终报告；新版 supervisor 不得回退调用事故 release 目录内的旧 helper，旧资产也不得删除或覆盖。

恢复 runner 按 `postgres_restored`、`redis_restored`、`compose_restored`、`app_healthy`、`nginx_restored`、`backup_units_restored`、`claim_reconciled`、`state_cleanup` 顺序保存幂等 checkpoint。重连或进程中断后先复核现场再跳过已完成阶段；状态不一致时 fail-closed。业务已经恢复、只剩 cleanup 时，不得重新执行数据库或 Redis 恢复。

三层门禁时间预算为 `fast=0-2min`、`specialized=5-15min`、`full=20-60min`。这些值仅用于计划、状态心跳和最终报告，不缩短子阶段原有 timeout，也不授权调用端在预算到期后杀死 runner。

失败租约恢复在VM上还须独占既有发布单元锁，以排除SSH断线后仍在途的安装和VM-only任务；默认分支存在validator启动原始日志时，即使Gate目录缺失和进程已退出也拒绝收口。显式构建失败分支另按上述严格证据验真。生产健康检查沿用Gate前入口策略，允许健康的needs_update，不要求尚未发生的生产策略升级；镜像身份和其余健康、备份、claim校验不放宽。


### 进程存活身份与构建依赖前置合同

应用 runner、独立插件 runner 与 consumed 发布 finalization 统一使用 `release.process.process_identity`。Windows 显式声明完整 HANDLE 和 Win32 调用类型，使用同一句柄在读取创建时间前后执行 `WaitForSingleObject(handle, 0)`：已终止返回无存活身份，等待超时才允许返回原格式的创建时间 token。保留进程句柄不代表进程仍存活；真实退出码 259 也不能以 `STILL_ACTIVE` 数值推断存活。访问拒绝、等待失败或时间查询失败按未知阻断，取得的句柄最终关闭。Linux 的不存在 PID 和僵尸/退出状态没有存活身份，权限、格式和读取异常继续阻断。三入口不得各自维护弱化实现；finalization 保持既有未知身份错误合同。

依赖包括四个固定基础镜像 `docker.m.daocloud.io/library/node:24-alpine`、`docker.m.daocloud.io/library/golang:1.27.2-alpine`、`docker.m.daocloud.io/library/alpine:3.21`、`docker.m.daocloud.io/library/postgres:18-alpine`，以及原 Docker Hub frontend `docker.io/docker/dockerfile:1.7`。五角色各解析一次 tag descriptor，随后按 digest 读取并校验 index、唯一 `linux/amd64` 子 manifest 的原始字节摘要、长度、media type 及 config/layer 描述；不能只用 HTTPS、认证或 metadata 成功证明完整依赖可用。

正式发布在准备生产恢复输入前，使用实际 `default` builder、`docker` driver 和 `linux/amd64` 平台完成一次无 `RUN` 的 BuildKit solve：同 digest frontend 实际执行，四个基础镜像都向 scratch 导出 `/etc/os-release` 并核对物化结果。只读有界 proof 绑定 release、完整 commit、Dockerfile/helper SHA、五角色 digest、物化摘要和 builder/daemon/context 身份摘要，并一次绑定 manifest。Gate v2、历史 Gate v1 的新执行和 VM-only 三条入口均要求该 proof；新 manifest 的 `buildkit-dependencies-v1` marker 使签名 Gate 强制验证完整 proof，历史无 marker 的签名保持原字节可读。候选构建前只复核 proof 与当前身份，按冻结 digest 构建，不重复 solve 或解析 tag。检查和构建均不自动重试、不切源、不改正式 daemon/global 代理，仅在 Docker 子进程范围合并镜像站 NO_PROXY 条目；该 solve 不证明后续包下载或应用编译成功。

构建诊断只返回固定白名单状态、已验证数量和 `build_registry_502`、`build_registry_eof`、`build_registry_auth`、`build_registry_tls`、`build_timeout`、`build_space`、`build_compile`、`build_registry_metadata_invalid`、`build_dependency_contract`、`build_preflight_unproven` 或 `build_unknown` 等固定原因码。原始 metadata、stderr 和构建日志只保留于远端本 release 的私有目录，目录 `0700`、文件 `0600`；不得整体回显、下载到本地或输出代理值和认证响应。失败 release、原始日志和身份记录保持不变，后续仍按既有正式 reconciliation 与新发布合同执行。

诊断另含固定阶段、角色、已知 `HEAD`/`GET` 或 `unknown` 及 `retry_count=0`。validator 内的 proof 失败记录为 `build_dependencies`，不得误记成已尝试 candidate；使用显式 `reconcile-vm-preserve --failed-stage build-dependencies` 时，除原候选失败合同的锁、owner/boot、退出、manifest/raw-log、无 probe/签名/生产副作用证明外，还要求候选日志和身份文件从未创建。原本运行且非本 release 启动的 VM 才允许保留并释放租约；原 candidate-build 分支不放宽。


### 隔离 probe 的 PostgreSQL 所有权与失败证据

VM Gate 的 fast 克隆与 specialized/full 恢复统一由 `vm-probe-config.py` 生成临时 probe 连接闭包：VM 有效的 `DATABASE_*` 环境（非空环境优先，空值回落配置文件）是凭据权威，probe 配置只修改副本，生产配置与恢复包保持不变。创建隔离库前必须用当前 PostgreSQL 不可变 image、隔离 network 和 `postgres.env` 完成 `current_user|current_database` 认证预检，且数据库名为 `sub2api_dev`、角色为规范化应用角色；不再要求生产配置的 user 与 VM owner 相同，也拒绝别名、merge、重复键和无法确定的写法。随后统一使用 `pg_restore --no-owner --role <应用角色>` 建立隔离对象；数据库 owner 或 GRANT 不能替代表、序列和函数的 DDL 所有权。验证只操作本 release 独占的 `sub2api_v2_*`/`sub2api_probe_*` 库和 probe Redis，不改变源库、生产权限或生产恢复配置。probe 连接目录及 env 文件为 0700/0600 私有临时资产，成功或失败均清除，失败仅保留本 release 的私有有界诊断。

migration plan、fixture bootstrap 和恢复探针的非零退出必须先保存退出码与输出，再断言成功，避免 ERR trap 在证据落盘前退出。失败不得继续签名 Gate 或启动生产发布。真实 PostgreSQL 回归同时证明旧恢复方式会拒绝应用角色 DDL、两条新恢复来源均可执行 DDL，以及源库对象和权限不变。

### fast fixture 失败的专事故保留收口

`reconcile-vm-fast-fixture-preserve <release_id>` 与 `verify-vm-fast-fixture-preserve <release_id>` 只接受代码冻结的单一事故。必须校验原 manifest、runner、state、VM 生命周期及远端阶段文件的固定字节摘要；原 worker 已退出，VM 原本运行且 boot 未变，正式签名/生产发布未开始，隔离数据库、容器、网络和临时文件均不存在。VM 证明在既有双锁下只读执行，生产核对无 claim、旧镜像与健康，查询未知或失败一律阻断。

收口不修改原失败证据、不恢复数据、不删除资源、不关机、不重跑 Gate。当前已提交推送的 helper 身份独立绑定 checks/result，持久化后重新读回验真并复查现场，最后将 shared owner 置为 released；中断后只按既有独立记录续验，成功重放仍复核现场。helper 本身列入恢复敏感文件；任何后续字节、模式、删除或迁移必须重新审阅，不能套用到其他事故。新发布仍使用新的完整 commit、candidate 和签名 Gate。

## 快照建立前的 claim 收口

`freeze` 在本 release 状态快照建立前失败，不代表已停止生产或迁移。先运行 `reconcile-inspect <release_id>`；只有原 worker 退出、签名 Gate/claim/生产快照身份完整、旧镜像与迁移目录和路由未变化、备份 units 正常且不存在 state/staging、候选/迁移容器与切流副作用时，才允许既有 `reconcile <release_id> --mode recover` 执行 claim 收口。

该分支独立写入 `pre-state-claim-checks.json` 和 `pre-state-claim-result.json`，保存原失败证据摘要并重复验真，最后受控释放原共享 VM owner。原 runner、production result、state 和 VM 生命周期事故文件保持不变；claim 收口不是应用部署成功，后续部署使用新 release 和新 Gate。未知、缺失、链接、boot/owner 漂移或任何副作用不能按本分支处理。

`maintenance/181/{mask,restore}-backup-units.sh` 作为通用 unit 事务只验证状态目录几何与严格 ID 格式，不维护应用 profile 白名单；正式未知 profile 仍在受信应用合同和 Gate/context 中拒绝。
