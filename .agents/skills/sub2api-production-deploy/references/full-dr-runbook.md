# 完整灾备演练

在项目 main 工作树使用 `scripts/full_dr.py`。入口要求当前登记 profile、完整 SHA、干净的 main，且本地 `refs/remotes/origin/main` 与 HEAD 一致。操作者先确认目标已推送并刷新该跟踪引用。连接和路径使用现有发布配置，VM 与发布持锁复用既有共享所有权域。

本场的意图、授权、观测、审批、签验与释放收据都绑定同一次运行。执行中保留 `run-*`、`work-*`、`observation-*` 及场次原件。遇到漂移或已有阶段开始收据，先按对应读回入口对账。

## 准备清单与目录

使用下例前填入已核对的环境变量 `FULL_DR_PROFILE`、`FULL_DR_ACTIVE_RELEASE`、`FULL_DR_SESSION` 和整数 `FULL_DR_ATTEMPT`。在根目录下的私有 `.tmp/full-dr-inputs/<session>/` 准备以下输入。

- `owner-source.json` 保存用户原话，含 `entry.role=user` 和非空 `entry.text`。`owner-item-readback.json` 保存事项读回，含 `events[].id` 和 `events[].text`。两处原话可能不同，保留原始字节。
- 核对选定事项事件确系 owner 授权后，填写 `owner-scope.json`。字段为 `schema=1`、`type=full-dr-owner-authorization`、`decision=approve`、`scope=offline-full-dr-only`、`target_commit`、`profile`、`mode=downtime`、`active_release_id`、`session`、`run`、`operator`、`reviewer`、`owner_source_sha256`、`owner_item_sha256`、`owner_event_id`、`owner_event_text_sha256`。`run` 只写运行目录名，最后一个摘要取所选事件 `text` 的 UTF-8 字节。操作者与独审使用不同身份。
- 当前在服 release 的五份原件在 `.tmp/releases/<active_release_id>/`。清单绑定 `manifest.json`、`gate/gate.json`、`gate/gate.sig`、`gate/production-result.json`、`release-report.json`。观察和冻结继续用原生 Gate 验真核对在服镜像与已消费发布状态，并读取原始 `gate/candidate.tar.gz`。如果候选归档已经退役，按既有证据流程取得原始归档。

以下 PowerShell 命令在本地计算清单。清单包含整数 `schema=1`、目标、profile、停机模式、19 个正式驱动文件、在服 release 的五份原件、两份授权原件及范围摘要。可选 `--guest-storage-report <绝对路径>` 写入 Linux 报告摘要，默认其值为 null。

```powershell
$root = (Get-Location).Path
$entry = Join-Path $root '.agents/skills/sub2api-production-deploy/scripts/full_dr.py'
$commit = (git rev-parse HEAD).Trim()
$drProfile = $env:FULL_DR_PROFILE
$active = $env:FULL_DR_ACTIVE_RELEASE
$session = $env:FULL_DR_SESSION
$attempt = [int]$env:FULL_DR_ATTEMPT
$stamp = "$($commit.Substring(0,12))-r$attempt"
$inputDir = Join-Path $root ".tmp/full-dr-inputs/$session"
$run = Join-Path $root ".tmp/full-dr/$session/run-$stamp"
$obs = Join-Path $root ".tmp/full-dr/$session/observation-$stamp"
$work = Join-Path $root ".tmp/full-dr/$session/work-$stamp"
$source = Join-Path $inputDir 'source-manifest.json'
function Invoke-Dr {
    & python -X utf8 -I -S -B $entry @args
    if ($LASTEXITCODE -ne 0) { throw "Full DR exit $LASTEXITCODE" }
}
function Get-DrHash([string]$Path) {
    (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}
```

如果在本地填写 `owner-scope.json`，用以下命令从选定的原件计算三个字段，避免人工抄写摘要。其中 `$selectedEventId` 为已人工核对的 owner 事件 ID。

```powershell
$ownerSource = Join-Path $inputDir 'owner-source.json'
$ownerItem = Join-Path $inputDir 'owner-item-readback.json'
$item = Get-Content -Raw -Encoding UTF8 -LiteralPath $ownerItem | ConvertFrom-Json
$selected = @($item.events | Where-Object { $_.id -ceq $selectedEventId })
if ($selected.Count -ne 1 -or -not $selected[0].text) { throw 'Owner 事件无法唯一确认' }
$sha = [System.Security.Cryptography.SHA256]::Create()
try {
    $textHash = -join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($selected[0].text)) |
        ForEach-Object { $_.ToString('x2') })
} finally { $sha.Dispose() }
[ordered]@{
    owner_source_sha256 = Get-DrHash $ownerSource
    owner_item_sha256 = Get-DrHash $ownerItem
    owner_event_text_sha256 = $textHash
} | ConvertTo-Json
```

授权范围填写完毕后生成清单并准备运行目录。提供紧凑 Guest 证据时，把 `--guest-storage-report` 和报告绝对路径作为一对参数加入 `$guestManifestArgs`。

```powershell
$ownerArgs = @('--owner-source', (Join-Path $inputDir 'owner-source.json'),
               '--owner-item-readback', (Join-Path $inputDir 'owner-item-readback.json'),
               '--owner-scope', (Join-Path $inputDir 'owner-scope.json'))
$guestManifestArgs = @()
$manifestHash = Invoke-Dr manifest --commit $commit --profile $drProfile --active-release-id $active `
    --output $source @ownerArgs @guestManifestArgs
$sourceArgs = @('--source-manifest', $source, '--source-manifest-sha256', $manifestHash)
Invoke-Dr verify @sourceArgs @ownerArgs
Invoke-Dr prepare --run-dir $run @sourceArgs @ownerArgs
$runArgs = @('--run-dir', $run, '--source-manifest-sha256', $manifestHash)
```

`prepare` 逐字节复制脚本，完成后运行目录只有 19 个驱动文件。重跑时使用新场次和与新运行目录匹配的授权范围。

## 观察、验证与冻结

前三条观察命令读取生产快照、镜像导出长度及归档配置，用本场 `active-pin.json` 交叉核对。VM 容量观察只读。归档计量 fixture 仅在显式 `vm-meter-check --execute` 时于 Linux VM 的私有挂载命名空间运行，报告固定写入本场 observation。入口复算实际 meter 与 fixture 字节、核对九项正反例、隔离、清理和时效。

```powershell
$observed = Invoke-Dr observe @runArgs --observe-production-readonly | ConvertFrom-Json
Invoke-Dr observe-exports @runArgs --observe-production-readonly
Invoke-Dr observe-archive-layout @runArgs --observe-production-readonly
Invoke-Dr observe-vm-capacity @runArgs --observe-vm-readonly
Invoke-Dr vm-meter-check @runArgs --execute
$scope = Get-Content -Raw -LiteralPath (Join-Path $obs 'recovery-review-scope.json') | ConvertFrom-Json
$sampleNames = @('recovery-review-scope.json', 'production-observation.json', 'active-pin.json',
                 'production-export-lengths.json', 'production-archive-layout.json')
$sampleHashes = @($sampleNames | ForEach-Object { Get-DrHash (Join-Path $obs $_) })
$freezeArgs = @('--observation-sha256') + $sampleHashes + @(
    '--archive-meter-linux-sha256', (Get-DrHash (Join-Path $obs 'archive-meter-linux.json')),
    '--helper-sha256', $scope.scope.recovery_helper_bundle_sha256,
    '--snapshot-sha256', $observed.production_snapshot_sha256)
Invoke-Dr validate @runArgs @freezeArgs
Invoke-Dr freeze @runArgs @freezeArgs
$intentHash = Get-DrHash (Join-Path $run 'drill-intent.json')
$frozenArgs = $runArgs + @('--intent-sha256', $intentHash)
Invoke-Dr verify-frozen @frozenArgs
Invoke-Dr review-material @frozenArgs
```

`--snapshot-sha256` 是生产快照的原生文档摘要，`--observation-sha256` 中第二项是快照文件原始字节摘要。冻结时重新推导恢复分类和 helper 闭包，要求确属 `full`。如果观察材料发生变化，重新取证并使用新授权场次。

启用紧凑 Guest 临时存储路径时，在冻结前把 `guest-storage-linux-tests.json`、`guest-storage-linux-tests.log`、`guest-storage-asset-bridge.json` 放入本场 observation。清单中必须固定报告摘要。初审另提交绑定 target、helper、测试报告、日志与 asset bridge 的独立批准原件，并用 `--guest-storage-approval` 和 `--guest-storage-approval-sha256` 一起传入。无此批准时使用保守预算。

## 预算与独立审阅

```powershell
$probe = Invoke-Dr workload-plan @frozenArgs | ConvertFrom-Json
Invoke-Dr observe-workload @frozenArgs --observe-production-readonly --workload-sha256 $probe.probe_sha256
$vmFile = Join-Path $obs 'vm-capacity-observation.json'
$vm = Get-Content -Raw -LiteralPath $vmFile | ConvertFrom-Json
Invoke-Dr budget @frozenArgs --phase-sha256 (Get-DrHash (Join-Path $run 'phase-sources.json')) `
    --review-material-sha256 (Get-DrHash (Join-Path $work 'review-material.json')) `
    --workload-sha256 (Get-DrHash (Join-Path $obs 'production-workload-observation.json')) `
    --vm-sha256 (Get-DrHash $vmFile) --vm-boot $vm.boot_id --vm-device $vm.vm_device --vm-block $vm.vm_block_bytes
Invoke-Dr independent-offsite @frozenArgs --active-pin-sha256 (Get-DrHash (Join-Path $run 'active-pin.json'))
$material = Invoke-Dr review-prepare @frozenArgs | ConvertFrom-Json
```

`budget` 在本场 work 目录生成 `capacity-source.json` 和 `budget.json`。复算覆盖生产、VM 和控制机的阶段峰值、文件系统分配和 inode。VM 观测的 `vm_seed_sha256` 随预算项绑定，持锁及克隆阶段复核。异地只读预览由独审核对，实际持锁前仍重新确认异地空间与运行配置。

独审人员检查材料、源码、传输检查项、两份原话与所选事项事件，再显式提交双审。启用紧凑路径时，独审在预览和批准两次 `review-prepare` 都传入紧凑批准原件与摘要。

```powershell
$reviews = Invoke-Dr review-prepare @frozenArgs --approve --role independent-reviewer --reviewer $material.reviewer `
    --material-sha256 $material.material_sha256 --driver-reviewed --owner-scope-reviewed `
    --transfer-checks-sha256 $material.transfer_checks_sha256 | ConvertFrom-Json
Invoke-Dr check-reviews @frozenArgs
$live = $frozenArgs + @('--review-sha256', $reviews.review_sha256, '--execute')
Invoke-Dr preflight @live
```

## 持锁、执行与签验

在单独终端使用同一组 `$live` 参数运行 `Invoke-Dr hold @live`。这一命令保持前台等待。核对运行目录下 `locks-status.json` 已持有本场所有权后，在另一个终端执行后续阶段。

```powershell
foreach ($phase in @('capture', 'probe', 'download', 'export', 'upload', 'helper', 'runtime', 'inputs', 'stage')) {
    Invoke-Dr $phase @live
}
# 独审核对实际离线输入和暂存收据，暂存与启动均要求至少保留 1200 秒授权窗口。
Invoke-Dr review-offline @frozenArgs --approve --role independent-reviewer --reviewer $material.reviewer `
    --request-sha256 (Get-DrHash (Join-Path $run 'offline-request.json'))
Invoke-Dr launch @live
Invoke-Dr monitor @live
$collection = @(Invoke-Dr collect @live | ForEach-Object { $_ | ConvertFrom-Json })
if ($collection.status -contains 'retryable_not_ready') {
    throw '尚未达到正式采集条件。继续 monitor，确认终态后再运行 collect。'
}
if (-not (Test-Path -LiteralPath (Join-Path $run 'measurements.json') -PathType Leaf)) {
    throw '缺少正式测量收据。先核对采集结果。'
}
Invoke-Dr clock @live
Invoke-Dr review-post @frozenArgs --approve --role independent-reviewer --reviewer $material.reviewer `
    --receipt-sha256 (Get-DrHash (Join-Path $run 'measurements.json'))
Invoke-Dr sign @live
Invoke-Dr release @live
```

`collect` 返回 `retryable_not_ready` 时尚未开始正式采集，可继续 `monitor` 并在有终态证据时再次查询。正式阶段的开始、退出与不确定状态由原生收据保留。`sign` 前须具备终态独审、原生时钟证明和完整测量。签发后核验 `signed-verification.json` 与 `full-recovery-evidence.json`，等待持锁终端退出，再核对释放事实和本场状态。完整灾备签验证据供现有恢复门禁读取。VM Gate 与生产发布有各自的授权和结果。

## 异常对账

- 明确处于采集前、且探明无副作用时，使用 `Invoke-Dr abort @live` 请求 holder 释放。明确失败并需要保全现场时可使用 `Invoke-Dr retain @live`。
- launch 已发起且回执不确定时以 `Invoke-Dr reconcile-launch @live` 读取原发起记录并对账。消耗操作保留每阶段仅一次的开始收据。
- 正常结束时若 holder 释放终态缺失，用 `Invoke-Dr reconcile-release @live` 复核原有锁与远端释放事实。
- 采集前失败且已保全现场时，使用 `Invoke-Dr precapture verify @runArgs` 生成外层收据与计划摘要，再按[采集前对账](full-dr-precapture.md)核对和审批。只读 `inspect` 需要 `--receipts-sha256` 和 `--plan-sha256`。实际 `apply` 还须传入本场 `--review-id`、`--action-id` 和 `--execute`。进程、所有权或副作用不明时保留现场。
