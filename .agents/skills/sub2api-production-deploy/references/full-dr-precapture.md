# Full DR 采集前保留租约收口

适用于当前场次的停机演练。采集在写入首件之前明确失败，原 holder 按原生 `retain` 流程退出，共享 owner 保留为 `retained`，VM 起初已运行。采集已写入、任一退出结果未知、共享 owner 漂移、发现临时文件或任一锁无法匹配时，保全现场并交独立审阅。

## 复算当前场次

在 main 项目根运行。使用最终已推送提交的 19 个冻结驱动、本场 owner 授权原件及两份原生 driver/source-transfer 审阅。准备同场 `work-<目标前12位>-r<次数>/precapture-authority.json`，字段如下。

| 字段 | 内容 |
| --- | --- |
| `schema` | 整数 `1` |
| `orca_exe`、`orca_exe_sha256` | 本机具备审计权限的原生 Orca CLI 的绝对路径及其 SHA-256 |
| `orca_run` | 本次收口双审使用的 Orca Run |
| `review_task`、`execute_task` | 本次独立审阅、执行者各自的 Orca Task |
| `ssh_config_sha256` | 本场使用的现有部署连接配置的原字节 SHA-256，登记摘要即可 |

`verify` 读取本场 `run-*`、同级 `observation-*`、`work-*`。holder 在原生两把本地锁仍受持的窗口内写入 `locks-local-identity.json`。统一入口为 `hold`、`capture`、`retain` 分别保留起止、退出码、双流和进程证据。复算验证退场时间、失败请求与远端退出的链接、空副作用和现存证据文件字节。Git 查询限本地，复算过程不连接 VM 或 Orca，也不写收据。

~~~powershell
$entry = '.agents/skills/sub2api-production-deploy/scripts/full_dr.py'
# $run 是本次 run 目录绝对路径，$manifest 是场次 source-manifest.json 原字节 SHA-256。
python -X utf8 -I -S -B $entry precapture verify --run-dir $run --source-manifest-sha256 $manifest
~~~

将输出的 `receipts_sha256`、`plan_sha256` 和完整 JSON 交独立审阅。审阅者复算时应加 `--receipts-sha256 $receipts --plan-sha256 $plan`，用两路获得的摘要验证同一份原件。授权登记与本场冻结树均进入计划摘要。

## 独立审阅和授权

业务 owner 批准的本场 Full DR 范围仍由原生驱动验真。共享 owner 收口再需要两份新的 Orca 原始消息。独立审阅者向本次 Run 发送一封 `handoff`。协调者随后向本次执行 dispatch 发送一封 `handoff`。两份消息对象只含 `record_kind` 和完全相同的 `claims`，采用键排序、紧凑 ASCII JSON，无末尾换行。两封的 `record_kind` 依次为 `review`、`authorization`。

| `claims` 字段 | 内容 |
| --- | --- |
| `purpose` | `full-dr-precapture-release` |
| `approval_id` | 本次唯一标识，12 到 96 个字母、数字、点、横杠或下划线 |
| `reviewer`、`executor` | 各自原始 Orca dispatch 的 `assignee_orca_session_id` 加前缀 `orca-` |
| `issued_ns`、`not_before_ns`、`expires_ns` | UTC Unix 纳秒整数。签发不早于两派发，签发、审阅消息、协调授权消息、生效依次有序，签发到过期最多 900 秒 |
| `binding` | `verify` 输出的完整 JSON 对象 |
| `decision` | `approve` |

执行人使用所登记本机 Orca 的仍在任 dispatch，通过原生消息和派发回读验证双方身份、归属、代次及撤销状态。调用须使用实值授权和显式 `--execute`。

~~~powershell
python -X utf8 -I -S -B $entry precapture apply --run-dir $run --source-manifest-sha256 $manifest --receipts-sha256 $receipts --plan-sha256 $plan --review-id $reviewId --action-id $actionId --execute
~~~

入口验证共享 owner 仍与原生命周期逐字相同，旧本地进程与 VM holder PID 全部消失。保持已有全局 release 锁、共享 VM 租约锁、同 boot 同 inode 的远端 Gate EX 和 unit SH。沿用核过的原生远端 holder 协议，追加单元、进程、暂存目录、挂载及引用空证据。锁持续持有至后验和退出回执。收口先对空场发两次新挑战，独占发布收据，在替换 owner 前再查真实授权、原件、空副作用、活动栅栏和时效。只替换共享 `owner.json` 的释放状态、清理状态、更新时间及新收据摘要，保持 `running`。演练文件、原始失败和保留终态供后续审阅。

## 中断后只读对账

同一级的 `precapture-<目标前12位>-r<次数>` 只创建一次。任何异常保留现场、临时文件、备份和已发布的记录。已有该目录的尝试不得重入写操作。取得共享域只读权限后复算下列命令，检查归档双审原件和同场计划的对应关系。

~~~powershell
python -X utf8 -I -S -B $entry precapture inspect --run-dir $run --source-manifest-sha256 $manifest --receipts-sha256 $receipts --plan-sha256 $plan
~~~

| 状态 | 本地证据 |
| --- | --- |
| `retained_no_receipt` | 收据尚未发布，共享 owner 与 retained 原件一致 |
| `retained_receipt_only` | 替换前凭证已发布，共享 owner 仍是原件 |
| `committed_post_unknown` | 共享 owner 已提交，缺替换后复核 |
| `committed_remote_exit_unknown` | 已复核，缺可证实的远端退出 |
| `released_post_and_exit_recorded` | 提交、替换后复核及远端正常退出均有记录 |

额外记录、跳序、原件不稳定、共享替换残件或 owner 未知均阻断。只读对账核验历史记录，不续签许可。仅完整收口证据成立并取得新场授权后才筹备下一场。

离线回归使用合成场次、模拟派发和远端协议。Windows 测试在临时目录实跑证据发布与 owner 替换，现场命令单独授权。
