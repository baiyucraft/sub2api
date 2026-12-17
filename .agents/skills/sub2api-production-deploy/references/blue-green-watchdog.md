# 双实例容量与持续版本核验

## 容量证据

Profile 297 起，蓝绿预检的 `capacity-preflight.json` 先核对现有存储预算，`dual_instance.status=pending_vm_peak` 表示还在等待签名 VM 证据。生产执行器在上传前用已验签的 `manifest` 和 `evidence.dual_instance_peak` 重新计算，结果保存到 `capacity-production.json`。停机模式保留原有容量判断。

`PeakSampler` 在隔离 VM 创建候选容器后、启动前记录数据目录和数据库基线。启动后立即采样，直到后台激活验证完成。每轮都核对候选、独立 PostgreSQL 和 Redis 的容器 ID、镜像、进程及启动时间。首尾实际样本至少相隔 1800 秒，单调时钟记录的启动空窗、采样间隔和结束空窗都不得超过 10 秒。签名证据还须与演练的候选容器、镜像、启动及激活时间一致。要求 Linux cgroup v2、可读宿主机进程信息和 Docker 计量。身份变化、采样异常或缺少峰值都阻断。短于间隔的尖峰可能遗漏。

生产读取三次当前槽、CPU 空闲量、可用内存、文件描述符、数据库连接与备用端口状态。CPU 和内存可用量受进程亲和性与各级 cgroup 配额和用量约束。CPU、内存、文件描述符和两种连接数取 VM 与现场较高值，上浮 25% 后向上取整。连接数使用全服务已连接数作为保守估计，PostgreSQL 上限扣除保留连接。宿主机网络模式同时检查备用业务端口和内部端口。Docker 和 containerd 分别预留候选可写层，再按设备合并数据目录及数据库增量，每项额外留 64 MiB 和 1024 个 inode，并叠加已有各阶段及各盘保留量。余量不足或无法证明时停止，不清理、不降级为停机模式。

## 独立看门狗

在授权的宿主机维护窗口安装。将同一受审版本 `scripts/release/` 下的 `version_watchdog.py`、`migration_planner.py` 放在 `/usr/local/lib/sub2api-version-watchdog/`，目录与文件由 root 持有且其他用户不可写。把 `sub2api-version-watchdog.service`、`sub2api-version-watchdog.timer` 放在 `/etc/systemd/system/`。环境文件 `/etc/sub2api-version-watchdog.env` 由 root 持有，权限 `0600`，配置以下字段。

- `PUBLIC_DOMAIN`、`DIRECT_IP`、`RELAY_IP` 取已登记的域名、直连和中继 IPv4 地址。宿主机必须能以该域名经两个地址完成 HTTPS 校验。
- `TRUST_SHA256` 使用受信任的 VM Ed25519 公钥原字节 SHA-256 小写十六进制摘要。
- `HEALTHCHECKS_URL` 复用已有 Healthchecks 运维告警方式，为五分钟任务分配独立检查地址、超时和接收人，不共用每日备份心跳。不要把地址、令牌或配置文件纳入报告。

首次停机引导至 297 及以上版本时，先经授权安装并加载 systemd 单元、脚本和告警配置。预检要求两个单元已加载，旧三字段槽引导前无需运行 timer。支持 `/internal/release` 的新版应用完成 Gate 消费并通过证据核验后，执行器在 `postdoctor` 检查前单次启动 service。通过后再用 `enable --now` 启用 timer，复核 `enabled` 和 `active`。已满足这两个条件时不重复启动。失败保留已消费状态，修复后经显式 `finalize-consumed` 重试。蓝绿发布沿用已启用的定时器。

每五分钟检查 `.consumed` 签名、实际 Docker 镜像与二进制版本和提交、迁移目录与兼容校验和、后台单主、托管 Nginx 及本地和双公网路径返回的实例与后台状态。只读探针不切流、不接管、不执行迁移。监测从宿主机发起，发布流程中原有独立观察节点检查仍需保留。

日志 `version_watchdog=verified` 表示本轮通过。存在有效且未过期的 `.active-release` 时输出 `releasing`，出现切流意图或切流记录时输出 `switching`，两者只发送任务存活心跳。蓝绿切流或回退须使用两个不同端口，停机发布复用原端口。除签名到期时间外，准备、蓝绿切流意图、候选观察与排空、反向排空、最终核验和停机开放分别限时 120、10、75、70、15、30 分钟。检查中发布声明、活动槽、`route-switch-intent` 或 `route-switched` 发生变化时重新检查一次。重复变动、阶段过期或重读后内容无效均触发告警。

回退后如旧目录以外仍有迁移，须核对正向签名、兼容性证据和扩展后的完整目录。重新创建的旧容器核对只读 `rollback-input` 挂载与镜像环境。未停旧槽回切时核对原容器 ID、反向排空终态、切流记录、`.recovered` 和原实例 `restart-input` 到 `/run/sub2api-rollback` 的唯一只读挂载。核对入口命令及容器内外启动脚本、实例、镜像、`active/identity`、Gate 三件套和 `progress`。原 Gate 与前缀重签 Gate 分别用同一受信公钥验签，正向发布 ID、双方镜像、提交、目录摘要和迁移计划须一致。已完成前缀只能延长或保持不变，回切终态进度须等于计划步数。

过期、签名不符、状态漂移或无法证明时发送 `/fail` 并退出 1。告警配置缺失或通知失败时退出 2，需另查外部超时告警。`doctor` 对新版槽检查版本定时器已启用且活动，复用稳态检查，不触发外部告警。仅离线回归无法证明定时器已启用、告警已送达或线上版本一致。
