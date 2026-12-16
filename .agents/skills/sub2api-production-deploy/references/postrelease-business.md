# 发布后只读业务抽验

适用迁移 317、318 和停机发布的 `sub2api:18080` 槽。取得现场只读授权，完成生产结果验真，确认发布、备份、恢复和维护窗口均已结束后，在主树运行一次。三个参数取自经核对的在服提交、镜像和实际切流回执。`--live-at` 使用带时区的 ISO 时间，精度最多微秒。不要用计划时间代替切流时间。

```powershell
python -I -B -S -X utf8 .agents/skills/sub2api-production-deploy/scripts/postrelease_business.py `
  --commit $verifiedCommit --image-id $verifiedImageId --live-at $verifiedCutover --execute-read-only
```

入口经登记的 `SSHRunner` 访问生产，关闭原始日志和事件记录。查询前后检查维护状态、在服身份、容器健康和启动时间。数据库须为 PostgreSQL 16+ 主库，应用时区须为上海，时钟偏差不超过 5 秒。执行器使用 `pg_read_all_data` 和单个可重复读只读事务，结束时回滚。连接 3 秒，等锁 300 毫秒，单语句 5 秒，事务空闲 8 秒，`psql` 19 秒，SSH 总限时 25 秒。无重试，不申请发布锁，不触发同步、补发或扣费。

## 读取结果

退出码 `0` 仅表示样本一致。`1` 表示执行失败、跨日或证据格式异常，丢弃全部部分结果。`2` 表示证据不足，`3` 表示需复核。报告包含目标、SQL 摘要、上海时间窗和脱敏汇总。各窗口左闭右开，截止 `snapshot_at`，起点取实际切流、上海当日零点和各回看时限的最晚值。`capped` 提示抽样截断，抽样上限不限制历史扫描量。

- `migrations` 检查 317、318 的去首尾空白摘要、表、迟到触发器和发放唯一约束。`publication` 检查前 30 个完整上海日的覆盖及最多 1,000 份当日冻结资格。前 32 份与当前聚合存在差异可由迟到消费造成。
- `billing` 在最近 15 分钟合计最多取 500 条，逐类检查订阅标识、倍率与金额。优先级依次为组百分比、组固定倍率、用户百分比、冻结活动、组基础倍率。`positive_paid` 单列余额、订阅和冻结档实付，冻结档可与前两项重叠。缺样、只有免费记录、未知来源均不足以验证相应分支。日志无法证明实际入账，窗口内调价需单独核对。
- `sync` 从最近 30 分钟的阈值发放与正实付各取最多 100 条，按最近活动选最多 8 人。同一游标逐人读取，仅回传合计。按上海日分别取有效来源最大额再向下取整，非整首日排除启用前消费和观察窗内发放自证。历史已发包含已用。`gap_credits` 汇总逐人正差额，`closed_day_gap_credits` 表示仅已结束日应得就超过历史已发的部分。`gap_with_draw` 和 `gap_with_today_crossing` 只说明差额用户在窗口内有抽奖迹象或当日跨档，无法确认同步顺序。
- `no_natural_grant`、待固化下限或短缺时等待自然样本。不能据此判漏发。`multi_step_matched` 允许历史累积，`today_raw_multi_matched` 还要求今日明细在窗口内跨至少两档并与新增发放数吻合。整体样本一致要求后者至少一人，仍无法证明重复调用幂等。混合来源、未来记录或阈值变动需复核时序，重复索引和超发直接报复核。

## 离线验证

将 `SUB2API_TEST_POSTGRES_BIN` 指向本地 PostgreSQL 16+ 的 `bin` 目录，安装 `psycopg` 后运行以下命令。测试仅在 `.tmp` 新建临时回环集群并装入合成数据和真实迁移，使用 psycopg 执行查询，不读取现场配置。未设置该变量时跳过数据库用例。

```powershell
python -I -B -X utf8 -m pytest -q .agents/skills/sub2api-production-deploy/scripts/tests/release/test_postrelease_business.py
```
