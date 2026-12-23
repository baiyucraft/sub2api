# 发布与运维报告模板

## 目录

- [报告元数据](#报告元数据)
- [变更与门禁](#变更与门禁)
- [代码与镜像](#代码与镜像)
- [运维资产](#运维资产)
- [插件包](#插件包)
- [VM 验证](#vm-验证)
- [生产备份与恢复点](#生产备份与恢复点)
- [生产切换与验收](#生产切换与验收)
- [业务语义验收](#业务语义验收)
- [版本基线](#版本基线)
- [RPO、RTO 与遗留项](#rpo-rto-与遗留项)
- [脱敏声明](#脱敏声明)

只填写本任务重新核验的白名单字段，不复制原始命令输出。所有在线结论带 `checked_at`；没有证据写 `unknown` 或 `not_checked`。

## 发布证据优先级

一键发布的退出码和控制台末行只是入口结果，不是唯一事实源。报告前必须交叉核验：

1. `gate/gate.json` 的签名 manifest 与 evidence：完整 commit、版本、迁移 checksum、candidate archive checksum、`candidate_image_id`、VM 数据边界和恢复验证。
2. `gate/production-result.json`：最终 `status=verified`，且 `stage=production_verified` 或 `production_verified_after_reconciliation`，并包含备份、迁移、切换、双链路和运行镜像证据。
3. Git：本地 `HEAD`、`origin/main` 与 Gate commit 一致，工作区干净。
4. 线上：生产 running image ID 等于签名 candidate image ID，发布后重新采集公网健康；健康 `200` 只作为补充证据。

只从 JSON 投影本模板允许的字段，不复制整个文件。入口退出码 `0` 但缺任一核心证据时，整体状态最多为 `partial`；入口失败后也必须按 committed-state 复核，不能直接假定生产未变化。

## 报告元数据

```text
task_id:
release_id: value | not_applicable
task_type: release | rollback | backup | restore | drill | status | ops-change | plugin-install | plugin-upgrade | plugin-rollback
started_at:
finished_at:
reported_at:
overall_status: success | partial | failed | stopped
state_rechecked_in_this_task: true | false
release_runner_exit: 0 | nonzero | not_applicable | unknown
reconciliation_runner_exit: 0 | nonzero | not_required | unknown
launch_mode: detached | foreground_legacy | not_applicable
runner_identity_recorded: true | false | not_applicable
failed_operation: value | not_applicable
failure_code: value | not_applicable
previous_release_reconciled: true | false | not_required | unknown
candidate_reused: true | false | not_applicable | unknown
signed_gate_status: verified | fail | not_applicable | not_checked
production_result_stage: production_verified | production_verified_after_reconciliation | value | not_applicable | not_checked
production_result_status: verified | failed | recovered | blocked_reconciliation | not_applicable | not_checked
reconciliation_status: not_required | resumed_candidate | coordinated_restore | blocked | not_checked
recovery_verification_status: verified | fail | not_available | blocked | not_applicable | not_checked
```

`production_result_stage` 是最后执行阶段，`production_result_status` 是顶层结论；二者不得互换。正式 reconciliation 继续候选成功时通常是 `stage=production_verified_after_reconciliation,status=verified`；协调恢复旧版本则是 `status=recovered`，并且必须由独立 `verify-recovery-result` 产生 `recovery_verification_status=verified`。原 deploy 非零仍必须保留在 `release_runner_exit`，不能被 reconciliation 的成功退出码覆盖。

## 变更与门禁

已消费发布的后置完成另记录 `finalization_status`、`application_commit`、`helper_commit`、后置 doctor 结果、原证据 checksum 与 VM cleanup 状态。原 `release_runner_exit` 保留非零，独立 finalization 退出码单列。旧 Gate 证明原应用，新 helper 属于独立运维控制收口；不得将它报告为重新构建/发布应用或新的灾备基线晋升。

```text
change_class: ops-readonly-assets | ops-control-assets | plugin-package | frontend-direct | dev-gated | build-chain
vm_gate_required: true | false
vm_gate_status: pass | fail | not_required | not_checked
classification_basis: 最终 diff 的脱敏摘要
migration_class: no-migration | backward-compatible | incompatible
rollback_mode: image-only | coordinated-data-restore | not_applicable
gate_tier: fast | specialized | full
gate_trigger: 脱敏触发原因
estimated_gate_minutes: 0-2 | 5-15 | 20-60
actual_gate_minutes: 实测值 | not_finished | not_applicable
full_gate_status: pass | fail | overdue | not_due | not_required | not_checked
```

`full_gate_status=overdue` 不阻塞普通发布，但必须显式报告；只有恢复算法、备份格式、信任链变化或真实恢复事故修复时，`full` 是硬门禁，未通过不能进入生产。精确审阅的 profile 兼容扩展只要求专项真实隔离恢复；未知关键变化先阻断审阅。预计时间不是 runner timeout。

## 代码与镜像

```text
commit_sha: 完整 40 位 SHA
image_tag: full-SHA tag | not_applicable
candidate_image_id: sha256:... | not_applicable
pre_switch_image_id: sha256:... | not_applicable
older_fallback_image_id: sha256:... | not_available | not_applicable
build_host: 生产节点 | vm | not_applicable
source_worktree: 固定逻辑路径 | not_applicable
build_started_at: value | not_applicable
build_finished_at: value | not_applicable
image_size: value | not_applicable
transfer_sha256: value | not_applicable
source_load_tag_id_equal: pass | fail | not_checked | not_applicable
running_candidate_image_id_equal: pass | fail | not_checked | not_applicable
```

`not_applicable` 仅允许用于经过证明的 `ops-readonly-assets`、`plugin-package` 和不涉及应用镜像的 `ops-control-assets`。其他类别不得用它跳过镜像身份。`plugin-package` 必须改填下一节的包身份，不能同时省略镜像和插件包证据。

## 插件包

`plugin-package` 任务必须填写；其他任务可写 `not_applicable`。多实例状态只报告计数、布尔值和摘要，不列出账号、代理、凭据或原始配置。

```text
plugin_id: value | not_applicable
plugin_source_commit_sha: 完整 40 位 SHA | not_applicable
plugin_previous_version: value | not_installed | not_applicable
plugin_target_version: value | not_applicable
plugin_ui_type: native | iframe | none | mixed | not_applicable
plugin_admin_ui_version: value | not_required | unsupported | not_applicable
plugin_admin_ui_definition_sha256: value | not_applicable
plugin_admin_ui_architecture_consistent: pass | fail | not_checked | not_applicable
package_arches: linux-amd64,linux-arm64 | value | not_applicable
package_sha256: 每个架构的脱敏映射 | not_applicable
runtime_binary_sha256: 每个架构的脱敏映射 | not_applicable
signature_algorithm: ed25519 | not_applicable
signature_key_id: value | not_applicable
signature_status: trusted | rejected | not_checked | not_applicable
host_version: value | not_applicable
host_service_api: value | not_applicable
host_features_status: pass | fail | not_checked | not_applicable
compatibility_status: compatible | incompatible | not_checked | not_applicable
installation_state: disabled | enabled | error | incompatible | not_checked | not_applicable
runtime_health: pass | fail | not_running | not_checked | not_applicable
config_revision_preserved: pass | fail | not_applicable | not_checked
managed_scope_digest: sha256:... | empty | not_applicable | not_checked
managed_scope_count: value | not_applicable | not_checked
multi_instance_expected: value | not_applicable | not_checked
multi_instance_restored: value | not_applicable | not_checked
multi_instance_restore_status: pass | fail | partial | not_applicable | not_checked
upgrade_drain_status: pass | fail | not_applicable | not_checked
automatic_rollback_status: pass | fail | not_required | not_applicable | not_checked
manual_rollback_status: pass | fail | not_required | not_applicable | not_checked
plugin_enabled_before: true | false | not_installed | not_applicable | unknown
plugin_enabled_after: true | false | not_applicable | unknown
real_collection_performed: true | false | not_applicable | unknown
```

## 运维资产

适用时填写：

```text
remote_write_performed: true | false
user_confirmation: pass | not_required | missing
asset_test_status: pass | fail | not_checked
strict_review_status: pass | fail | not_checked
target_asset_checksum_before: value | not_applicable | not_checked
target_asset_checksum_after: value | not_applicable | not_checked
rollback_asset_status: pass | fail | not_applicable | not_checked
affected_service_status: pass | fail | not_applicable | not_checked
readonly_status_check: pass | fail | not_checked
cleanup_mode: dry-run | apply | not_applicable
cleanup_plan_sha256: value | not_applicable
cleanup_image_candidates: value | not_applicable
cleanup_removed_images: value | not_applicable
cleanup_migration_evidence_containers: value | not_applicable
cleanup_build_cache_policy: value | not_applicable
cleanup_root_free_delta_bytes: value | not_applicable
cleanup_containerd_free_delta_bytes: value | not_applicable
```

清理报告中的 image candidate size 是共享层可能重复计数的逻辑观察值，不作为释放承诺；释放结果只使用同一文件系统清理前后的 `df` 差值。migration 证据容器必须明确报告为 retained。

## VM 验证

适用时填写：

```text
dev_database_boundary: pass | fail | not_checked
dev_redis_boundary: pass | fail | not_checked
data_dev_mount: pass | fail | not_checked
production_address_absent: pass | fail | not_checked
dev_db_dump_id:
dev_db_dump_sha256:
old_dev_image_id:
vm_free_before_bytes:
vm_free_after_bytes:
vm_peak_required_bytes:
vm_capacity_plan_status: pass | fail | not_checked
vm_expansion_status: not_required | required | completed | failed | not_checked
vm_filesystem_status: pass | fail | not_checked
vm_docker_root_status: pass | fail | not_checked
vm_containerd_root_status: pass | fail | not_checked
vm_tmp_status: pass | fail | not_checked
migration_checksum_status: pass | fail | not_checked
migration_data_plan_sha256:
migration_preflight_status: pass | fail | not_checked
migration_postflight_status: pass | fail | not_checked
migration_affected_rows:
migration_unproven_rows:
migration_conflict_rows:
migration_unexpected_rows:
migration_semantic_invariants_status: pass | fail | not_checked
container_health: pass | fail | not_checked
auth_status: pass | fail | not_checked
changed_endpoint_status: pass | fail | not_checked
background_job_status: pass | fail | not_checked
log_gate_status: pass | fail | not_checked
signer_identity_status: pass | fail | not_checked
repo_trust_key_sha256:
vm_signer_public_key_sha256:
生产节点_trust_key_sha256:
vm_validator_sha256:
gate_signer_binding_status: pass | fail | not_checked
```

禁止填写数据库值、DSN、token、密码或完整日志。

## 生产备份与恢复点

适用时填写：

```text
backup_kind: daily | release-recovery-point | version-baseline
gate_started_at:
artifact_filename:
artifact_size:
artifact_mtime_local:
artifact_mtime_remote:
local_remote_sha256_equal: pass | fail | not_checked
remote_free_space:
healthchecks: configured | external alerting incomplete | unknown
writes_frozen: true | false | not_applicable | unknown
no_restart_path_proven: true | false | not_applicable | unknown
local_restore_point_ready: true | false | not_applicable | not_checked
plaintext_restore_material_destroyed: pass | fail | not_applicable | not_checked
```

## 生产切换与验收

```text
compose_backup_path: value | not_applicable
compose_backup_sha256: value | not_applicable
compose_base_sha256:
compose_override_status: present | absent | ambiguous | not_applicable
compose_absence_marker_status: pass | fail | not_applicable | not_checked
compose_file_selection_status: pass | fail | not_applicable | not_checked
rendered_compose_sha256:
rendered_compose_image_id:
compose_restore_contract_status: pass | fail | not_applicable | not_checked
running_image_after_switch: value | not_applicable
application_health: pass | fail | not_checked
生产节点_direct_health: pass | fail | not_checked
中继节点_health: pass | fail | not_checked
auth: pass | fail | not_checked
streaming: pass | fail | not_checked
underscore_headers: pass | fail | not_checked
real_client_ip_direct: pass | fail | not_checked
real_client_ip_proxy_v2: pass | fail | not_checked
two_mib_request: pass | fail | not_checked
startup_log_gate: pass | fail | not_checked
frontend_browser_smoke: pass | fail | not_required | not_checked
failure_stage: value | none
migration_committed: true | false | unknown | not_applicable
recovery_branch: resume-old | coordinated-data-restore | blocked_reconciliation | not_applicable
active_claim_final_state: consumed | recovered | active | absent | not_applicable | not_checked
recovery_helper_bundle_sha256: 小写 64 位 SHA-256 | not_applicable | not_checked
recovery_checkpoint_status: complete | partial | inconsistent | not_applicable | not_checked
recovery_last_checkpoint: postgres_restored | redis_restored | compose_restored | app_healthy | nginx_restored | backup_units_restored | claim_reconciled | state_cleanup | not_applicable | not_checked
```

如果 direct 通过但 中继节点 未通过，整体不能写 `success`。

## 业务语义验收

```text
release_pipeline_status: verified | partial | failed | not_applicable | not_checked
business_invariants_status: pass | fail | not_required | not_checked
business_assertion_scope: 本次选择的 1 至 3 条脱敏不变量摘要
pre_public_business_invariants_status: pass | fail | not_required | not_checked
post_public_business_invariants_status: pass | fail | not_required | not_checked
post_public_new_writes_reconciled: pass | fail | not_applicable | not_checked
migration_semantic_status: pass | fail | not_required | not_checked
scheduler_semantic_status: pass | fail | not_required | not_checked
latest_sync_status: pending | running | succeeded | partial | failed | not_required | not_checked
latest_sync_success_count: value | not_applicable | not_checked
latest_sync_partial_count: value | not_applicable | not_checked
latest_sync_failed_count: value | not_applicable | not_checked
post_deploy_doctor_status: pass | fail | not_required | not_checked
```

`release_pipeline_status=verified` 只表示签名 Gate 和生产流水线通过；只有本次适用的流量恢复前后业务断言都通过，才能写 `business_invariants_status=pass`。恢复流量后断言失败时，必须记录新增写入是否已核对，不能直接报告已回滚。同步字段读取发布后的最新批次，不使用历史时间窗累计值替代。报告只写断言摘要和计数，不写原始 SQL、Redis 内容、账号名或上游响应。

## 版本基线

日常发布填写 `baseline_status=not_required` 和 `baseline_blocker=not_applicable`。发布结果按生产验真、适用业务抽验和正常清理判定，未执行独立演练不计为发布失败或 `partial`。

原始 `release-report.json` 中自动生成的 `postrelease_dr_baseline_unproven` 保留原字节。该标签仅表示原报告未取得基线证明，不列入日常发布待办，不触发演练，不使发布变为 `partial`。

另行明确授权的演练使用下列字段。既有或已启动的演练单列实际状态，保留原始证据和 candidate。

```text
baseline_candidate:
baseline_candidate_sha256:
recovery_point_reference:
baseline_blocker: none | candidate_creation_failed | candidate_upload_failed | candidate_missing | restore_identity_unavailable | restore_helper_unavailable | checksum_mismatch | image_load_failed | config_restore_failed | postgres_restore_failed | redis_restore_failed | counts_and_migrations_failed | temporary_material_cleanup_failed | evidence_invalid | promotion_failed | not_applicable | not_checked
image_load_id_check: pass | fail | not_checked
config_manifest_check: pass | fail | not_checked
postgres_restore: pass | fail | not_checked
redis_restore: pass | fail | not_checked
counts_and_migrations: pass | fail | not_checked
temporary_material_destroyed: pass | fail | not_checked
verified_pointer_promoted: pass | fail | not_checked
baseline_status: verified | partial | not_required | not_checked
```

独立演练中，创建、上传、实际恢复、验证或晋升失败时，记录演练自身的 `partial` 及实际阻塞。原子晋升完成前保留旧 `verified` 指针。演练结果单独报告。

`baseline_blocker` 使用上述脱敏枚举，省略远端错误原文、路径、命令、secret 和自由文本。`baseline_status=verified` 时填写 `none`。`baseline_status=partial` 时填写实际阻断对应的枚举。

## RPO、RTO 与遗留项

```text
target_rpo: 已确认数值 | not_defined
measured_rpo: 实测数值 | not_measured
target_rto: 已确认数值 | not_defined
measured_rto: 实测数值 | not_measured
drill_id:
last_full_drill_at: ISO-8601 with timezone | not_available
next_full_drill_due_at: ISO-8601 with timezone | not_defined
retention_policy_verified: pass | fail | unknown
capacity_risk: none | degraded | unknown
open_items:
```

不能把“每日备份”自动写成 24 小时 RPO，不能把估算恢复时间写成 measured RTO。

## 脱敏声明

报告不得包含：`.ssh.local`、密码、私钥、token、Healthchecks URL、`.env`、数据库 DSN、Redis 密码、响应 token、完整环境、展开后的 Compose、解密后的配置或数据值。
