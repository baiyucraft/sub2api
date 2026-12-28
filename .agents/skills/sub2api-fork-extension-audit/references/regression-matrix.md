# Fork 扩展最低回归矩阵

| 扩展域 | 最低回归要求 |
| --- | --- |
| 单进程与双槽激活 | 普通及受管启动拒绝继承 worker，不宣告热更新能力。分别验证 GET、HEAD 健康与受管排空、终止停机、激活中途终止、后台晚启、图片 202 后挂起、缓存关闭并发写入及额度最终收尾。 |
| 8K 图片和账号路由 | 核 profile 300 的 328、329 字节与连续续办，隔离 PostgreSQL 验证 image、token、mixed、视频例外及非法尺寸。覆盖零价和缺档、未知上游成本、费率快照、原组订阅、Interactions 与 System One 的单次渠道映射和失败转发结算、受管模型清空及批量门禁。 |
| 生产归档与灾备中转清理 | 标准 `cleanup-production` 默认扫描各发布状态的候选包、新旧演练镜像导出和加密归档。已收口恢复包须先通过签名 Gate 和原清单校验，再写凭据；终态验真继续核对凭据及其余证据。保护未收口恢复、无可校验副本的密文、挂载和进程引用。覆盖双锁、计划漂移及 dry-run 零删除。见 `test_production_capture_clean.py`、`test_production_space_clean.py`、`test_errexit_family_guards.py`、`test_observation_shell_failures.py`。 |
| 上游配置与管理 | provider 同步、缺失 Key 对账、派生账号绑定、账号编辑白名单、两个一级菜单、局部运行态刷新；合并时若 upstream/main 变更账号管理/编辑，必须同步对比上游管理后端、编辑 modal、白名单、payload 与回归测试 |
| 上游 Key 平台冲突与本地账号状态 | 自动平台冲突保留 `accounts.status` 和 `schedulable`，但在普通选号、分组调度、scheduler cache 资格及直接 SQL 容量统计中阻止该 Key 的账号；partial/unresolved 检测继续拦截，权威匹配后解除门禁；不会自动恢复管理员手动禁用账号。`TestApplySyncSnapshotAutoConflictPreservesAccountStatusAndBlocksScheduling` 覆盖冲突、恢复、手动禁用保护和容量 SQL |
| Sub2API 停用 Key | `sub2api_upstream_disabled_keys_test.go`：active、inactive/disabled 大小写与空白、缺失/空 status、expired/quota_exhausted/其他状态兼容；原始分页校验后再过滤、全停用完整空快照、停用的掩码/无倍率/未知平台记录不触发回填或探测；停用复用缺失生命周期，宽限期不立即暂停，失败/不完整同步不推进删除；`upstream_key_reconcile_integration_test.go`：连续缺失至少 3 次且满 30 分钟边界、停用与真正缺失共用计数、同 ID 恢复、手动暂停/删除、混合所有权、平台冲突与事务回滚；其他 provider 不变 |
| LCodex 退场与历史安全兼容 | `upstream_config_test.go`：新建/更新显式 `lcodex` 返回 `UPSTREAM_PROVIDER_REMOVED`、旧配置读取不改 provider、旧 `lcodex_login_password` 保存时清理、Sub2API/NewAPI 正常行为保留；`upstream_config_handler_redaction_test.go`：旧 `lcodex_login_password` 脱敏与图片快照隐藏；`upstream_auth_session_test.go` 的 `TestUpstreamAuthFingerprintRetiredProviderRemovalPreservesActiveSessions`：保留旧认证指纹材料遗留字段，仅用于内部摘要兼容，Sub2API/NewAPI 现有持久会话不因退场整体失效；`openai_image_request_policy_test.go` 的 `TestOpenAIImagePolicyRetiredLCodexSnapshotFallback`：旧 negative/stale negative 原始快照回退、`DeriveUpstreamKeyImagePricingForAccount` 仅旧 provider 的只读仓储 hydration、Sub2API 混合快照优先、nil 参数；`upstream_key_image_pricing_test.go`：Sub2API 定价回归；前端无专用入口/充值规则；历史 migration/profile/checksum 与发布断言不改写、不批量清理历史数据 |
| 上游派生账号生命周期 | 仅完整同步推进缺失计数；sync_managed 连续缺失 3 次且至少 30 分钟后与 Key 同事务软归档；manual 永不自动归档；仅 `sync_managed+key_missing` 恢复同 ID 并保留分组、定时计划和历史；定时计划过滤 deleted_at；归档/恢复清理账号缓存、Redis、共享并发和健康 Registry；真实 PostgreSQL 验证 NULL-rate 历史绑定暂停/归档与健康 Key 同步、旧 241 回滚复现、同绑定计费字段保留、归档夹带启用/身份或 source 变更拒绝、未知率恢复回滚与有效零率恢复 |
| 上游模型能力同步 | 仅 sync_managed 自动写白名单；NewAPI 有效 `model_limits` 优先于 live `/models`；无效/空结果保留最近成功映射；30m freshness 跳过重复请求，30m–24h 继续执行旧白名单，超过 24h 放行其他能力回退；成功更新触发 scheduler outbox/快照失效；并发 4、单账号 15s；状态与错误不得泄露 URL、凭据、响应体或原始错误 |
| 全局模型别名同步 | 设置 API 兼容缺省字段并校验对象/字符串/空白；保存只写 `upstream_model_alias_rules` 不触发同步；sync_managed 下一次同步按真实模型生成 identity/alias 并保存 `auto_mapping`；manual 账号不受影响；手工映射目标消失清理、源消失但目标存在保留；失败保留旧映射和快照；成功触发 scheduler outbox/账号快照失效 |
| NewAPI 兼容 | 旧 `data.id + Cookie`、新 `data.user.id + access_token`、数字/空 code、Bearer 与 `New-Api-User`、三种认证模式；过期 JWT 优先同会话 refresh，Origin/SID 且不带旧 Bearer；路径受限 Cookie 的属性、轮转、删除与 JSON 重启恢复；跨源重定向、身份/SID 变化与过期刷新结果拒绝；transport/403/409/5xx 不追加登录，401/旧无 Cookie/404 等有限回退；AUTH 白名单与 HTTP 状态记录，业务 409 不进入认证冲突冷却 |
| 认证持久化时序 | login/refresh 成功、业务失败仍保存新密文；checkpoint 保存失败不发业务；失败记账不覆盖刚发布的 secret；成功业务再次序列化 Cookie 轮转；NewAPI 过期句柄保留 refresh 材料、失败不清零异常，恢复动作不重复；Sub2API 原计数与恢复预算保持；脱敏 API/日志不泄露 Token/Cookie |
| 同步错误归因 | persist/account_apply 错误先按真实落库阶段归类，文本包含 key/group/token 不覆盖为分页、分组或认证失败；SQLSTATE 23 类约束拒绝不标记可重试，连接及事务冲突保持可重试；结构化上游 HTTP/AUTH 错误继续按真实端点和状态码分类 |
| 自适应上游调度 | 在隔离 Redis 上执行健康窗、同源独立 Key、半开租约、代次和并发竞争测试，在隔离 PostgreSQL 上验证迁移 327、分组策略与 outbox 同事务回滚。回放旧版与高级入口的联合保护、过载、倍率和关闭回退。核对同池最后一槽复用、跨账号结算顺序及代次、单维度关闭、Claude Code 降级组与映射模型。回归权限、全局设置、分组继承、账号与上游的并发起点、静态投影及双语交互。参见模块指南 18。 |
| OpenAI 调度评分快照 | 验证 OAuth 省略、清空、显式 0 和 1、冷读与保存后缓存一致。核对分组星标免倍率贡献、普通正负贡献、基础及粘性总分。验证 7 日原始余量、5 小时折减、零权重、过期与重置的 API 和双语展示。 |
| 共享并发 | 同上游多 Key 共享 slot/lease/queue/load，不同上游隔离，优先级来源解析，降低上限不终止已有请求 |
| 容量故障转移 | 普通 OpenAI 等待队列满按共享并发目标换号；上游绑定账号 429 在同号重试耗尽后按账号换号；共享运行时开关/独立预算/可配置耗尽状态；设置关闭保留上游 429；流式与 WebSocket 不拼接跨账号语义输出；Ops 保留真实 upstream_status=429 |
| LoadFactor | 普通账号硬并发使用 Concurrency，调度容量使用 LoadFactor 或回退；上游账号忽略派生账号字段；Priority/倍率同步不改 LoadFactor |
| 请求级分组映射 | 旧规则默认本地响应；首条命中；消息精确匹配裁剪首尾空白并重放请求体；身份认证后先映射，再按目标分组重新校验启用、用户权限和路由准入；模型准入、调度、TTFT 使用目标分组，但用户计费模型、倍率、余额/订阅归属、扣费与流水保留映射前分组；API Key 永久绑定和 billing 元信息不变；失败不回落原分组 |
| 请求级模型映射 | JSON Responses/Chat/Messages 以客户端 A 命中首条规则，目标分组对白名单与 A 定价先准入，随后 A→B→渠道 C→账号；可单独改模型或组合改组；用户计费与配额计量始终按映射前模型 A 和映射前分组倍率，审计保留转发链；重复/大小写变体模型键拒绝；WS 首 turn 可改组，首帧后复核目标组路由准入，再向上游请求，计费快照仍使用原分组，后续只能改模型、跨组拒绝；旧规则、本地响应和命中计数不回归 |
| TTFT Guard | 仅带实际 group_id 分组上下文的真实业务可见首 Token 采样；状态按 group_id + account_id + canonical model 隔离；OpenAI/Composite 分组支持 inherit/enabled/disabled；策略写入与 group_changed outbox 原子化且幂等更新不发事件；各实例消费 group_changed 后清 policy cache 与该分组本地运行态；策略缓存失效期间的旧 DB 读取不得重新回填；全局设置通过 fork Redis 通道广播，远端刷新成功后只清配置变化的 inherit/global 状态，刷新失败和自定义策略均保留；无分组后台账号测试、健康探针和其他主动探针不采样、不进入分组 Guard；degradation 携带分组名、策略来源、三类触发原因和恢复倒计时；`openai_ttft_guard_quality_revalidation_test.go` 验证原始样本过期后仍保留当前身份/策略待复核标记、正常历史自然过期、Key/策略切换隔离和只读不恢复。`NeedsRevalidation` 仅为内部投影，接口仍为原三态；无坏证据不足不独立触发迁移或放宽试用资格；旧会话已有低缓存迁移坏证据后可作为普通合格目标，TTFT单独迁移仍需原改善证据，配置失配及读取不可用不冒充冷启动 |
| OpenAI 合格候选统一调度 | `protection_qualified_pool_test.go` 定向覆盖cache/TTFT均无保护或待复核标记的normal与真正unknown合并主池，取消主池5pp缓存率档与TTFT延迟细分，原preferred/Priority/倍率/高级调度统一选择；无低缓存触发时，低Priority且实际倍率更低的同模型合格目标接管活跃普通软绑定，同Priority不切。`protection_cache_migration_pool_test.go`穿过实际选号覆盖坏源.07/P7、缺样本.08/P8、已知好.20/P20：低缓存已触发后普通合格候选同池，缺样本不受旧源价格或目标5pp门槛限制；仅有冷目标也能迁移，无坏触发保持原软绑定；普通/高级与sticky加权、两种保护顺序，容量选择复用原有界搜索：高级调度可取同池其他目标，普通调度仅得WaitPlan时可回合法源，不把同池已知目标另建后备或重复尝试；保护/待复核/不可用、利润、模型/协议、刷新Key、驻留及硬绑定隔离，读取与自然试用不增加，终端发送前不提交。覆盖cache_first/ttft_first、较高缓存率/较低延迟不压过主池优先级、任一维保护/待复核不能借另一维unknown进入主池、利润/容量边界、新鲜保护视图及刷新后Key/模型/协议/Priority/实际倍率复核、`TestProtectionQualifiedPoolColdTargetSharesOrdinaryPoolWithProvenTarget`核对normal/cold同池与原有界容量搜索，保留非普通主池的原受保护改善后备、候选不重复、目标失败不改绑定及终检后提交。`protection_cold_candidate_order_test.go`、`protection_cold_candidate_integration_test.go`继续核对冷启动分类、候选唯一性、unknown不能充当已证实更好迁移证据和原试用名额；原保护/待复核后备及试用例外保持，不新增SQL、历史扫描、请求或刷新。Go锁定工具链执行相关定向测试，完整测试集留部署前，测试成绩单独记录，不以合同描述冒充通过或部署 |
| OpenAI 普通软会话偏好与空闲到期 | 核心 `session_affinity_test.go` 覆盖原生默认/自定义TTL、恰好到期、读取与PlanTrial不写、重选失败不复活旧号、旧代次迟到完成、同时间戳并发、CaptureOnly、重启及事务回滚；service `protection_session_affinity_integration_test.go` 的 `TestProtectionIdleAffinity*` 保留实际调度、过期撤软优先、容量/利润/快照/预算降级、missing或unresolved previous、跨组及硬owner隔离。`protection_qualified_pool_test.go` 增补活跃未过期绑定可被严格更低Priority且实际倍率更低的保护合格同模型账号接管，同Priority不切、驻留期保持、目标满载/利润拒绝/身份变化不提前提交。硬previous、固定重试、guardian、现有WS与在途原义不变；逻辑身份和自然试用历史保留，新绑定仅真实容量与最终发送准入通过后提交。复用gateway.openai_ws.sticky_session_ttl_seconds默认3600秒，无新配置/API/SQL迁移/数据库往返/轮询；旧JSON及绑定代次兼容继续由 `upstream_cache_guard_json_compatibility_test.go` 覆盖，writer/consumer协调切换，不混版本丢字段。Go1.27.3定向回归，完整测试集部署前，成绩另行记录，本地不表示部署 |
| 会话路由 owner 写栅栏 | `backend/internal/upstreamcacheguard/session_route_fence_test.go` 定向覆盖源旧请求先发、迁移目标后发先完成、源迟到完成后owner仍为目标且驻留不重置；Session的RouteGeneration/AcceptedRouteKey由Admit只推进写栅栏并由Admission冻结，只有当前accepted route及代次的真实成功且已知用量完成才确认OwnerRouteGeneration并更新owner/驻留。pending SessionRead只Known=true、Preferred=0且无驻留资格；AdmitExisting拒绝pending后沿既有降级，不追加SQL。定向覆盖终态callback失败仍由原生Redis sticky读原号，成功后首完成前读已提交新号但不虚构owner；`upstream_cache_guard_json_compatibility_test.go`核对三字段JSON roundtrip与旧JSON缺省。回归包含同时间戳、乱序/重复、重启/回滚及合法回源；旧完成继续更新真实暖事实与账号统计，CaptureOnly不能创建路由决定。此栅栏独立于idle AffinityGeneration，不清cohort、试用份额或暖事实，无新增SQL/迁移；writer/consumer协调切换，禁止旧binary丢字段混写。测试成绩单独记录，本地合同不代表已通过或部署 |
| 普通缓存恢复与 TTFT 摘要 | `ordinary_recovery_test.go` 固定时钟验证严格N/3会话/双rate/10分钟新完成、5分钟窗连续验证、逐批准确失格边界、跨组去重、迟到/重复/同timestamp/回拨/重启/gap/规则及密钥代次；原trial golden不改。配置发布与COMMIT交错不得混代；service `upstream_cache_guard_ordinary_test.go` 覆盖HMAC身份隔离、持久代次、只读API及时间正文变化；repository `upstream_cache_guard_ordinary_recovery_test.go` 与隔离 `cacheguardpg` 的 `upstream_cache_guard_ordinary_pg_test.go` 核对SQL-Go统计差分、账号gap、并发幂等/重启/事务回滚及同范围SQL对比。前端 `upstreamTTFTSummary.spec.ts`、`UpstreamProtectionStatus.spec.ts` 覆盖两正常一不足、保护优先、待复核、不可用/关闭/平台范围/旧响应、跨组模型去重和双恢复详情；无新请求或TTFT算法变化。无SQL/profile变更，未来相关writer/consumer协调切换，旧binary丢JSON进度不得混跑 |
| 上游账号级缓存保护 | `account_scope/window/snapshot`、`session_low_window_test.go`、service `upstream_cache_guard_scheduling_test.go` 与 `openai_protection_order_test.go` 回归：旧会话连续两低或足量有效暖事实的Token加权窗口低于可配置迁移率后触发迁移；当前Key/实际模型/协议/质量代次及窗口隔离。旧低缓存迁移保留源保护、真实低率证据、源样本足量、新鲜视图及驻留边界；触发后同实际模型/协议、新鲜且双保护普通合格的正常与真正缺样本目标同池择优，无需目标更便宜、足量或先有5pp已知目标。受保护改善后备仍须足量且至少改善5pp，TTFT单独触发的迁移不放宽；驻留、5秒/30秒、容量与sticky失败回退保持。OpenAI利润/原硬约束先于保护资格，合格主池内由原调度统一选择，普通软绑定成本择优另要求严格更低Priority且实际倍率更低，不改变原trial名额、失败或成功恢复。`protection_qualified_pool_test.go`与`protection_cross_priority_integration_test.go`覆盖真实入口的高级开关/sticky加权/可移动previous/利润预筛与终检/跨池容量失败回源/读取及占槽计数；`protection_joint_oracle_test.go`使用`TestJointProtectionMatchesQualifiedPoolV4Contract`，独立按有限fixture资格构造主池后直接调用原生scheduler作为参照，仅覆盖变更选号/绑定/容量字段，trial/配额及其他未变字段沿用冻结资产，历史golden不重生成。TopK、预算、WaitPlan原义保持。`session_low_window_test.go`继续覆盖有效trial足量低率立即失败；settings/API覆盖recovery_min_sessions默认3/范围1-100及动态要求会话数。账号PG、API/ETag保留账号/当前Key跨组Token汇总、未选组普通事实、共享cohort、去重/Key轮换/旧JSON/不可用/管理只读等回归；profile269/迁移297及祖先SQL/checksum合同不变，无新增迁移/profile。窗口SQL冻结差分、集合聚合、后台预算与取消、策略代次、pending与部分不可用回归保留；Go1.27.3和显式隔离cacheguardpg按实际变更执行，完整测试集部署前，本地不代表VM Gate/生产验收 |
| 缓存快照活跃会话刷新 | `upstream_cache_guard_active_runtime_pg_test.go` 对照冻结 `testdata/upstream_cache_guard_active_runtime_legacy.sql`，覆盖空/大驻留集、近窗未驻留与同版/异版、历史驻留版本变化、恰好时间边界、group、排序与返回上限；仅隔离 `cacheguardpg` 运行，单SQL/原30分钟驻留与冷加载保持。`refresh_runtime_recovery_test.go` 覆盖runtime超时不续LoadedAt/不清旧gap、完成已处理后稳定轮恢复、5/30秒及完成版本交错的账号隔离。repository/service `upstream_cache_guard_runtime_metrics_test.go` 核对query/read计时、数值型驻留数/行数/字节数和既有节流日志脱敏；无会话Key/SQL/正文。原3秒总预算、1秒节拍、原子最终确认及采样/保护/恢复门槛不变，不新增迁移或请求。原始性能对照放.tmp，隔离结果不冒充API混合负载、VM Gate或生产恢复 |
| Profile 269 恢复敏感分类 | 固定生产 BASE `c4d857235cecdc3458c21b5eec9411f1fd115674` → TARGET `f14ca8f65e3526370bf24a2fa0bca3ec490448ab`，35 条 profile 接线、2 条 downtime postflight、4 条独立 finalization/doctor（含 `doctor.py`，不含 `supervisor.py`）分别精确匹配旧/新同路径 blob/mode；历史 268 不改。覆盖 41 条正例、40/41/额外敏感路径、BASE/blob/mode/删除/跨路径漂移拒绝和显式 full 不绕过；postflight 时序/失败、preserve-running VM 同 boot/owner/活体/doctor/重试单独回归；分类命中仍需当前 helper 的 specialized 真 PostgreSQL/Redis/Compose 隔离恢复、旧镜像兼容及正式签名 Gate，不以登记或本地测试代表上线 |
| Codex STATE PR 历史与隐私 | 保留 PR #7315 head/merge 与 PR #7338 head/fork merge 的父历史和作者署名；内置采集、注票、专用 API 和表单退场；旧 accounts.extra 私有字段普通编辑保留、新建/导入剥离、列表/导出/审计脱敏；不迁移旧配置或票据、不批量删除历史数据 |
| 通用插件运行时 v2 | API1 兼容，API2 能力缺失启用前拒绝；配置/代次/受管范围原子保存；AdmitBatch 覆盖普通、粘性和回退，Forward 前权威复核实际模型；未受管流量不依赖插件在线；主动停用放行，崩溃/重启/升级 strict；请求级拒绝不耗上游重试预算、不全账号停调；OAuth/Setup Token 目录脱敏；加密状态 CAS、租约 fencing、旧持有者拒写；签名升级、跨实例排空与失败回滚；动作幂等，Health/目录/校验不采集 |
| 插件原生管理页 Manifest v2 | v1 `ui.entrypoint` 继续走 sandbox iframe/Bridge；v2 `native/iframe/none` 合法组合、能力协商和缺字段拒绝；native definition 必须位于 `ui/`、进入签名哈希并通过体积/深度/节点/文本/图标/绑定/动作校验；禁止脚本、HTML、远程资源、自由表达式和越权数据源；按 pluginKey 深链接、侧栏高亮、停用态、错误态、草稿离开提醒、2～60 秒轮询暂停、Action 幂等和宿主秘密弹窗；升级/卸载按 installation ID + binary SHA 失效缓存；原生渲染器懒加载且不改变插件列表首屏依赖 |
| Codex STATE 独立插件 | baiyu.codex-state 0.1.0 独立模块和双架构包；Astra/Sol/Terra 按账号、实际出站模型、revision、ChatGPT identity 隔离；Pro 10 块/Team 12 块严格 envelope、内部签发时间、TTL 一小时、未来/尾段各 30 秒；active/ready、两次连续异常、迟到响应保护、续期失败保留 active；客户端 STATE 优先、跨账号先剥离；完整成功响应才记账、客户端取消不丢完成事件；八次采集与五分钟冷却；HTTP/WS bridge 覆盖，原生 WS 新受管模型要求重连；默认关闭，不改业务代理/并发/计费、不重放请求 |
| 插件包安装与独立发布 | 首次安装先证明插件 ID 不存在，再走 /plugins/upload 并保持 disabled；JWT 管理会话仍需 step-up，自动发布器的管理员 API Key 只允许 upload/upgrade/delete 包生命周期，配置、秘密、启停、动作和测试仍需 step-up；既有同 ID 包必须走 trusted compatible /:id/upgrade，不得用 upload 或先停用绕过 maintenance/strict；旧包移除当前 config_secrets 或无法读取新状态时停止普通回退；PostgreSQL artifact/installation 为跨实例权威、本地 data_dir 按需复验恢复；仅插件目录和当前宿主已支持的声明式页面定义变化不生成宿主镜像/profile，Manifest parser/schema、Admin UI API、宿主路由/渲染器、安全校验、Host API、migration 或部署配置变化走完整应用发布；正式包双架构、SHA256、Ed25519 受信签名，且两架构 Admin UI 定义语义一致；安装、秘密、启用、动作和真实采集分别授权；逐实例核验版本、binary SHA、Health、受管范围及失败回滚 |
| Codex STATE 参考负向边界 | ccodex-sleep-state 26b22196 为 #7338 原参考点、b18fabf9 为 2026-09-19 fork 审查点；仅作 GPL-3.0 设计参考且不得复制源码或依赖；不得引入其本地 Codex 配置接管、CCS/profile/Web 面板、订阅/代理节点池、纯内存 STATE、响应正文拦截、on_demand/standby 用户策略、本地 relay、原生上游 WS、账号暂停恢复或配置恢复行为 |
| OpenAI OAuth 代理组 | 参考 Go1c/sub2api PR #423、按 fork 版本独立适配；单代理/代理组互斥，OAuth/Setup Token 类型限制，空组/Redis 故障 fail-closed；会话稳定绑定、绑定代理满载不改绑、失效后重绑；账号总闸加 account+proxy 每代理槽；全部成员满进入现有容量换号；列表只返回脱敏摘要与每代理并发标签；HTTP/SSE/JSON/compact/Chat/Messages/Embeddings/Images/Alpha Search/quota/OAuth/WS 握手出口一致 |
| 代理组后台出口与物理代理熔断 | OAuth 刷新、配额、刷新后的隐私设置均解析组内真实出口，组出口不可用时不直连；流式连接熔断只记录已选中成员的真实代理 ID，不把账号保存的统一绑定 ID 当作物理代理；覆盖隐私出口和熔断键回归测试 |
| 管理代理混合目录与统一绑定 | 统一合同要求既有 `/admin/proxies`、`/admin/proxies/all` 默认返回真实代理和代理组绑定行；二者均使用正数绑定 ID，`binding_type=proxy|proxy_ip_group` 是唯一类型依据；代理组摘要可带管理用 `proxy_ip_group_id`，但账号只持久化 `proxy_bindings.id`；旧负数 `proxy_id` 与旧 `proxy_ip_group_id` 只在请求归一化阶段兼容，`proxy_id=0` 清空；绑定 ID 由真实代理和代理组共享的持久序列分配且永不复用；绑定行不得进入真实代理操作；迁移 `284_unified_proxy_bindings.sql` 已登记到保留 profile 257，原始 SHA-256 已入 catalog；回填 group accounts 前必须先移除旧 proxy_id FK 与互斥 CHECK，发布前验证 |
| 账号级 STATE 与代理组 | STATE 所有权固定为 account_id + outbound_model + revision + ChatGPT identity，不包含代理 ID/URL/组成员；动态代理采集后依次使用组内可用代表复验，任一成功发布账号级 active/ready；更换代理或成员不失效，ChatGPT 身份变化必须失效；组无可用出口时 strict 阻断，不创建每代理票据槽 |
| 导入复制代理协议残留 | `account-import-copy-proxies` 为 deprecated/protocol-reject-only；管理端不再提供复制入口，非空 `copy_proxy_ids` 固定返回 `COPY_PROXY_IMPORT_DEPRECATED`；新导入每源账号只创建一条并可统一绑定代理组；旧共享指纹字段不再参与身份派生，历史副本不自动合并、停用或删除 |
| 健康探针 | OpenAI Responses、Anthropic Claude Code profile、Gemini 原生流；首文本、终止事件、challenge、截断流、超时和非 2xx 分类；`usage_health_completion_test.go`、`gateway_compat_stream_usage_test.go` 验证部分用量继续计费但失败/断流/未完成终态不推进健康成功；`openai_http_health_completion_test.go`、`antigravity_health_completion_test.go`、`gemini_nonstream_health_completion_test.go` 覆盖 HTTP 原生/透传、协议转换及流聚合为 JSON 的真实终态与交付事实，本地 countTokens 不授予上游成功；`openai_cc_fallback_health_completion_test.go` 验证 Chat→Messages/Responses 缺终态、失败终态后 DONE、读取错误、客户端写失败均保留计费用量且不能推进健康，正常完成不依赖缓存字段；完整成功不依赖缓存字段，完成后取消不追溯撤销 |
| Probe Guard | 默认 401/403、429/529、5xx、其他 4xx 规则；自定义错误码追加；阈值暂停、成功恢复、人工恢复与业务隔离；`upstream_health_recovery_isolation_test.go` 验证挂起/恢复中失败保留隔离并重置恢复序列、默认容量信号不解除隔离、业务阈值接管来源与显式解除边界 |
| 健康趋势 | 列表 24 点、35 天保留、6h/24h/7d/30d 聚合、P50/P95、断点、Tooltip、中英文和暗色模式 |
| 账号页运行态与渲染 | 普通账号页与上游管理页的隐藏列、排序、自动刷新配置、ETag、请求 generation 和静默窗口完全隔离；切换 scope 后旧响应不得覆盖；健康历史单 Tooltip；TTFT 全页单 ticker；DataTable 测量使用可取消的 rAF 合并 |
| 账号列表分组展示顺序 | `AccountsView.lite.spec.ts` 与 `AccountGroupsCell.spec.ts`：分组列按分组 `sort_order`、ID 升序展示，绑定顺序和排序值相同场景稳定；优先池星标按原分组 ID 保留；不得改写 `group_ids`、`preferred_group_ids`、`account_groups.priority`、保存或调度行为 |
| 成本与归因 | 倍率/Priority 独立、原始倍率不公开、余额与价格快照、usage/batch-image 归因不随后续解绑变化 |
| 账号成本缓存时长明细 | `gateway_account_stats_cache_ttl_test.go` 的 `TestGatewayServiceRecordUsage_AccountStatsPreservesCacheTTLBreakdown` 从 `RecordUsage` 入口覆盖模型默认价格/自定义账号统计规则与纯1h、混合5m/1h、纯5m、仅聚合和强制1h覆盖；核对成本时长价格、用户扣费不变与账号倍率快照。`TestGatewayServiceRecordUsage_AccountStatsOneHourCacheCost` 固定不同销售/账号倍率下的一小时写入费用。关联 `account_stats_pricing_test.go`、`billing_service_test.go` 回归价卡优先级及缺失明细5m回退；历史成本不回写，无新增迁移/profile。本地结果不代表VM Gate或上线 |
| Channel Monitor V2 | managed Key 生命周期、倍率趋势、分组权限、隐私默认值、错误分类和缓存/rollup |
| 渠道监控 V1 SSE 探针 | OpenAI Responses 等流式探针允许超过旧 64 KiB 的完整事件；单次有界读取 1 MiB，超限报明确容量错误而非 JSON EOF；损坏 JSON 与未完成流仍分别报错，TTFT、challenge、重试和非流式 64 KiB 上限不回归 |
| 渠道监控 SSE 兼容与超时落库 | `channel_monitor_sse_test.go`、`channel_monitor_persistence_test.go`、`channel_monitor_retry_test.go`：标准多行/连续对象/独立DONE、字符串DONE与相同delta、帧原子提交、终止后坏尾部/协议错误/新文本拒绝、TTFT保留与1MiB边界；子deadline过期父任务活仍写失败历史，父预取消/写库中取消/历史后取消、history失败不MarkChecked、MarkChecked失败保留历史、manual取消和共用5秒预算；全部使用离线fixture与尊重ctx的repository桩 |
| 渠道监控 V1 完整调用 | `channel_monitor_retry_test.go`、`channel_monitor_sse_test.go` 覆盖首次等满 60 秒、第二次同题在 75 秒完整结束后标黄、短暂 503、429 Retry-After、404 与账号池错误立即结束、空正文一次补试、首字后断流、截断、思考帧忽略和取消。核对真实请求笔数、整轮耗时和已收到的计费用量。 |
| 渠道监控 V1 设置与调度 | `setting_handler_partial_payload_test.go` 验证两个超时设置原子保存、零递增与字段省略。 `channel_monitor_runner_test.go`、`ChannelMonitorView.duplicate.spec.ts` 覆盖定时与手动去重和后台结果轮询。 `channel_monitor_release_ready_test.go`、`test_maintenance_shell_guards.py` 覆盖停机候选公网验真、实例标记和首轮错开。 |
| 托管 Gemini 短验答 | `channel_monitor_checker_body_test.go` 使用原生 SSE 验证无输入门槛时发送短题，有门槛的候选仍可调度，账号读取失败和手填 Key 沿用原填充。 |
| Gemini 探针计量日志 | `upstream_operational_cost_test.go` 验证健康与托管探针对账日志记录实际出站字节数、模型、请求 ID 和原始数值，不泄露正文或凭据，托管转发不新增账本记录。`api_key_auth_cache_version_test.go` 验证托管身份通过认证快照往返，旧快照重载。 |
| 质量与累计用量 | 质量仅展示不参与调度；coverage/backfill 完整后才允许 raw cleanup；日聚合时区正确；单条使用记录缓存率读/(输入+创建+读)，排除输出及重复 5m/1h 分项，两位小数、0.00%/100.00%/零分母 —，异常历史计数归零，列表和 Token 明细只显示结果，图片计费不显示 |
| 图片成本路由与展示 | Key 快照 supported/status/stale、共享/独立倍率、1K/2K/4K 成本、免费成本 0、partial/stale/unknown 排序、prefer/strict、无价格回退、普通文本隔离、账号 hydration、API Key auth cache、scheduler cache、账号页与分组配置 UI；成本摘要必须结构化展示能力、倍率来源和分辨率成本；不得绕过健康、共享并发、TTFT Guard 或 Priority 约束 |
| Codex 图片权限与固定账号重试 | `openai-image-permission-routing`：自动跟随与手动覆盖、passive/native/explicit/history 分离、原始 body 不可变、图片能力独立成本路由、known denied 保留直到成功 allow、固定 403/SSE 语义状态、图片 scope 30 分钟冷却且健康/文本隔离、同号重试不逃逸、候选/预算耗尽 503 `image_generation_unavailable`、输出后不重放与取消边界；详见下方专项 |
| migration/profile/version | migration 233 语义、官方 migration 编号冲突按内容重编号、历史 profile 233–256 合同不回写；254 保持 `0.2.7-baiyu`、parent 253、三项 278–280 原 migration；历史 255 为 `0.2.8-baiyu`、parent 254，`new_migrations=[281_content_moderation_engine_meta.sql,282_channel_reasoning_effort_multipliers.sql,283_affiliate_ledger_operation_id.sql]`，仅对官方原 238b/239/240 新文件重编号，SQL 字节不变；按完整 filename 排序，新库回填须在历史 265 列创建后执行，升级库按 filename+checksum 保留历史记录；281–283 的原始 SHA-256 与 catalog 核对，release manifest 绑定数据库 catalog 和兼容快照，执行 `backend/migrations/content_moderation_engine_meta_test.go`、`channel_reasoning_effort_multipliers_migration_test.go`、`backend/internal/repository/channel_reasoning_effort_migration_integration_test.go`、`affiliate_repo_test.go`；历史 profile 256 为 `0.2.9-baiyu`、parent 255、`new_migrations=[]`；保留 profile 257 为 `0.2.9-baiyu`、parent 256、`new_migrations=[284_unified_proxy_bindings.sql]`，284 原始 SHA-256 已入 catalog，修改 SQL 须重算；不能因登记完成就推断已签名或发布；须验证 VM/签名器/恢复入口接受相应 profile，`VERSION = official release version + -baiyu`，每次升版新增连续 profile，不回写 254/255、279 或其历史 checksum |
| 官方 #7509 与本地提前引入 | 固定目标 `a3eb7ef302961cba716dc78b39b93b60c467db0e` 包含官方 merge `4318a63bd886b1a64c49015979c61bf34eca19ff`；本地 `f9633c4f51c15cfc7460d610e899431d0a7c1aaa`、`6bf1ab9197e747ddbdd14798f36fef4a2a8561e1` 只保留 Git 历史，运行时同义实现跟随官方；执行 `backend/internal/service/billing_service_test.go`、`openai_codex_models_service_test.go`、`gateway_forward_as_responses_test.go`、`frontend/src/composables/__tests__/useModelWhitelist.spec.ts`，并验证 GPT-6 Sol/Luna/Opus 5.5 的模型发现、协议转换、默认计费和白名单 |
| Grok 4.7 逐故障域归属 | 官方 `935db68517f8beef407db3da016eaef1799fce25` 和本地 `c41574a3ab1eaa05b4d9b61bec97ca87d9c782d5` 对照 xAI 目录/别名、Responses/Chat 路由、xhigh/reasoning、200k 长上下文及缓存价格、Codex 图像输入、OpenCode Go、runtime build 映射与前端白名单；`backend/internal/pkg/xai/models_test.go`、`backend/internal/service/billing_service_test.go`、`openai_responses_tool_schema_test.go`、`frontend/src/composables/__tests__/useModelWhitelist.spec.ts`。已有官方支持不等于全部 fork 边界被覆盖；完整覆盖归 upstream，剩余最小增量继续 fork 并绑定精确合同 |
| 官方 Astra 支持 | 使用目标官方的识别、静态目录、live/pinned 能力和测试；默认 medium 与 low 至 max，live/pinned 额外能力不被 fork 旧规则裁剪；ultrafast 与推理 ultra 区分；Anthropic 桥接、指纹、0 倍率和共享并发单独回归 |
| compact 账号列表与编辑 | 脱敏列表保留上游身份、能力和调度字段；按需详情不被列表刷新覆盖；模型同步 persisted 分支与官方元数据分支独立；图片回填和请求 ID 头字段只放宽精确白名单 |
| 发布运维 skill | `fast/specialized/full` 三层门禁及 0–2/5–15/20–60 分钟预算；`full` 普通发布非阻塞、恢复算法、备份格式、信任链变化或真实恢复事故修复时阻塞；profile 兼容扩展按精确 blob 与模式审阅走 specialized；Redis 惰性过期单调不等式；Full DR 的 DB0 SCAN 前总键/TTL 与扫描后总键分时点校验，实际删除且不低于扫描前永久键下界，非空其他DB阻断，collector/Guest/final三入口覆盖真实大比例过期与永久键丢失反例；helper bundle 原子版本；PostgreSQL/Redis/Compose/app/Nginx/backup units/claim/cleanup 幂等 checkpoint；`verify-result` 与 `verify-recovery-result` 分离；release pytest、supervisor/production/skill-pitfalls、日志合同、Git Bash、清理 dry-run/apply、profile signer/validator、8211 单实例；可选 VM 生命周期的配置、启动时序、跨 checkout 锁/持久所有权、成功关机与独立 cleanup 失败，详见下方专项 |
| 生产 prepare 的 Gate 分类 | `test_prepare_gate_policy.py` 以真实 Bash/jq/OpenSSL、临时文件和 inert Docker 执行完整 prepare；覆盖两个 profile/release ID 的合法 fast、specialized/full、历史 v1/v2、严格 JSON 布尔、缺失恢复证据、未知模式/协议、身份冲突及无效签名，拒绝后不得调用 Docker、写 prepared 或遗留 claim；与 `test_gate_v2.py` 的 Python 验真规则对照 |
| 发布 relay-node 中继 | `test_ssh_output.py`、`test_racknerd_readonly_status.py`；验证 relay-node direct SSH、1080 HTTP CONNECT、production-node host key、代理失败 fail-closed，以及命令/SFTP 共用连接入口 |
| AstrBot 渠道状态插件 | `python -m pytest astrbot/tests -q`；`go test ./internal/service ./internal/handler/admin -run 'TestBatchMonitorStatusSummaryIncludesReal24hAndMissingHistory|TestBuildListItemResponsePreserves24hAvailability'`；V1 管理监控列表真实 24h 聚合、近 10 次 history、平台分组、普通倍率、缺失值不回退 7d、/status 与定时推送纯文本分页及密钥保护 |

## Codex 图片权限与固定账号重试专项

以下精确文件对应 `openai-image-permission-routing`。最低清单不是已通过证据；不新增 migration/profile，不改变 Alpha Search 或发布恢复门禁。

| 入口与精确路径 | 最低测试与断言 |
| --- | --- |
| `backend/internal/service/openai_gateway_upstream_errors.go`、`openai_gateway_passthrough.go`、`ratelimit_service.go`、`gateway_service.go`、`openai_apikey_health_breaker.go` | `openai_image_permission_test.go`：`TestOpenAIImagePermissionDeniedClassification`、`FailoverDisallowsPooledSameAccountRetry`、`DoesNotReclassifyOrdinaryFailover`、`StreamUsesSemantic403`、`TestOpenAIImagePermissionFailoverIncludesLocalAdmission`、`TestOpenAIImagePermissionDeniedCoolsOnlyImageCapability`、`TestHandleOpenAIImagePermissionDeniedOnlyHandlesFixedOpenAI403`；固定原文与仅 `error.message` 精确 `403: ` 前缀；HTTP 200 SSE 缺省状态推导 403、显式 502 不误判；pool/custom policy 不全账号停调，30 分钟仅图片冷却，写失败仍换号；上游与四个本地 reason（含 WS 权限刷新失败）在 schedule 与直接 post-output health 两个入口均不惩罚账号，普通 502 保持原语义 |
| `backend/internal/service/upstream_config.go`、`upstream_key_image_pricing.go`、`openai_image_request_policy.go` | `upstream_image_permission_snapshot_test.go`：`TestUpstreamImagePermissionSnapshotRetainsDeniedUntilAllowed`、`TestUpstreamImagePermissionSnapshotHistoryReadFailureDoesNotRewriteSnapshot`；Sub2API missing、unavailable、invalid 保留旧 negative 与 observed_at 并标记 stale；只有成功 allowed 解除；历史读取失败在写入前停止；`openai_image_request_policy_test.go` 的 `TestOpenAIImagePolicyRetiredLCodexSnapshotFallback` 覆盖旧 negative/stale negative 原始快照回退、仅旧 provider 的只读仓储 hydration、混合快照 Sub2API 优先与 nil 参数；同时回归 `upstream_key_image_pricing_test.go` 的 Sub2API 定价，既有倍率与文本调度不变 |
| `backend/internal/service/openai_image_request_policy.go`、`image_generation_intent.go`、`codex_image_generation_bridge.go`、`openai_gateway_forward.go`、`openai_ws_forwarder_ingress.go` | `openai_image_request_policy_test.go`、`openai_image_request_forward_test.go`、`openai_image_request_ws_test.go`、`openai_image_generation_controls_test.go`；不猜 prompt；分组禁图或 strip_optional_image_tools 清理可选 native/namespace/function；明确选择及确认图片历史继续准入，unknown/previous 不证图；手动 strip 保持明确覆盖；两次候选各自派生正文，允许后仍受 bridge/group/Responses/lite/冷却约束；HTTP/WS 权限复核与文本兼容 |
| `backend/internal/service/openai_ws_image_send_policy.go`、`openai_ws_forwarder_ingress.go`、`openai_ws_forwarder_support.go`、`openai_ws_forwarder_v2.go`、`openai_ws_v2_passthrough_adapter.go` | per-send 核心覆盖在 `openai_ws_image_send_policy_test.go`，该文件不带 `unit` build tag，须单独执行下方无标签命令；HTTP 转原生 WS 的 `openai_ws_forwarder_v2.go` 必须在物理发送前重新准入，新增回归仍归此测试文件，不新增测试路径；`openai_image_request_ws_test.go` 只负责请求策略 helper 边界，不代替 per-send 测试。关联回归保留 `openai_ws_forwarder_ingress_session_test.go`、`openai_ws_http_bridge_test.go`、`openai_ws_v2_passthrough_lifecycle_test.go` |
| `backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImagePermissionRefreshPreservesChosenIdentity`：刷新权限与 extra 但保持选中凭据、代理、分组及并发，原账号快照不变；`TestWSImageWriteGuardSessionInheritanceAndFreshPermission`：文本/二进制帧继承 session 工具，发送前读取新 negative 或图片冷却并阻止 response.create |
| `backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImageSendPassiveStripAndContinuation`：negative 仅剥 passive 声明、原始 body 不变，previous_response_id 本身不证图，确认图片调用历史继续校验；session.update、多轮、重连恢复清理后显式清空继承列表；`TestWSImageStandalone403ClassificationAndCooldown`：error/response.failed 的结构化固定原文与 HTTP/SSE 分类一致，无显式 status/type 仍推导 403，只图片冷却、account_capability scope、禁止同号 retry；普通消息、仅 403 无固定原文、显式冲突 502（顶层、嵌套及外层 502/内层 403）不误分类，不扫描任意文本或 prompt |
| `backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImageCtxPoolRefreshAfterHooksAndRecovery`：after_hook、rejected_field_recovery、reconnect、previous_response_recovery 四种发送/恢复场景重新准入；negative 阻止物理发送或恢复重发，turn hook 只一次；`TestWSImagePassthroughStandalone403NoReplay`：真实 relay 收到独立图片 403 后 capability failover、只图片冷却，不重放初始帧 |
| `backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImagePassthroughFreshPermissionAfterBeforeTurn`：后续二进制 response.create 在 BeforeTurn 更新权限后重新准入，negative 不发往上游，hook 只一次，以 1013 关闭结束而非 session failover；`TestWSImagePassthrough403AfterOutputDoesNotReplay`：语义输出后固定图片 403 只冷却图片并以 1013 关闭，不返回可重放 failover，不新增发送 |
| `backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImageSendHeaderLiteSuppressesHostedInjection`：header descriptor 的 lite 状态继续约束物理发送，即使全局 bridge 开启也不注入 Hosted 工具 |
| `backend/internal/service/openai_ws_forwarder_v2.go`；`backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImageHTTPNativeSendRefreshAfterAcquireAndPrewarm`：HTTP 转原生 WS 在 acquire 后及 prewarm 后重新读取权限，原始 descriptor 即使声明已被先前变换剥离仍约束业务发送；negative 不发业务帧、不触发 reconnect 或 force-HTTP/fallback 冷却，原始请求不变；prewarm 场景仅允许一次 generate=false 预热写入 |
| `backend/internal/service/openai_ws_forwarder_v2.go`；`backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImageHTTPNativeSendAllowedAndPassiveDenied`：allowed 保留 native 工具及 tool_choice，negative 仅剥无状态 passive 声明；原始 body、JSON 大整数、上游模型映射与客户端模型回填不变，usage 正确返回，仅一次物理业务发送 |
| `backend/internal/service/openai_ws_forwarder_v2.go`、`openai_gateway_forward.go`；`backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImageHTTPNative403BeforeAndAfterOutput`：error/response.failed 固定原文无 status 推导 403；输出前 account_capability failover 且无同号 retry，输出后保留 Forward result、恰好一次失败终止事件且不是可重放 failover；两种情况均只图片冷却，不 reconnect、force-HTTP 或新增物理发送 |
| `backend/internal/service/openai_ws_forwarder_v2.go`；`backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImageHTTPNativeExplicit502DoesNotCooldown`：error/response.failed 显式 502 不分类为图片权限故障、不图片冷却；`TestWSImageHTTPNativePrewarm403StopsBusinessSend`：预热固定 403 仅图片冷却并阻止后续业务帧，仅一次 generate=false 写入，不提交下游、不 reconnect 或 force-HTTP/fallback 冷却 |
| `backend/internal/service/openai_ws_forwarder_v2.go`、`openai_gateway_forward.go`；`backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImageHTTPNativeImageOutputThen403PreservesBillingWithoutReplay`：stream=false 与 buffered_stream 各覆盖 error/response.failed；已产生图片即使 HTTP 尚未提交也不返回可重放 failover，返回 openAIWSImageOutputError；公开 Forward 同时传回 partial usage（input/output/image tokens）、ImageCount、ImageOutputSizes、图片 BillingModel/尺寸档和模型映射，terminal event 为 response.failed；非流式返回 failed JSON，缓冲流式保留图片事件并仅一次失败终止；原始 body 不变、只图片冷却、仅一次连接及业务发送，无 reconnect 或 force-HTTP/fallback 冷却。此断言验证计费输入返回，不代表实际扣费落库验证 |
| `backend/internal/service/openai_ws_forwarder_v2.go`、`openai_gateway_forward.go`；`backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImageHTTPNativeOutputItemDoneThen403DoesNotReplay`：无 delta 的完整 output_text message 或 function_call 的 output_item.done 已构成语义输出；stream=false 与 buffered_stream 各覆盖 error/response.failed，HTTP 尚未提交也返回不可重放 openAIWSImageOutputError 而非 failover；公开 Forward 保留 partial input/output usage、文本 BillingModel、ImageCount=0 和 response.failed terminal；非流式 failed JSON、缓冲流式保留语义项并仅一次失败终止，只图片冷却、仅一次连接/业务发送，无 reconnect 或 force-HTTP/fallback 冷却，原始 body 不变 |
| `backend/internal/service/openai_ws_forwarder_v2.go`；`backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImageHTTPNativeEmptyOutputItemDoesNotCommit`：空项、未知类型、空/纯空白/无类型文本、函数缺 name/call_id 或 arguments 非字符串均不构成语义输出；非流式与缓冲流式不提交 HTTP，后续固定 403 返回 account_capability failover 且禁止同号 retry，result=nil，只图片冷却、仅一次连接/业务发送 |
| `backend/internal/service/openai_ws_forwarder_v2.go`、`openai_gateway_forward.go`；`backend/internal/service/openai_ws_image_send_policy_test.go` | `TestWSImageHTTPNativeOutputFailurePreservesUsageWithoutReplay`：文本、函数、图片 output_item.done 后的普通 disconnect、timeout、error、invalid_json，各覆盖非流式与缓冲流式；公开 Forward 同时返回错误和 partial result，保留 input/output usage 及已观测图片数量/尺寸，terminal 为 response.failed；不返回可重放 UpstreamFailoverError 或 openAIWSFallbackError，仅一次连接/业务发送；非流式 failed JSON、流式恰好一次 response.failed；普通失败不误触发图片权限冷却。此断言验证计费输入保留，不表示实际扣费落库验收 |
| `backend/internal/service/openai_sse_concatenated_json_test.go` | `TestOpenAIWSv2RejectsMalformedEventAfterWritingDownstream`：已写文本 delta 后收到非法事件，公开 Forward 返回错误和非 nil partial result，未观测 usage 保持 OpenAIUsage 零值，terminal 为 response.failed；下游保留原 delta 并追加一个合法 response.failed，帧序列严格为 response.output_text.delta、response.failed；非法 unexpected-tail 与 response.in_progress 不泄露，损坏连接关闭。替代旧 nil result/无 failed 断言，登记不表示已执行或通过 |
| `backend/internal/service/openai_image_capability_scheduler.go`、`openai_account_scheduler.go`、`openai_gateway_scheduling.go`、`openai_fixed_account_retry.go` | `openai_image_capability_scheduler_test.go`：`TestResponsesImageCapabilityRoutingIndependentOfCost`、`TestImageCandidateCooldownAndMappedModel`；图片成本开关关闭仍过滤负向能力，known allowed 优先而 unknown 兜底，冷却与文本 model mapping 分离；`openai_fixed_account_retry_test.go`：`TestFixedOpenAIRetryDoesNotSelectAnotherAccount`、`TestFixedOpenAIRetryRechecksModelAndExclusion`，只选原账号并重新准入/并发 |
| `backend/internal/handler/openai_gateway_handler.go`、`openai_chat_completions.go`、`openai_images.go`、`openai_fixed_account_retry.go`、`openai_image_routing.go` | `openai_image_permission_routing_test.go`：`TestResponsesImagePermission403DoesNotAmplifyRetries`、`TestResponsesNativeImageSkipsDeniedAndPrefersKnownAllowed`、`TestResponsesPassiveImageDeclarationCanUseDeniedTextAccount`、`TestResponsesPoolRetryStaysOnOriginalAccount`；固定 403 不执行池内同号重试，候选或预算耗尽返回稳定 503；等待前释放 slot，后续换号预算正确；`openai_responses_failover_cancel_test.go`：取消后不新增请求、在线客户端正常 failover；Responses/Messages/Chat/Images 同号规则一致，输出后不得重放；Images 另回归 `openai_images_failover_test.go` |
| `backend/internal/handler/openai_fixed_account_retry_test.go` | `TestOpenAIUpstreamAttemptBudgetCannotBeBypassedByReselection`；独立同号预算保留，但不能通过重复候选选择绕过 upstream account 切换预算；plugin admission 不消耗该预算 |
| `backend/internal/handler/openai_fixed_account_retry_test.go`（unit） | `TestOpenAIFixedRetryFinalRPMConsumesUpstreamCapacityBudget`：固定账号最终 RPM 拒绝后，换号计入上游容量预算与 monitor switch，耗尽返回 503；`TestOpenAIFixedRetryAttemptBudgetBeforeRPM`：新账号的 attempt budget 必须先于 RPM 预留检查，耗尽不预留新账号 RPM；均覆盖 Responses/Messages/Chat/Images |
| `backend/internal/handler/openai_fixed_account_retry_test.go`（unit） | `TestOpenAIFixedRetryFinalCapacityConsumesUpstreamBudget`：固定选择成功后的最终代理容量拒绝仍受换号预算约束，不预留被拒请求 RPM，释放初始/固定账号槽与已取得代理槽；`TestOpenAIFixedRetryFinalProfitConsumesUpstreamBudget`：最终 profit 拒绝计入换号预算，不预留被拒请求 RPM，释放初始及否决槽，耗尽保持 429；profit 测试覆盖 Responses/Messages/Chat，独立 Images 保留既有不执行 profit gate 语义 |
| `backend/internal/handler/openai_fixed_account_retry_test.go`（unit） | `TestOpenAIFixedRetryAbandonBudgets`：handler 与容量预算分别限制 abandon 后换号，excluded、monitor 和容量 switch 同步；`TestOpenAIFixedRetryAbandonOAuthStop`：OpenAI/Grok OAuth 429 stop 条件保留并正确计数；`TestOpenAIFixedRetryAbandonIgnoresNonUpstreamFailures`：无上游 failure、plugin admission 拒绝及已取消请求不增加 switch/excluded |
| `backend/internal/handler/openai_image_permission_routing_test.go` | `TestResponsesNativeImageExhaustedWithoutUpstreamAttempt`：all denied 不发送上游且返回 503 `image_generation_unavailable`；`TestResponsesImagePermissionExhaustedAfterSSEStarted`：已提交 SSE 写 `response.failed` 与 OpsStreamError marker，不伪装成功；`TestResponsesImagePermissionAfterSemanticOutputDoesNotReplay`：语义输出后固定 403 不新增尝试、不重放 |
| `frontend/src/components/account/EditAccountModal.vue`、`codexImageToolPolicy.ts`、`frontend/src/i18n/locales/zh/admin/accounts.ts`、`frontend/src/i18n/locales/en/admin/accounts.ts`、`backend/internal/service/upstream_account_edit_policy.go` | `__tests__/codexImageToolPolicy.spec.ts`、`__tests__/EditAccountModal.spec.ts`、`backend/internal/service/upstream_account_edit_policy_test.go`；上游绑定默认 auto，未知与负向权限可区分；既有 bridge/explicit 手动值准确回显并保持；恢复自动同时移除 canonical 与嵌套/旧名图片覆盖字段，不改运行时字段/凭据/其它配置；普通账号、双语与存量模式不回归 |

还须回归普通 403、HTML 403、账号/workspace 停用、API Key 健康熔断与既有图片 rate limit/capability loss：`ratelimit_service_403_test.go`、`ratelimit_service_403_html_test.go`、`openai_access_state_failover_test.go`、`openai_apikey_health_breaker_test.go`、`ratelimit_service_openai_image_test.go`。支持 CGO 的环境应执行对应 service/handler 定向 `go test -race -tags unit`；不以不支持 race 的本地 compile 代替。前端执行上述 Vitest、typecheck 与构建；实际 Gate/发布仍由 production-deploy 门禁决定。

固定重试最低回归还必须覆盖最终 RPM、代理 capacity、profit 准入失败后的切换预算：失败不得漏计或靠重新选中同一账号放大尝试；预留 RPM 应遵守最终准入顺序，失败不泄漏 RPM、共享槽或代理槽。service/handler 的 `openai_fixed_account_retry_test.go` 必须按最终实现覆盖这些边界；局部旧快照通过不代替最终整套验证。

handler 固定重试专项从 `backend` 执行 `go test -tags unit ./internal/handler -run '^Test(OpenAIFixedRetry|OpenAIUpstreamAttemptBudget)' -count=1`；上述具体名称为最低断言登记，不表示已执行或通过。

WS per-send 专项从 `backend` 执行 `go test ./internal/service -run '^TestWSImage' -count=1`，不得仅以 unit helper 回归代替；支持 CGO 的环境另执行 `go test -race ./internal/service -run '^TestWSImage' -count=1`。上述登记只说明最低覆盖，不表示已执行或通过。

## 插件运行时本轮专项

以下路径与 `generic-plugin-runtime-v2`、`codex-state-plugin` 登记对应；只补精确文件，不扩大通配符。最低回归以实际断言为准，登记不表示已执行或通过。

| 入口与精确路径 | 最低测试与断言 |
| --- | --- |
| `backend/internal/service/openai_gateway_admission.go`、`openai_account_scheduler.go`、`openai_gateway_scheduling.go` | 同目录 `openai_gateway_admission_test.go`：`TestOpenAISchedulingAdmissionCandidatePoolsUseOneBatch`、`BatchesAndReusesOnlyWithinPass`、`PropagatesCancellationAndAcceptsReorderedDecisions`、`RejectsMalformedBatch`、`SendRechecksAfterCachedAllow`、`SendRechecksNewManagedScope`；候选池一次批量、仅调度轮内复用、取消传播、响应校验、发送前重新权威准入 |
| `backend/internal/service/openai_codex_models_service.go`、`openai_models_discovery_transport.go` | 同目录 `openai_models_discovery_transport_test.go` 的五个 `TestOpenAIModelsDiscovery*`：仅内部目录 GET 标记可绕过 scoped 准入；请求指针、完整 URL、账号/身份、GET/无正文约束，克隆/变更/业务 metadata 拒绝；普通业务缺 model 仍拒绝；旧插件传输、认证、代理、ETag 保留；取消或未知路由读取失败 fail-closed |
| `backend/internal/service/openai_live.go` | 同目录 `openai_plugin_admission_live_test.go`：`TestPluginAdmissionLiveSessionModel`、`TestPluginAdmissionLiveUnknownModelWithoutManagedScopePreservesRequest`、`TestPluginAdmissionLiveCreatePreservesRetryBudget`；唯一实际 Session model 与正文一致，缺失/非字符串/重复/大小写歧义在受管范围拒绝；不以计费默认模型或未应用映射补值；换号保留上游重试预算并释放临时槽位和失败 Live 租约 |
| `backend/internal/service/openai_gateway_outbound_model.go`、`openai_ws_http_bridge.go`、`openai_ws_forwarder_ingress.go`、`openai_ws_forwarder_payload.go`、`openai_ws_v2_passthrough_adapter.go` | 同目录 `openai_gateway_outbound_model_test.go`、`openai_ws_plugin_scope_test.go`、`openai_plugin_admission_bridge_test.go`：实际映射模型与每轮 metadata 一致；受管账号强制 HTTP bridge；原生连接新增受管范围先拒绝再要求重连，disabled binding 不强制桥接；桥接后续轮新增受管模型在输出前拒绝 |
| `backend/internal/service/openai_plugin_admission_routing_test.go`；`backend/internal/handler/openai_plugin_admission_handler_test.go`、`openai_plugin_admission_extended_handler_test.go` | Alpha Search 两类 builder 使用实际映射模型；HTTP/WS 及扩展入口准入拒绝不记全账号健康失败、不耗上游重试预算或改计费，换号前释放槽位；已发送/已输出不重放。两个 handler 测试文件要求 `unit` build tag |
| `backend/internal/service/plugin_codex_process_test.go`、`plugin_codex_process_forward_test.go` | `TestPluginCodexStateRealProcessHandshakeAndDisabledDraft`、`TestPluginCodexStateRealProcessForwardAndCompletion`：真实进程握手、默认关闭、AdmitBatch/Forward；合成 STATE 经指定 loopback 代理且客户端 STATE 优先，正文/SSE 字节及响应头不变；回执持久化后真实 broker `CompleteRequest` 恰好一次释放内存/持久在途保护，进程仍存活，不能用 End 或 kill 替代该专项；禁止采集、外联、直连与重放 |
| `backend/internal/service/plugin_codex_package_test.go` | `TestPluginCodexStateBuiltArchivesMatchHostContract`：两架构 Linux 发布包均由宿主检查 manifest、SDK 必需能力、secret 声明、UI/许可证/来源锁及维护文件 |

进程测试必须提供指向独立本机插件二进制的 `SUB2API_TEST_CODEX_STATE_BINARY`；包测试必须以 `SUB2API_TEST_CODEX_STATE_PACKAGES` 提供两个架构归档，按宿主 OS 的路径列表分隔符分隔。未提供环境变量产生的 skip 仅表示未验证，不算专项通过；审计本身不构建插件、不运行这些测试。

## VM 自动启停专项

`release-operations-isolation` 的最低回归应以 mock `vmrun`/SSH/进程验证以下可观察行为；文档登记不代表代码或真实 VM 验证已经通过。实际 VM 操作必须由获授权的实现/验证任务另行执行，审计 skill 保持只读。

| 场景 | 必须证明的行为 |
| --- | --- |
| 未配置与非法配置 | 未配置维持旧行为；顶层结构、boolean、路径、正整数 timeout 错误 fail-closed，未进入 VM/生产连接或启动 |
| 初始已运行与已停止 | 本地检查和全局锁后、首次 VM SSH/API 连接前检查电源；已运行永不关机；已停止只启动一次 `nogui` 并有界等待 SSH，就绪失败不进入生产 |
| 查询失败或启动不确定 | `vmrun list` 非零/身份不明、启动失败、timeout/回包不确定均停止，保留启动意图及所有权，不猜测状态或重复启机 |
| 不同 checkout 共用 VM | 规范化 VM 身份锁使应用/插件 worker 互斥；持久所有权绑定 VM/release/完整 commit/进程启动身份，锁释放或 PID 重用不授权接管 |
| 遗留或冲突所有权 | 重启、崩溃及不完整记录后拒绝自动删除、覆盖、接管或替旧 release 关机，保留证据 |
| 正常完成所有权 | 本次启动先核实停止，原本运行记录保留；结束活动所有权并保留完成审计记录，后续发布能区分已完成历史与待恢复记录 |
| 应用/插件成功 | 应用 signed 验真+postdoctor，插件 signed 验真+全部目标实例版本/binary SHA/Health/受管范围验收，再完成本 release 隔离任务清理，之后才允许本次启动的 VM SSH 正常 poweroff |
| 正常关机与核实 | 无 VMware Tools 仍可 SSH 正常关机；SSH EOF 不能单独当作成功，必须在 shutdown timeout 内成功 `vmrun list` 且目标不在运行列表；全路径禁止 hard stop |
| 失败、blocked、recovered、崩溃 | VM 保留，所有权不被其他 worker 接管；部分成功不能绕过收口条件 |
| 发布成功但 cleanup 失败 | 临时任务清理、poweroff、停止查询失败或 timeout 单列 `vm_cleanup_status` 失败；成功 signed 生产结果保留，无回滚、重发、迁移重跑或插件重复升级 |
| 只读与独立展示 | doctor/status/wait/follow/verify-result 及插件对应只读入口不发启动/关机/cleanup；VM 停止时普通 doctor 的 Guest 检查会失败；独立 vm-validate/VM-only/展示不自动关闭 VM 或展示容器 |
| 观察器退出与状态输出 | 关闭/timeout/Ctrl+C 后 worker、锁、所有权和既定收口继续；新增投影仅 vm_power_status/vm_started_by_release/vm_cleanup_status，无路径、所有权全文或原始回包泄漏 |

专项不新增 migration，不改写 profile、parent、版本、Gate 或 checksum 历史；现有 supervisor/doctor/VM-only/plugin release 回归必须保持。

## 全量门禁

独立完整灾备控制器的改动应覆盖 `test_recovery_gate.py` 的控制角色与精确 Git 范围，以及 `test_full_dr_review*.py` 的授权和证据绑定。现场验证按当期场次的捕获、隔离恢复和独立审阅回执验收。[完整灾备操作手册](../../sub2api-production-deploy/references/full-dr-runbook.md) · [采集前门禁](../../sub2api-production-deploy/references/full-dr-precapture.md)

按串行顺序执行：

```text
go test -p 2 -parallel 2 ./... -count=1
go test -tags=unit -p 2 -parallel 2 ./... -count=1
Vitest
typecheck
ESLint
frontend production build
release pytest
git diff --check
```

审计 skill 只输出清单，不执行这些应用与发布门禁。构建和环境验证由 `sub2api-production-deploy` skill 决定。

## 历史 profile 240 专项合同

profile 239 和 profile 240 均属于不可变历史合同，不得改写或提前登记为其他发布证据：

```text
base profile: 239
version: 0.1.177-baiyu
 migration count: 58
appended migrations: 240_upstream_observation_preference.sql, 241_precise_upstream_effective_rate.sql
migration source map sha256: b4a160cc14979fedbf1099591b1e7a47e309ed12090837ba3f72c5feeb1a3b5a
migration 239 source sha256: 022c4031ec02f3118ad4dbced90089f2fe8ea6000b43008385751a5ab849e147
migration 240 source sha256: 7e5958d2a430b8b107f84c91beecdb5f3f3ad418f78ebe6d916d77ccd6a34175
migration 241 source sha256: e2b7e4f17be261e3021820e11e827fa4bba3837baddb4f1e43aeb6d97261ef2e
migration release-manifest map sha256: 0a0afac9d991533476f66210d1a7ed1cc18dc81f664910cee240ea0ed12eaf9a
```

最低专项测试：

```text
backend/internal/repository/upstream_account_lifecycle_test.go
backend/internal/repository/upstream_key_reconcile_integration_test.go
backend/internal/service/sub2api_upstream_disabled_keys_test.go
backend/internal/repository/scheduled_test_repo_lifecycle_test.go
backend/migrations/profile_239_migrations_test.go
frontend/src/views/admin/__tests__/AccountsView.upstreamManagement.spec.ts
frontend/src/components/account/__tests__/UpstreamHealthHistory.spec.ts
frontend/src/components/account/__tests__/TTFTGuardStatusBadge.spec.ts
frontend/src/components/common/__tests__/DataTable.spec.ts
frontend/src/components/account/__tests__/UpstreamImagePricingSummary.spec.ts
```

后续补强测试：

```text
混合 manual/sync_managed 绑定时不自动归档
不完整或失败同步不推进缺失计数
归档事务失败时 Key 与账号均不发生部分删除
恢复后原账号 ID、分组、定时计划和历史保持不变
Redis 调度缓存、共享并发 lease/queue 和健康 Registry 不残留旧状态
普通账号页与上游管理页切换时列、排序、自动刷新和异步响应完全隔离
多行健康历史只存在一个 Tooltip 宿主
大量 TTFT 徽标只存在一个全页 ticker
DataTable 高频 ResizeObserver 通知只触发一帧测量
图片成本摘要字段缺失、partial、stale 和免费成本 0 的结构化展示
```

## V1 渠道状态缓存率与展示分组

- V1 主动探针与 V2 用量后台汇总同时启用，但 V2 专用页面/API 仍只在 V2 模式放行。
- `go test ./internal/repository ./internal/service ./internal/handler ./internal/server/routes -run 'Test(MonitorCache|BatchPrimaryCacheRates|ListUserView_|ChannelMonitorRuntimeActiveProbesAllowed|ChannelMonitorModeV2Guard)' -count=1`（在 backend 下执行）。
- `vitest run src/utils/__tests__/channelMonitorGrouping.spec.ts src/components/user/__tests__/MonitorCard.quota.spec.ts src/components/user/__tests__/MonitorCardGrid.spec.ts src/components/user/__tests__/MonitorTimeline.ttft.spec.ts`（在 frontend 下执行）。
- 重点核对当前用户无权分组、监控未绑定分组、零分母、未满 `minimum_sample`、15d/30d 回填未完成都不显示百分比；四类导航和卡片原始厂商标识一致，详情仍保留探针延迟。

## 额外成本金额输入

- `ExtraCostsDialog` 的金额状态接受 `string | number`；原生数字输入事件不得触发 `trim is not a function` 或卸载弹窗。
- 空值、负数和非有限值禁止提交；整数、小数及 `0` 可提交且发送数值金额；只输入不调用新增 API。
- 成本摘要复用 `frontend/src/components/admin/usage/AccountCostAmount.vue`：默认只显示合计，悬浮、点击和键盘聚焦显示加数；Escape/失焦关闭。用量总消费保留“成本：”，仪表盘今日/累计均无前缀；保留服务端合计（含零）、旧字段回退和隐藏账号成本行为。
- 最低回归：`frontend/src/components/admin/usage/__tests__/ExtraCostsDialog.spec.ts`、`frontend/src/components/admin/usage/__tests__/UsageStatsCards.spec.ts`、`frontend/src/views/admin/__tests__/DashboardView.spec.ts`。

## 官方 0.2.10 与 PR #7730

- 固定官方基线 `a60a29549f488a854966aaec9541abbe006cac22` 和 PR head `e6d191a83f0b37df3cb5b183e9cfd42e47b47a1d`；核对普通 merge 第二父、作者提交历史及 fork 专属账号编辑、WebSocket 映射和输入长度准入。
- 运行 `go test ./internal/handler ./internal/service ./internal/pkg/openai ./internal/pkg/apicompat ./migrations ./cmd/server`；重点覆盖 GPT-6.1 Sol 模型目录与兼容协议、Codex 套餐、Astra Ultrafast 计费和复合 WebSocket 路由。
- 运行前端 Vitest、i18n、`vue-tsc`、ESLint 和生产构建；重点覆盖账号创建/编辑模型白名单、套餐徽章和仪表盘切换，检查定价 JSON 无重复模型键。
- profile 257 保留 `0.2.9-baiyu`、parent 256、迁移 284；profile 258 为 `0.2.10-baiyu`、parent 257、`new_migrations=[]` 的历史合同。

## 官方 0.2.11 主线

- fork 预留兼容：运行带 unit 标签的 TestReserveInflightBalance_CustomizationUsesBillingIdentity、TestInflightEstimate_CustomizationUsesOriginalGroupAndModel 和 TestInflightEstimate_ExplicitZeroSuppressesIndependentImageRate。原订阅映射到余额组不预留，原余额映射到订阅组仍预留；定制模型不得借用目标价格，显式免费用户不被图片预留拒绝。Grok Realtime 必须在统一准入后重新读取候选账号，凭据、RPM、业务代理和握手均使用最新快照。

- 固定目标 `42bc7f6cffe24bcb471608e48e66b4a0afa1f882`，核对普通 merge 第二父及官方 PR #7730 merge `327c32218406cef47186736c7473275cd1b39918` 的祖先关系。原 fork PR 合入提交和作者历史不删除；已完整进入官方的模型与套餐能力改由 upstream 维护。
- 验证余额模式在途预留跨 HTTP、SSE、WebSocket、音频和图片请求只预留一次，并在计费任务扣减后释放；保留 fork 原有配额、转发和并发约束。验证 API Key 创建数量/频率限制及 Claude reset 兑换的幂等性、锁和前端入口。
- 核对 Codex 远程模型目录、套餐徽章、账号编辑、WebSocket 首帧模型快照、Grok Realtime 握手前探测、RPM、读限额与最长会话。运行相关 Go 测试、前端 Vitest、i18n、类型检查、ESLint、生产构建和 release pytest。
- profile 259 与已 signed、2026-10-01 生产 verified 的 260 保留历史合同；保留 261 为 `0.2.13-baiyu`、parent 260、仅新增 286/287，完整官方目标为 `b8dece9000c68815a5b867ca5a1e6f236e173905`。历史 262 保持相同版本、parent 261、仅新增分布探针状态迁移 288；历史 263 为 `0.2.14-baiyu`、parent 262、无新增迁移；历史 264 保持该版本、parent 263，仅新增 289；历史 265 为 `0.2.15-baiyu`、parent 264、仅新增 290；历史保留 266 为同版本、parent 265、仅新增 291。原始字节 checksum 已登记，post-merge 审计通过不代表新的 VM Gate 或生产发布完成。
- 285 必须同时有隔离 VM 正负向行为断言、生产只读函数/trigger 校验及 signed Gate 必需证据；已应用迁移的 verified replay 也重新核验。空 actual 只允许既有同绑定、身份/价格/来源/优先级不变的暂停或归档，新增、启用、恢复与换绑拒绝；0 仍是有效倍率。专用断言接线的精确审阅只覆盖明确路径和 before/after blob 与模式，不能放行恢复算法变更；追加修改、模式变化、删除及跨路径复用应恢复阻断。
- profile 执行闭包：运行 release pytest 全量及 `test_profile260_release_contract.py`、`test_profile260_maintenance_contract.py`、`test_profile262_release_contract.py`、`test_migration_planner_v2.py`、`test_recovery_gate.py`、`test_production_space_clean.py`。260、261、262、263、264、265、266 与当前 267 必须通过全部验证/签名/生产/恢复/清理入口，259 保持历史版本、parent 和空新增迁移合同，268 必须拒绝；VM validator 必须拒绝 260 的错误版本、parent、空迁移清单、284 或混合清单，所有祖先 migration assertions 保留。`billing_inflight_cache.go` 必须精准触发 `specialized/redis_changed`，相邻业务路径不得误升级。Linux VM 签名、隔离恢复和候选验证必须另行完成，不能用本机 Shell 片段测试冒充。
- `test_vm_only.py` 检查独立 scope、未知 profile 与 release/profile 身份。`test_production_recovery_retention.py` 的最低回归包括历史三件与五件、签名 Gate 和终态、全局唯一最新有效点、当前和上一发布及前驱歧义、独立受阻与交叉依赖、未知与失败保护、`slot-identity.sh` 在服核验、`retention_limit` 各阻断条件、`restore_status` 与 `restore_ids`、`exception_ids` 的对应关系、唯一及多份实证点的保留和轮换、同包证据缺失和冲突、同一 `plan_sha256` 与 `cutoff_epoch`、锁内留凭、漂移和中断。还须验证受管入口唯一目标、自定义发布目录与工作区的签证发现、独立副本和冲突、历史清单与明文清理时序、跨批退役凭据漂移和末件回执。核对 v4 计划绑定 inventory_sha256，执行后的 restore_ids 已从 plan_restore_ids 扣除退役点。核对 unknown_ids 与 unlisted_unknown_count，未知点无法列名时须无候选。测试签名夹具不能代替同包真实恢复。
- 发布备份运行 `test_backup_upload_config.py`、`test_release_backup_v2.py`、`test_production_release.py` 和 `test_downtime.py`。核对受限握手先于采集、单次打包加密、按剩余秒数限制 SSH、同字节重试、丢回执对账与停写顺序。用 `test_daily_receive.py`、`test_release_transport.py`、`test_promote_backup_capacity.py` 检查无参数受限接收、前缀和四文件验真、逐块追加前动态余量、双锁、同挂载无覆盖晋升及旧协议隔离。`test_peak_capacity.py` 与 `test_backup_maintenance.py` 核对分盘和同盘峰值、非整块写入前的分配粒度、下一次日备预留、在服保护及禁止追加清理。另保留 `test_daily_backup.py`、`test_backup_retention_clean.py` 的独立日备回归。
- 运行 `test_profile301_release_contract.py` 确认 0.2.32 继承 300 的完整目录，从 298 和部分迁移状态续办。用 `test_peak_capacity.py` 验证 298 到 300 或 301 的停机预算的计划、快照、目标和校验策略匹配以及正式容量阻断。运行 `test_vm_full_dr_cache_cleanup.py`、`test_vm_space_clean.py`，核对独立演练私有构建缓存清理的同盘、互斥、限额与拒绝重放，以及常规清理行为。
- `test_release_report.py` 校验 `backup_transfer_verified` 阶段和失败位置可追溯，未知阶段脱敏。缺 `backup_verified` 时晋升状态仍为未知，备份时长未闭合。
- `test_recovery_gate.py` 逐项验证 `daily/receive.py`、`daily/release_transport.py`、`release/production_recovery_points.py`、`release/migration_capacity_evidence.py` 与 `release/vm_migration_capacity.py` 单独新增或编辑均进入 `full` 并阻断未审发布。`test_profile286_recovery_review.py` 逐项核对当前新增的敏感路径，再验证历史登记及旧审阅范围不变。
- `test_peak_capacity.py`、`test_vm_migration_capacity.py` 和 `test_gate_v2.py` 覆盖 298 到 301 停机升级的签名迁移容量证据。核对本次恢复、采样连续性、数据库挂载、实际迁移与复放、签名器固定字节、超额和缺证据时的整库预留，以及生产参数与行数漂移。新增 `test_vm_migration_growth.py` 验证从同一备份串行恢复并增加模拟记录。第二轮与原始实测都须独立符合预算，四张表逐表检查，未签入第二轮的历史 Gate 只覆盖原始行数。实机验收另核签名和停旧后检查。
- `test_production_recovery_retention.py` 和 `test_production_duplicate_cleanup.py` 核对受保护的历史 197 差异、三份签名界定的手工回退留档、已闭合检查点和旧重复副本退役凭据。覆盖锁内重验、缺件、证据漂移及跨批引用，确认例外不会变成候选点或替代点。
- 运行镜像身份执行 `test_production_snapshot.py` 的版本化 mock 回归：doctor、Python 快照和 Shell preflight 共用签名 `runtime-identity.sh`；在 VM 实际执行 digest/唯一标签、缺失标签、冲突标签、同 commit 多标签与快照漂移，验证规范化 checksum 一致或明确拒绝。本机缺 jq 时跳过不能冒充 Linux 执行成功。

## 官方 0.2.13 普通 Merge 合同

- 普通 merge 的第二父必须为 `b8dece9000c68815a5b867ca5a1e6f236e173905`。两个官方同 prefix 241 新文件原字节改名为 `286_add_payment_order_bonus_amount.sql`、`287_add_typesafe_platform.sql`，保持旧 local241 和全部历史 migration/profile/checksum。
- 执行 `test_profile261_release_contract.py`，覆盖历史 260 与 261 不变、未知 268 拒绝、官方 SQL 原始字节、261 合同只新增 286/287、部分应用与 verified replay、checksum 冲突及旧官方文件名 unknown；执行新增 `test_profile262_release_contract.py` 验证历史 262 与迁移 288，保持 285 的祖先语义 Gate 证据。
- Profile 261 的恢复兼容审阅仅绑定 `f670e8051529776fa681b628eb05ce073d73c17c` → `a541a5c4bb6ad72e7198d2802fc6dfac22b305ee` 的同路径 blob/mode。`test_recovery_gate.py` 验证 35 项敏感对象精确命中、恢复算法和信任文件不被豁免，以及新增修改、删除、跨路径复用和模式漂移仍阻断；最终 SHA 必须重新分类为 specialized 并在 VM 完成真实隔离恢复。
- TypeSafe 的平台目录、账号/分组编辑与独立网关适配按 `registered-platform-catalog` 精确登记；保留官方 API-key/业务校验，接入既有 shared account slot、RPM 和 failover。测试文件存在和静态合同不等于实际网关、PostgreSQL、VM 或恢复验证通过。

## OpenAI Sol 单次探针与 128 条有效样本分布

- 262 恢复兼容审阅固定生产基线 `bb47353679b65ba37dad6ce9fde06c01e8afed7e` → `b710ec5b15b1baf0d01d43bed5aec1eb26836ab4`，仅匹配 35 项敏感路径的 blob/mode。`test_recovery_gate.py` 验证准确覆盖、恢复算法/备份格式/信任资产不变，以及每项的内容、模式、删除和跨路径复用均恢复阻断；显式 Full 不绕过。最终候选仍须重新分类并执行真实 specialized 隔离恢复。

- 每次真实探针恰好一次请求，固定 Sol、空历史、system 点号、low、128 输出 token、流式；Responses `store=false` 与 Chat 合同分别测试，无 padding／额外挑战／即时重试。
- 验证固定随机排列按有效序号循环，任何连续 128 条有效样本维持 64／16／48 配额，第 129 条有效样本才淘汰最早有效样本；超时／HTTP错误／取消／空回答／不完整／崩溃不占有效窗，失败后下次正常到期继续当前题型，未发送的配置失败与跳过不消费实际尝试。
- 验证实际尝试与有效序号分离、失败导致的实际序号间隔合法、127／128有效边界、满额在途和失败保留原判定、失败和lease过期仅计一次，以及跨实例 revision CAS、120秒租约、手动／定时互斥、重启恢复、重复/迟到/旧token或series拒绝。
- 验证sampling policy v2与identity版本独立、旧JSON可读且只显示待重置、旧在途完成或过期后CAS新开系列、批量/单Key一致、重置事件原子去重和LastDecisive清空；新旧collector与清理写入二进制不得混跑。
- 验证凭据／端点／模型映射／协议／基准变化重建、35天保留和时钟回拨时中间样本过期保留连续尾段、不补历史成功样本；闲置清理保留系列／题序／两套序号，遵循观测事务回滚，不覆盖并发Claim／Finish，PostgreSQL缺迁移错误不得静默。
- SSE 与 JSON fallback 保留原始文本和空白分段后统一规范化，覆盖原始长度上限及空回答，不得在长度检查之前预先 trim。
- 对照授权基准 oracle fixtures 验证 Sol／Astra／other、unknown答案、完整有效64／16／48配额、并列与阈值、基准缺失和旧Juice隔离；删除60%有效数量门槛但保留行为分数阈值，分数只表示完整成功请求的行为匹配，相邻窗口不是独立证据。
- 验证 mismatch 不影响健康状态／可用性／调度，不写旧 24h／7d 指标；告警失败原子回滚、首次 mismatch 与充分判定切换生成事件，重复 mismatch／insufficient 静默，事件 payload allowlist。
- Go：`upstream_confidence_distribution_test.go`、`upstream_confidence_distribution_state_test.go`、`upstream_confidence_distribution_repo_test.go`、`upstream_confidence_distribution_integration_test.go`、`profile_262_migrations_test.go`；真实 PostgreSQL integration 与 VM Gate 独立记录，Docker 不可用不得声称通过。
- 前端：`UpstreamHealthCell.spec.ts`、`UpstreamManagementSettingsDialog.spec.ts`、`HelpTooltip.spec.ts`、i18n／类型检查及桌面／移动布局；有效采样进度、实际尝试／失败计数、旧策略待重置、状态色、分布、候选浮点匹配分数和采样时间完整，无身份概率文案。
- profile 262 为 `0.2.13-baiyu`、parent 261，仅新增 288；原始字节 SHA-256 与 audit catalog 一致，Gate catalog 使用 strip 后 SQL checksum。执行 `test_profile262_release_contract.py` 及现有 Python／Shell closure 测试，保留 261／历史合同，未知 268 拒绝；恢复敏感变更仍按最终 blob／mode 分类，不扩大精确审阅豁免。

## 官方 0.2.14 合并与 profile 263

- 恢复分类审阅精确绑定 `218772daab271bb32df2ac6f9969ace0c9ccbce0` → `8499d5343c5a4510f88a3b13feb58f242d4cdd13`。35 项 profile 接线与 3 项 VM 生命周期分组限定路径、blob 和模式，后者使用 `reviewed_vm_lifecycle_changed`；新增文件绑定旧状态不存在。`test_recovery_gate.py` 必须验证实际树覆盖、生命周期单文件识别及内容/模式/删除/跨路径漂移仍阻断，显式 Full 不绕过；受保护恢复算法、备份格式、ingress 与信任资产不变。分类登记不能替代实际 specialized 恢复与 VM 生命周期测试。
- Git 树必须保留目录的 `040000:OID` 和 gitlink 的 `160000:OID` 身份；测试旧目录或子模块不能被当作路径不存在并借用新增文件的审阅。

- 固定目标 `3f1a2ea0a760730e3bc528105c00b4ee4f23e469`，新增 263 为 `0.2.14-baiyu`、parent 262、`new_migrations=[]`；历史 262 的 288 与更早 SQL/checksum/profile 保持不变，历史继任 264 承载活动成本迁移289，未登记268拒绝。
- 执行 `test_profile263_release_contract.py` 和 release pytest，验证 VM/Gate/DR signer、bootstrap、生产、祖先断言、备份晋升及清理器闭包；本地测试不代表真实 VM Gate 或生产发布。
- 执行 setup 和 payment/provider 全包、付款 resume/canonical URL/webhook 回归；初装随机凭据仅影响空数据库，保留已有管理员、已有用户与 fork 时区 DSN；回调未知参数及签名复用拒绝，查询回补保留。
- 前端 `UseKeyModal.spec.ts`、KeysView、typecheck、依赖审计和构建覆盖远程目录的 `api_key_model_discovery=true`、文件目录不生成该项，保留 Win/Unix、HTTP/WS、Grok/Composite 模式及 pnpm 构建合同。

## 用户领奖记录与活动奖励成本（profile 264）

- 执行资金流水 service/handler 与弹窗组件回归，核验混合分页、同时间排序、跨表相同 ID、credited 与零金额、累计领奖不随筛选分页变化，以及切换用户/筛选的竞态。
- 真实 PostgreSQL 集成覆盖四种活动、批量及并发幂等、成本失败整事务回滚、北京跨日、历史补账重复执行、逐日数量和金额对账；保持人工成本与用户余额不被补账改变。
- `test_profile264_release_contract.py` 精确验证 parent 263、版本、仅新增 289、原始字节 checksum、历史全部 profile 保持原样、未知 268 拒绝；执行关联 Shell guard、签名/VM-only/生产/祖先断言/备份/清理合同与完整 release suite。
- `test_activity_reward_cost_catchup.py` 验证只读默认、显式 apply 与排空声明、调用一次幂等函数、零金额与逐日审计，以及错误脱敏；Linux VM 数据库与签名 Gate 证据单独记录，本机 mock 不替代真实验证。
- 新恢复敏感变更按最终 blob/mode 重新分类，未分类继续阻断；不新增任何恢复目录豁免或自动批准。生产独立授权后，旧实例排空再 catch-up 对账并刷新成本统计缓存。

## 官方 0.2.15 与平台目录迁移

官方目标固定 `3a6fd1c9db07203ca308aaba69e502bc1f35b307`，fork 使用 `0.2.15-baiyu` 和连续 profile 265（parent 264）。官方 `242_drop_platform_check_constraints.sql` 与历史 fork 编号冲突，只把新文件原始字节重编号为 `290_drop_platform_check_constraints.sql`；历史 SQL、profile 和 checksum 原样保留。

290 只移除用户平台配额与组合路由的两个平台白名单 CHECK。具体平台成员资格改由共享应用目录在 handler、service、repository 和 ent 校验；渠道监控 provider CHECK 表示真实探测能力，继续保留。Gate catalog 仍绑定 strip 后 SQL checksum，fork audit 登记原始文件 SHA-256，两者不混用。

265 的 VM validator、Gate/DR signer、自测与 bootstrap、生产 context/prepare、祖先断言、备份晋升与清理入口必须共同支持新 profile；264 及以前历史合同不回写，未登记 268 拒绝。恢复敏感 blob/模式仍需最终精确分类，新增 profile 不带来目录豁免。本地合并与静态测试不代表 VM Gate、签名 candidate、旧镜像兼容或生产部署完成。

执行 `test_profile265_release_contract.py` 与完整 release pytest，覆盖原字节重编号、历史合同、planner replay/checksum 冲突、VM 精确 version/parent/new_migrations、签名/备份/清理 admission 与未知268拒绝。平台专项 Go 与真实 PostgreSQL 集成需另行完成。


## 用户资金类型汇总与开票标注

- 执行 `backend/internal/service/admin_user_history_totals_test.go`、`backend/internal/handler/admin/user_activity_reward_history_test.go`，验证当前类型全部记录的条数和金额净合计不随分页变化，并发只合计数量，订阅/混合类型不混加；总充值与累计领奖原口径保留。
- 执行 `backend/internal/service/admin_user_invoice_test.go`、`backend/internal/handler/admin/user_invoice_handler_test.go`，覆盖站内金额标注的无币种合同、金额/日期/操作ID校验、幂等冲突、用户隔离、管理员授权、更正/作废事务与审计、作废原因和累计有效金额；不把标注当作余额变动或外部开票。
- 执行 `backend/migrations/user_invoice_annotations_migration_test.go`，覆盖两张新增表、索引、operation_id唯一约束、审计事件RESTRICT外键和voided_by显式非NULL。该测试是静态SQL合同检查，不能报告为实际PostgreSQL升级或数据库CHECK实跑。
- 前端执行 `UserBalanceHistoryModal.spec.ts` 和 `UserInvoiceAnnotations.spec.ts`，覆盖跨页与切换类型汇总、紫色已开票摘要、明细登记/更正/作废、加载失败、重复提交和用户切换过期响应隔离；并完成typecheck和生产构建。
- profile 266 为 `0.2.15-baiyu`、parent 265，仅追加 `291_user_invoice_annotations.sql`。执行 `test_profile266_release_contract.py` 及关联release测试，保留所有历史profile、SQL原始字节和checksum，未知268拒绝；Python/Shell和VM/signer/bootstrap/生产/祖先迁移断言/备份/清理入口成套接线。
- 新接线不继承历史恢复审阅豁免。最终提交按blob和文件模式重新分类，VM Gate、真实隔离PostgreSQL升级/恢复和旧镜像兼容另行完成，本地测试不证明生产部署成功。

## 官方 0.2.16 迁移与发布合同

官方 0.2.16 合并固定目标为 `4d9ac3e482106d2da3a39fe3e546d8d6801f1cc1`，按目标源码 VERSION 使用 `0.2.16-baiyu`。新增连续 pending profile 267，parent 266，`new_migrations=[292_group_i18n.sql,293_gemini_cached_contents.sql,294_gemini_cached_contents_channel_usage.sql,295_gemini_cached_contents_mutation_lease.sql]`。四项官方 SQL 仅按原字节重编号，293 建表先于 294/295；历史 266 保留 `0.2.15-baiyu`、parent 265 和迁移 291，全部旧 profile、SQL 和 checksum 不回写。Python/Shell、VM/Gate/DR signer、bootstrap、生产、祖先断言、奖励成本 postflight、备份和清理入口共同支持 267，未知 268 拒绝。恢复敏感最终 blob/模式继续分类，未分类变更保持阻断，不新增审阅豁免；本地合并与测试不代表真实 PostgreSQL 升级、VM Gate、旧镜像兼容或生产部署完成。

最低本地验证为 `test_profile267_release_contract.py`、`backend/migrations/profile_267_migrations_test.go`、关联 Group i18n/Gemini 缓存计费与租约回归、完整 release suite、修改 Shell 的语法检查及 `git diff --check`；真实新库/升级库/部分应用和旧镜像兼容另在适用 VM 阶段验证。

Vertex 健康探针执行 `upstream_health_probe_client_test.go`：Service Account JSON 与 API Key/Express 成功路径、缺失/无效凭据在发送前归为 `probe_credentials_missing`，非法区域仍归为 `probe_request_invalid`。`openai_gateway_chat_completions_test.go` 的结构化 400 回归同时覆盖 CN adaptive 原生 Responses `supported` 与 `unknown` Chat 转换，保留单次请求和正文形状断言。

`EditAccountModal.spec.ts` 同时验证官方自动重置卡默认值、阈值、保存及运行态保护，和 fork 上游绑定 OAuth/API Key 两种编辑模式、Spark shadow 的隐藏及白名单边界；不可编辑的旧阈值不得阻塞其他设置。`MonitorSettingsPanel.spec.ts` 验证新增 provider 时保留非空 `v1_cache_rate_source_groups` 映射，缺省映射规范化为空对象，原配置不被突变。


## 官方 0.2.17 与 profile 272 发布合同

历史登记profile `272` 的版本 `0.2.17-baiyu`、parent `271`、`new_migrations=[]` 保持不变；登记时未知273拒绝，现行273/274边界见下节。签名自测、停机奖励 postflight、migration 297/298/299 的祖先 manifest 校验、备份及清理入口均须接入 272。祖先 helper 仍逐项核对 schema、profile、parent、空新增迁移列表及 catalog checksum，不能只放宽外层 profile guard。

最低本地回归为 `test_profile272_release_contract.py`（实际 jq 校验设置 `SUB2API_TEST_JQ` 为 jq 可执行路径）、历史 profile 合同、完整 `tests/release`、变更 Shell 的 `bash -n` 和 `git diff --check`。新 profile 同时更新允许身份和下一个未知身份负例；既有版本、迁移和 checksum 断言继续冻结。本地验证不代表 VM Gate、实际数据库升级、恢复或生产部署完成。


## 上游账号表刷新性能与 profile 273

本节接续历史272登记；当前pending273为 `0.2.17-baiyu`、parent272，仅新增300健康历史非唯一索引，未登记274拒绝。历史profile、SQL原始字节/checksum及Gate身份不回写。`test_profile273_release_contract.py` 与全部历史profile/release测试验证执行入口闭包；变更Shell运行 `bash -n`。静态测试不能替代真实PostgreSQL升级、旧生产镜像兼容、签名Gate或生产发布。

- 健康：运行 `upstream_health_history_batch_test.go`、`upstream_health_confidence_batch_test.go`、`upstream_health_postgres_equivalence_test.go`。真实PG覆盖每Key最新24条、有界读取、同时间戳ID、软删/不存在Key、只对无持久历史回退extra；legacy精确聚合与原Go差分，保留JSON分类、24h/7d边界、最新非nil score及异常JSON失败；按精确JSON文本形状去重验证，不能让JSONB的1与1.0等价掩盖Go整数解码拒绝；计数边界ceil到PG微秒，latest/lastscore沿用旧SQL下界，固定时钟边界±100/900ns对照，并覆盖全部形状唯一的退化查询开销；distribution隔离无关legacy故障并保留CAS/恢复节奏。
- 质量及列表：运行 `account_list_quality_response_test.go`、`account_quality_candidates_test.go`、`quality_stats_handler_test.go`、`account_quality_shared_read_test.go`、`usage_log_repo_quality_single_pass_pg_test.go`。校验v5统计/评分/分页等价、NULL duration、重复错误、原始事实更正/删除、同请求筛选与展示复用、可选内联字段/full/lite兼容；普通失败200+unavailable、筛选失败503、完整计算后200/304及失败恢复。并行限制4、精确窗口/授权身份共享及独立取消/最后等待者取消均测试。
- Redis：`concurrency_service_test.go`、`concurrency_cache_integration_test.go` 和 `upstream_table_proxy_redis_test.go` 覆盖全页一个批次、去重与账号归属、部分失败、取消；不放宽请求调度硬约束。缓存5/30秒、TTFT15分钟回归独立执行。
- 迁移：`upstream_table_migration300_pg_test.go` 实跑索引定义、重复执行、历史SQL读写兼容；catalog分别核对原始文件SHA与strip后SQL checksum。仅新增索引，不修改旧表语义或数据。
- 前端：`AccountsView.upstreamManagement.spec.ts`、`UpstreamKeyEventsDialog.spec.ts`、`DataTable.spec.ts`、`replaceEqualDeep.spec.ts`、`useMinuteClock.spec.ts`、`formatNumberCache.spec.ts`，覆盖5/10/15/30秒、手动最多补一轮、同上下文失败保留与所选周期重试、换页/筛选立即清空旧行及总数且新请求失败不借旧数据显示选择导出、公开交互入口拒绝收尾、切页筛选换Key/卸载取消、旧响应隔离、详情暂停与关闭补一轮、无变化引用/单行变化、分钟时钟清理、虚拟滚动与移动content-visibility渐进回退。数值格式器缓存按locale与完整options区分，最多64个对象、不缓存数值结果，日期隐式时区不缓存。完成typecheck、lint、生产构建和最终浏览器功能/2分钟短稳定性；可选标准/4倍CPU性能测量分开记录，不冒充最终30分钟验证。
- 性能：如执行对照，冻结8afa2ffe47800773f781279e945bf95d6c2e1067，同机同DB/Redis、同事实与同负载各至少3次；质量重算采用同频率，披露基线测试适配。100/1000/10000账号、20/100分页、1/5/20管理员、质量筛选及后续页、依赖退化和网关并发均独立报告。P99不足1000样本不验收。保留SQL/扫描行/CPU/分配/锁/积压与浏览器trace到.tmp；实际达标、未达、未跑及fixture/真实联调范围明确分开。不得用延长有效期、降低刷新频率或省略判断换性能；本次不再追加长矩阵。

稳定接口和刷新合同见 `.wiki/03-模块指南/15-上游账号表刷新与质量统计.md`；原始压测记录不复制进长期Wiki。

本次最终交付以代码正确、判断等价、刷新稳定、最终构建及浏览器功能为要求；50ms/32ms/25%等原性能目标未完整达成，仅保留参考，不再阻挡交付或追加长矩阵。正式浏览器工具位于 `scripts/perf/upstream-table/browser/`（相对production-deploy skill），`smoke.js` 为功能入口，精确浏览器版本留证；CPU、原生滚动及30分钟工具为可选测量。未测、未达和旧构建证据的限制保持，不宣称完整矩阵或浏览器性能全部通过。


## 发布进程身份与构建依赖前置合同

停机排空与应用恢复运行 `test_downtime.py`、`test_production_release.py`、`test_supervisor.py`、`test_freeze_recovery.py` 和 `test_ssh_output.py`。以离线 Bash 时钟覆盖 389 秒请求、600 秒期限、601 秒才结束后的恢复、残留 worker、停止回执丢失、并发状态变化和 SSH 脱敏错误码。实测忽略 TERM 的只读探针硬截止，用真实 jq 区分旁容器和第二写者。验证 SSH 中继、退避、命令确认、双流分次读取和 EOF 后退出码共用截止时间，超时不重发并保留 claim。未知状态不得提前开放入口或开始迁移，失败不得强杀服务或回退数据库。签名资产、版本和恢复分类按最终提交另行复核。

备份自动清理运行 `test_backup_maintenance.py`、`test_backup_release_retention_clean.py` 和 `test_backup_release_retention_concurrency.py`。覆盖 295 已回退且 294 在服、候选顺序反转、其他同 profile 历史包、验签失败和核验期间槽位变更。证据不明或命中在服包时不得进入 apply。

发布 supervisor、插件 supervisor 与 finalization 共用 `release.process.process_identity`。Windows 使用完整 HANDLE 类型，在创建时间查询前后执行零等待检查，仅 WAIT_TIMEOUT 表示仍存活；已退出（包括退出码259）返回空身份，未知权限或查询错误阻断。Linux 保留 boot/start token，僵尸或不存在返回空身份，未知读取错误阻断。回归入口 `test_process_identity.py`、`test_supervisor.py`、`test_plugin_supervisor.py`、`test_finalization.py` 与 preserve 测试；真实 Windows 保留进程句柄验证不得被 mock 替代。

VM Gate v2、历史 Gate v1 的新执行与 VM-only 三入口共用 SHA 绑定的 `vm-build-common.sh`。固定 Docker Hub 官方 `docker.io/library/` 的 Node24、Go1.27.2、Alpine3.21、PostgreSQL18 四个镜像及 frontend `docker.io/docker/dockerfile:1.7`，旧镜像站声明即使 pinned ref 自洽也拒绝，各角色仅一次tag原字节index读取，以严格JSON/mediaType/4MiB检查及原字节长度/SHA派生root descriptor，再按digest独立复读逐字节核对；首tag不裁剪原生LF、不重排JSON，复读仅按独立预期长度识别工具额外LF；metadata禁止模板隐式加载任何blob，唯一linux/amd64子manifest仍按独立descriptor精确核验长度/摘要/mediaType及config/layer描述；恢复输入准备前完成一次实际 default/docker builder 的无 RUN solve，frontend 同 digest 执行，四来源都向 scratch 物化 `/etc/os-release`。有界 canonical proof 绑定 release/commit、Dockerfile/helper、五角色 digest、物化摘要和 builder/daemon/context 身份；三入口只消费已绑定 proof，候选前复核身份且使用相同 digest，不重复 solve 或解析 tag。新 manifest marker 使签名 Gate 强制验证完整 proof，历史无 marker 的签名不改写。`vm_build_docker` 合并两种 NO_PROXY 并保留父代理环境；无自动重试、切源、正式 daemon/global 代理改动或工具链降级。诊断仅固定码、阶段、角色、已知方法及 retry0；远端0700目录/0600日志，本地仅接收有界白名单 proof。回归 `test_vm_build_proof.py`、`test_vm_build_dependencies.py`、`test_cli_build_dependencies.py`、`test_vm_build_registry_proxy.py`、`test_build_dependency_preserve.py`、三入口合同及完整 release suite；真实 BuildKit 隔离矩阵由 `vm_build_real_integration.py` 驱动，覆盖物化、标签漂移、HEAD502、摘要/缺层/认证及身份漂移。依赖 solve 不证明包下载、应用编译、签名 Gate 或生产发布成功。新增恢复敏感最终 blob/mode 仍需独立精确审阅，不继承历史豁免。


官方镜像来源的独立登记由 `test_official_registry_source_recovery_review.py` 固定生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` → 实现 TARGET `3dcb4c0de414bfc2165b55722e22599287a20b80`，仅 `_OFFICIAL_REGISTRY_SOURCE_REVIEW_PATHS` 两个 helper 的 literal blob/mode，生产旧状态均不存在。负例逐项覆盖 blob、模式、删除、改名、BASE、旧对象存在及额外敏感路径，保持旧 BuildKit/Windows 和历史登记前缀不变；specialized 实际恢复、新 Gate 及最终生产验真仍必需，切源本身不触发 Full DR。

原始 index 解析另由 `test_raw_index_resolution_recovery_review.py` 固定生产 BASE `5deebb2929c2a694145cc2726e895f01c43d28c1` → 实现 TARGET `32aeb69419151beb04610e7ae4452b955c17bf3e`：`_RAW_INDEX_RESOLUTION_REVIEW_PATHS` 仅接受旧状态不存在的 `release/vm-build-common.sh`，新对象 `100644:789b66786b903716d2756b328891688e193ebf33`，理由 `reviewed_raw_index_resolution_changed`。初始承诺由 tag 原字节派生，同仓库 digest 独立复读逐字节确认，不冒称独立 tag-header descriptor；历史登记不回写。literal 负例拒绝未来 blob、mode、delete、move、BASE 及额外敏感路径；完整最终测试、specialized 真实恢复、新候选、新签名 Gate 与生产验真仍必需，不因此重做 Full DR。

## Windows 发布状态快照

应用、插件、VM owner 和后置完成的可变 JSON、hash、字节 snapshot 共用共享删除读。Windows 原生安全替换保留旧备份，首次创建不覆盖竞争目标，POSIX 原合同保持；成功后核对目标与备份，失败保留可用对象并区分提交前/后。真实多进程覆盖 held reader、状态观察、备份清理和首次创建竞争；普通不共享删除读者、权限及中间态错误仍失败封闭。新 runner 完成见证绑定 release ID 与同次 terminal 原字节，status/wait/verify-result 对缺失、损坏、漂移和提交后失败一致拒绝成功；历史证据不回填。回归入口 `test_windows_atomic.py`、`test_replaceable_state_readers.py`、supervisor/plugin_supervisor、VM lifecycle/finalization 与完整 release suite；模拟错误不冒称真实系统故障。源码和密钥、签名、归档不通配改读，candidate 哈希保持分块。恢复敏感最终 blob/mode 仍须独立精确审阅和新 Gate，不复用失败发布。

## Profile 275 与官方 0.2.18 最低回归

- `test_profile275_release_contract.py` 与 `profile_275_migrations_test.go`：全部历史 profile/SQL 不变、302 原字节重编号、274 快照仅 pending302、更旧快照保留301→302顺序和 coordinated_restore；275 历史精确版本/parent/new_migrations、继承断言和停机；当前未知 277 拒绝。
- 调度母本与 fork Redis v2 revision 隔离、上游字段/优先池保留、模型限流写时复制。
- Anthropic 兼容流与 Gemini native/messages/chat 断连后仍按已观测 usage 记账，但缺失完整终止/读取/客户端输出证据不得生成有效缓存保护样本。
- 全平台 HTML/JSON Cloudflare1010不惩罚账号或绑定Key；真实认证403继续处理。
- Vertex配额创建/保存/展示、普通与上游账号筛选scope隔离、派生账号编辑不回放quota运行态。
- 完整release pytest、Go普通与unit-tag全量、Vitest/typecheck/lint/build，以及修改Shell的语法检查。最终敏感blob未审阅时正式Gate保持阻断；本地合并与回归不等于VM或生产成功。


### 可选图片工具与分组策略

profile 276 / migration 303 的创建、更新省略保持、复制、默认值、认证缓存失效及页面回填须回归；test_profile276_release_contract.py 绑定 275 历史不变、276 全入口可用与未知 277 拒绝。普通工具往返、孤立输出和仅续接 ID 在禁图组/清理组不得误报图片 403/503；图片接口、模型、明确选择及确认图片历史仍执行权限。native/namespace/function、auto/none/required 混合及 allowed_tools 不扩大权限；覆盖 HTTP 流式/非流式、Lite、WS 继承/重连、多候选原请求不变、图片并发释放，以及普通上游错误不被图片错误覆盖。稳定契约见 .wiki/03-模块指南/16-可选图片工具与分组策略.md；实际 sub2api-dev 与签名 VM Gate 独立验收，不以本机后端替代。

图片解析与 WS 模型准入交界回归：顶层规范 `model` 重复只允许解码后严格同值的字符串（含 Unicode 转义同值）；冲突值、类型错误、大小写变体、嵌套及工具重复保持拒绝。覆盖 passthrough/dedicated 的首帧与后续帧、1008 关闭及拒绝帧不得到达上游；不重排既有安全校验，不放宽独立请求级模型映射规则。

### 可信度探针采样策略 profile 278

profile 278 为 parent 277、版本 `0.2.20-baiyu`，无 SQL migration。`test_profile278_release_contract.py` 必须绑定所有 Python/Shell 发布入口、VM validator、Gate/DR signer、备份及清理入口；277 的 migration 304 及旧 profile 合同保持不变。无行为基线时 OpenAI 全部采集 distribution，其他平台只更新独立最近协议证据；通过审核和留出验证后，OpenAI 每十个既有探针位置恰有一个 behavioral，其余九个 distribution，其他平台开始计入 behavioral。排程位置必须按系列和区块稳定复现，失败不补发，单请求不能重复计样。旧 JSON 的序号、已采样行为、128 distribution 窗口和在途 lease 不得重置；协议证据不能挤占行为样本容量。回归覆盖旧 JSON/重启、identity 变化、lease 竞争与不可改写方法、90:10 分块及位置打乱、无基线 UI 隐藏门槛和有基线 UI 显示门槛。稳定行为见 `.wiki/03-模块指南/17-跨平台上游可信度探针.md`。

### Chanshui 与 ModelTrace 参考库 profile 279

profile 279 为 parent 278、版本 `0.2.21-baiyu`，不新增 SQL migration。回归必须确认 Chanshui 参考库固定来源为 `kiss-kedaya/chanshui@2e23eeac864a7c7f5cb0fe0574215c903cd7a7f7`，ModelTrace 数字参考库固定来源为 `xqy2006/ModelTrace@6cd4a8ff0f3f4e49d6d6969dd2fbadfa1569fde2`；资产随版本内置且运行时不联网更新。Chanshui 对每个精确标签使用三条挑战形成六维特征，ModelTrace 固定三挑战请求 292／308／324 个数字，按来源 55% 完成规则分别至少接收 161／170／179 个有效数字（80 只是通用下限）；验证标签覆盖分别为 34 和 18 个模型。

定向回归覆盖：精确挑战文本、不注入健康填充/Claude Code system/固定温度、2,048/4,096 输出预算、SSE/JSON 空白一致性、空回答和失败不采样、截断/拒绝/内容过滤不生成参考特征；重启与幂等完成后每十次仍为九次分布一次参考。只有最新完整三挑战区块可排名，失效或新块开始时不复用旧排名。已有参考排名的整体状态为 `reference_only`，不再误报无基线；旧分布融合语义和健康调度边界不变。数字评分使用固定源 Python 实现的三输出 fixture 对照，不把候选概率作为身份概率。

验证平台/模型精确匹配、无近似别名回退、三条挑战组成一个评分窗口、错误/协议不兼容样本不污染窗口、原始回答不落库。管理输出只能展示参考候选和相对分数，不得表达身份概率或可靠 match/mismatch。明确检查 `gpt-6-sol` 命中不意味着 `gpt-6.1-sol` 命中。对 profile 279 原实现的历史回归须确认行为挑战仍与健康探针共用请求。当前独立采样合同见下方。必要的回归包括 `chanshui_behavioral_test.go`、`modeltrace_numeric/scorer_test.go`、`upstream_confidence_fingerprint_test.go`、探针调用路径和 `test_profile279_release_contract.py`。稳定行为见 `.wiki/03-模块指南/17-跨平台上游可信度探针.md`。


### 统一跨平台可信度推断 profile 280

profile 280 为 parent 279、版本 `0.2.22-baiyu`，无新增 SQL migration，历史 279/278、288/304 原字节与校验值不变。对外 `health.confidence_summary` 替代旧 distribution/attribution 字段，前后端协调发布；内部样本与分布算法继续保留，原满额 128 窗口不重采。旧 Claim/Finish/清理写者不得与新版混跑。

固定时钟与样本验证：权重分布3、数字2、行为1，仅通过门槛的方法有有效权重；数字封闭集首名支持度0.80及首/次差0.65、行为余弦0.88及首/次差0.03的恰好/前后边界；数字relative_fit不参加门槛，不把任何分数或权重称为模型身份概率。数字/行为两完整不重叠轮同候选才确认，旧JSON、重复完成、滑窗重读、GET和时间推进不得凭空确认；新系列、身份、基线或规则变化重新验证。

统一摘要覆盖collecting/insufficient/match/suspected，单一方法、意见一致和有效冲突；总有效权重至少3，合格分布可单独结论，无分布时必须数字/行为各自两轮后同候选，单参考方法不足，reference共识的inference=true；冲突返回insufficient，target/effective不同以target_model_mismatch拒绝身份推断；只有分布允许other。无精确平台/模型/协议条目不得借用相似模型。页面只显示一套摘要和方法证据，旧对外字段缺失是明确协调接口变更；协议证据、健康和调度保持独立。

来源登记须区分Chanshui数据入口与实际行为画像来源：data_ref/probe_v3e_snapshot.json记录@bazaarlink/probe-engine/openruterati的2026-08-07 benign-ladder生产聚合画像，34条无原始分组；ModelTrace另有18模型648数字样本。没有跨方法独立联合验证，3/2/1为工程默认。运行时固定资产，不联网更新。最低定向回归包括统一summary、两轮状态、原fingerprint/distribution、管理响应/前端健康格及test_profile280_release_contract.py；发布前再按正式Gate范围执行完整验证。

### 独立可信度采样

健康探针发送短验答并保持 30 秒预算。定时任务在入队和发出前检查近期业务成功，手动接口前端保留 40 秒等待。可信度按账号类型、有效模型和协议匹配精确基线，缺基线只执行健康探针。验证独立后台任务每 30 秒最多两个 Key、忙时跳过、到期顺序、跨实例租约竞争和取消。分布/行为/数字轮换继续使用已有序号，单次采样最多一个上游请求，可信度错误只写采样证据。

验证按有效绑定账号平台使用两类定时探针共用的间隔，覆盖不同平台的到期差异、全局回退、健康探针入队和发出前复核、可信度采样选择和领取、手动健康探针。验证管理接口接受 60–3600 的整数秒、拒绝无效值、旧客户端省略平台映射时保留现值，显式提供时替换全部覆盖，空对象恢复全局间隔。

验证保存 `confidence_probe_timeout_seconds` 的默认 60、整数 30–90、非法值原子拒绝、旧客户端省略保留、热更新及原 Sol 不随其他设置变化。覆盖超过旧 30 秒仍成功、超过配置预算超时、响应头前/首字前/首字后失败，以及健康状态和调度反馈隔离。账号摘要区分无适用基线、超时配置无效或读取失败、缺少凭据和无效地址，页面按账号结果展示实际方法。PostgreSQL 验证领取、到期与租约恢复。

### 可信度数字 bank 来源更新

数字 bank 接入固定 `Ikaleio/lm-detector@e0472890bea827d15ca883636a77d4c10bbe843b` 的 `data/unified_bank.json`，原文件 SHA-256 为 `06397f4ed64911abab9f3b05843f5e87fc92057040aa9aa43bc6f16eb242b1aa`，库内 `reference_sha256` 为 `2adbac82431b55acfe43ca2f30ac1f493e74d34dab8168fae9b07ace56217e10`，闭集有 76 个标签。压缩后评分 JSON 保留候选来源和采集条件，仅省略算法不使用的频率参考数组。解压 SHA-256 为 `5245d38e662a2742e2075e1a89e9b66866cb29dd803d4954e6f80cd5a092e1ac`，gzip SHA-256 为 `4e108aaf46b510cb93d65d95f921fc51ca7c29c7d927d68cf59e6b6eff2bc633`。Chanshui 固定行为基线 `2e23eeac864a7c7f5cb0fe0574215c903cd7a7f7` 的 34 条画像不变；其 75 项数字库是 lm-detector 的子集，不能重复合并。不得混入 ModelTrace v6 `absolute-dominance-v6-bank`。

最低回归运行 `modeltrace_numeric/scorer_test.go` 和 `lm_detector_numeric/scorer_test.go`，验证来源/内置 SHA、schema、候选覆盖、`robust.model_order` 一一对应及 `calibration` 键 `1`/`2`/`3`。对完整新闭集使用 lm-detector 同源 JavaScript scorer 固定样例比较排序、分数和支持度；旧 18 模型校准值不得沿用。覆盖 `gpt-6.1-terra` 和 `gpt-6.2-sol` / `gpt-6.2-astra` 精确命中、`gpt-6.1-sol` 缺少精确数字基线时保持 unknown、七个显式 Claude 标点 alias、日期版 Haiku 的旧库回退、平台/协议适用性及新数字排名零融合权重。验证数字基线升级只清除数字方法样本和序号，保留行为样本、协议证据和全局序号，并拒绝过期数字 lease 完成。更新无 SQL migration，不需新增 release profile；若后续以 pending profile 288 发布，需在发布前验证 profile contract digest 覆盖所有实际 Gate、部署、备份及 DR 入口，286 legacy fallback 不替代 288 合同。上游仓库 MIT 文件和 Chanshui 第三方声明须随来源记录；模型 API 输出的再分发授权仍为未核实，不因代码许可证而推定已清权。


### 官方 0.2.19 合并与 profile 281

当前 profile281 为 `0.2.19-baiyu`、parent280，只新增原字节重编号305/306；历史profile与SQL不可变，未知282拒绝。运行 `test_profile281_release_contract.py`、全部 release suite、Go migration合同、变更Shell的 `bash -n` 及真实jq祖先manifest正负例。隔离PostgreSQL验证305/306执行、约束和重复应用；不将本地测试替代正式Gate或生产验证。

- 权限和计费：scoped admin key签名/范围/路由/step-up授权回归；fork未声明管理路由默认拒绝。图片按次计费与 `strip_optional_image_tools` 同时保留，鉴权快照schema升26，旧缓存失效。
- 账号与前端：受管目录sync回调、Grok诊断代次、编辑字段白名单、Key生命周期、Group表单图片计费、账号列表ETag/缓存未知/TTFT；类型检查和production build。
- 转发和调度：共享buffered Responses的模型审计、TTFT和原始缓存证据；DeepSeek `prompt_cache_hit_tokens`字段存在性/显式零/类型错误/优先级；Gemini固定缓存账号重试和终态；缓存快照3秒后台预算与5/30秒合同不变；监控SSE兼容和超时结果落库、Sol deny例外回归。
- 可信度登记核对：实际入口为 `LoadConfidenceFingerprints`；service的state/probe覆盖集中于 `upstream_confidence_fingerprint_test.go`，管理摘要/JSON/ETag覆盖为 `upstream_management_distribution_test.go`。仓储sqlmock/SQLite测试与真实隔离 `upstream_confidence_fingerprint_postgres_test.go` 分别执行，覆盖lease竞争、CAS、轮换与重启读取；不得把模拟数据库结果写作PostgreSQL通过。


## 用户默认分组倍率与 profile 282

| 范围 | 最低回归合同 |
| --- | --- |
| 倍率解析和旧认证快照 | `user_group_rate_repo_test.go`、`user_group_rate_resolver_test.go`、`api_key_service_effective_rates_test.go`：单组>用户默认>分组普通倍率；0明确免费、NULL层级回退；默认值变动无需清除全部组覆盖，旧认证快照不得覆盖当前数据库真值，原始配额计量/利润豁免不变 |
| 请求级倍率快照 | `billing_rate_snapshot_test.go`、`openai_gateway_ws_group_pricing_test.go`、`grok_media_slots_test.go`：仅确认无覆盖时采用分组倍率；读取失败可重试；异步结算沿用准入值；WebSocket 按轮计价，视频按任务保存倍率并验证身份 |
| 管理员保存与界面 | `admin_user_group_configuration_test.go`、`user_default_group_rate_request_test.go`、`usersDefaultGroupRate.spec.ts`、`UserAllowedGroupsModal.spec.ts`：省略/NULL/0/小数、有限非负校验，用户字段+默认+倍率+分组授权单事务成功或全回滚；界面空值沿用、有效预览，重置保留RPM及权限，中文英文完整 |
| 跨实例失效 | `user_group_rate_cache_test.go`、`user_group_rate_invalidation_outbox_repo_test.go`、`user_group_rate_invalidation_test.go`：专用topic、确认订阅后重连清理、迟到loader不回填；发布失败保留outbox、成功后按user/revision删除，有界批次、取消/停止；旧认证语法不变 |
| 迁移真实语义 | `go test -tags userdefaultpg ./migrations -run TestUserDefaultRatePG -count=1`：独立随机schema执行277+307，307重复安全、存量不变、约束/NULL/0/95、同事务rollback、倍率与RPM触发范围、group shadow、父删除、identity不复用及真实锁屏障并发ack；必须显式隔离DSN，缺失直接失败 |
| 发布历史与执行闭包 | `profile_282_migrations_test.go`、`test_profile282_release_contract.py`及历史profile/release专项：282同版本0.2.19-baiyu、parent281、只增307，357旧SQL与全部历史profile逐项冻结；历史282合同由283继承；current-only283、未知284拒绝；真实Bash/jq、planner checksum、祖先297/298/299/301、downtime/停旧写者/coordinated_restore。保留敏感blob审阅边界，登记不是VM Gate/生产通过证据 |


## 官方 0.2.20 与 profile 283

| 范围 | 最低回归合同 |
| --- | --- |
| 原字节重编号 | `profile_283_migrations_test.go`、`test_profile283_release_contract.py`：308原字节等于固定官方249 blob；raw SHA与strip checksum独立登记，旧SQL/profile/checksum逐项不变，fork历史249保留 |
| 增量发布身份 | profile283为0.2.20-baiyu、parent282、唯一新迁移308；282转历史精确保留，历史278同版本不改，current-only仅283、未知284及畸形输入拒绝 |
| 发布闭包 | 所有Python/Shell/VM/Gate/signer/备份/DR/cleanup枚举一致；祖先297/298/299/301真实jq接纳精确283且拒绝父级/迁移/schema/checksum漂移，保留downtime/停旧写者/coordinated_restore；变更Shell执行bash -n |
| 既有扩展 | 保留用户默认倍率与独立outbox、管理员密钥、图片计费/可选图片工具、代理组、缓存保护和可信度摘要的已有专项；合并最终树执行完整release suite和应用定向回归，不以registry登记代替真实PostgreSQL/VM Gate/生产验真 |

| 认证合并边界 | `auth_registration_policy_merge_test.go` 及 Auth/OAuth-email/Gmail/blacklist 专项：新建预检只处理 Gmail 与精确黑名单，域名限量首账号语义不被严格白名单提前覆盖；普通注册及 OAuth 创建使用既有原子 guard，已有登录与邮箱绑定边界不变 |
| 图片与流式合并边界 | 图片尺寸所有轮次先于 proxy quarantine fail-open，保留 fork image cost/known-only、fixed retry、capacity target 与保护 sticky；Anthropic native Chat/Responses 缺终止事件报告 incomplete，usage 结算与非 warm 证据分别保留 |
| Responses 预检测量隔离 | `TestOpenAIResponsesOrphanPrecheckLargeEscapedContent` 在独立测试进程保留零分配断言，覆盖定向重复运行及完整 service unit；子进程超时和失败向父测试透传，不修改官方生产预检 |

## 分组模型白名单拒绝明细

| 范围 | 最低回归合同 |
| --- | --- |
| HTTP 准入与安全元数据 | 白名单关闭、命中和拒绝；JSON、路径、查询参数、multipart 与重复模型候选；记录实际被拒模型和当次校验分组；保留 404，模型长度和控制字符有界，不保存请求正文或凭据 |
| WebSocket 轮次 | 首帧和后续轮次拒绝；此前成功或上游失败后拒绝不沿用账号、上游模型、状态、错误或延迟；使用定制后的实际分组，同一次拒绝只写一条 |
| 日志和统计 | 明确 metadata 构造日志，不依赖被禁用的 ingress 响应捕获；仅 model_not_allowed 写入既有队列，其他入口拒绝保持跳过；request/client/client_request/business-limited 分类排除 SLA 与上游故障统计 |
| 精确查询和页面 | reason=model_not_allowed 与 excluded 视图、分组、模型和时间组合；未知原因返回 400；默认错误视图不变；主错误请求页及运维明细入口可选、清除、翻页和加载，中英文键完整 |
| 兼容边界 | 复用日志表和原队列、留存、丢弃监控，不新增 migration/profile；原入口聚合可按 model_not_allowed 筛选；历史聚合不猜补模型及分组；类型检查、相关 Vitest、前端生产构建，正式 VM Gate 与生产发布另行验证 |

## 官方 0.2.21 与 profile 284

固定官方目标为 `530c5e3a4f9c73ca2b0881191d0ef8e0d82c5484`，fork 版本 `0.2.21-baiyu`。新增 current pending profile `284`，parent `283`，Gate schema 2，`new_migrations` 精确为 `309_add_usage_logs_api_key_cost_index_notx.sql`、`310_openai_cache_write_ttl.sql`。官方 249/250 原字节仅重编号；309 保留非事务后缀与无效索引重试清理，310 增加 OpenAI 30m/12h 缓存写入 token 和四个定价表的 nullable 12h 单价。

历史 283 及此前全部 70 个 profile、359 份 SQL、checksum 和精确恢复审阅保持不变；不得复用旧 279 的同名版本合同。所有 Python/Shell/签名/备份/清理入口追加 284、拒绝未知 285，正常 prepare/VM validator 仅允许当前 284。保留 downtime、migration 301 停止旧写者与 coordinated_restore，不增加恢复豁免。最终敏感 blob 仍需重新分类，本地合同测试不代表真实数据库升级、VM Gate 或生产发布。

最低回归包括 `test_profile284_release_contract.py`、`profile_284_migrations_test.go`、migration runner 非事务/无效索引清理、缓存 TTL 写入与定价 roundtrip、真实 jq 祖先断言和完整 release suite。历史 Responses orphan 分配测量隔离已由目标内官方 `2273a5d63` 完整覆盖，测试归官方维护，保留原 fork 提交历史。

本轮WS回归须区分官方semantic/visible TTFT用户统计与保护可见输出证据：adapter不从FirstTokenMs反推FirstTokenAt，仅frame wrapper的visible mark可生成保护首字；reasoning-only成功终止不产生保护样本。OpenAI 30m/12h缓存分桶仍组合保留CacheUsageEvidence、上游归属及显式用户0%计费与配额边界。

## 官方 0.2.22 与 Profile 285

本轮固定官方目标为 `15871f904056f548dd874a1d069ffc6cdf777b78`，fork 版本为 `0.2.22-baiyu`。当前 pending Profile `285` 的 parent 为 `284`、Gate schema 为 2，新增迁移严格按顺序为 `311_group_force_openai_ultrafast.sql`、`312_group_usage_rollup_nonblocking_build.sql`。官方两份 `251_*` 仅原字节重编号；311增加按模型能力门控的强制 Ultra Fast 开关，312使分组日汇总重建登记与发布短锁化，保留无效化水位和过期下界。

全部71个旧 Profile、361份旧SQL、既有checksum与精确恢复审阅保持冻结；历史284仍为 `0.2.21-baiyu`、parent283、只新增309/310。Python、Shell、VM validator、Gate/DR signer、备份和清理入口同步接纳285、拒绝未知286，普通prepare与VM验证仅允许当前285。保留downtime、迁移301停止旧写者与coordinated_restore合同，不新增恢复审阅豁免。Go构建及fork VM依赖pin随官方统一为 `1.27.4`。

最低回归包括 `test_profile285_release_contract.py`、`profile_285_migrations_test.go`、Ultrafast与分组日汇总回归、真实Bash/jq祖先manifest正反例、完整release suite与修改Shell的 `bash -n`。本地回归及登记不代表真实PostgreSQL升级、旧镜像兼容、签名VM Gate或生产部署已完成；未来发布仍按最终blob/模式重新分类。

### 0.2.22 语义合并回归

- 上游编辑：`upstream_account_edit_policy_test.go` 与 `EditAccountModal.spec.ts`覆盖透传模型过滤在上游入口编辑与清除、普通入口保存其他字段时保留既有只读配置，继承凭据和运行态继续排除。
- 调度与认证：`scheduler_snapshot_group_lifecycle_test.go`覆盖新值快照路径的父上游权威开关及查库失败关断；认证快照版本同时覆盖UltraFast及fork图像/隐私字段，旧版本失效。
- 计费与缓存：保留显式0%、quota_meter_cost、上游成本和缓存TTL；CacheGuard/证据冻结专项覆盖成功终止和可见输出，官方keepalive不生成虚假warm证据。
- 统计清理与倍率：`dashboard_aggregation_group_usage_test.go`覆盖非阻塞分组汇总与独立用户覆盖门、全分区覆盖不足拒绝DROP、覆盖状态先于分区取锁及任一锁失败不DROP；`user_group_rate_repo_test.go`与`user_group_rate_repo_sync_test.go`覆盖百分比/RPM独立清除、失败回滚、去重和调用方Ent事务。

- Windows cgroup路径测试：目录穿越始终验证，仅创建符号链接返回权限错误1314时跳过链接子用例；Linux原断言保持，不能将Windows跳过解释为Linux已验证。

缓存 WS 逐轮入口执行 `upstream_cache_usage_ws_seed_test.go`：首帧缺可靠会话或非文本后，后续合格文本轮次须在真实 frame write 前取得 admission 并记录一次完成；覆盖嵌套 response 图片资格、握手头优先、正文会话不跨轮泄漏、同轮重试身份与换桥 failover 继承、后续 trial/newAllocation 清理。保留既有 WS 完成冻结、独立轮次诊断和保护预算回归。

## 管理后台四页加载与数据新鲜度

| 范围 | 最低回归合同 |
| --- | --- |
| 快照 | `snapshot_cache_test.go` 覆盖同键共享、取消单个等待者、刷新失败保留、后台并发上限、手动刷新及清缓存后拒绝旧结果写回。使用限定权限的管理密钥校验快照隔离。 |
| 更新时间入口 | 四页通过信息图标查看最近成功时间，刷新失败后仍可查看原时间。仪表盘按当前分布或排行榜页签显示时间。用户管理的桌面端入口随可见统计列移动，窄屏入口在刷新旁。验证鼠标悬停、键盘与首次触屏点击。 |
| 使用记录与仪表盘 | `UsageView.spec.ts`、`DashboardView.spec.ts` 和 `dashboard_handler_cache_test.go` 覆盖首屏、翻页、切换筛选、分桶切换、成本开关兼容及仅有人工成本的日期。使用记录汇总的业务和托管统计共享用量扫描，独立汇总运营账本。 |
| 上游看板 | `UpstreamDashboardView.spec.ts` 与 `upstream_cost_reporting_integration_test.go` 核对卡片与分区详情的窗口截止、仅有探针成本的配置、托管去重、历史归属及错误去重。验证筛选下推和页面不可见时停止自动刷新。 |
| 用户管理 | `UsersView.spec.ts`、`UserPlatformQuotaModal.spec.ts`、`user_platform_quotas_handler_test.go` 与 `user_repo_sort_test.go` 覆盖列按需加载、批量额度读取权限、窗口归零、今日与近 30 天平台消费在分页前排序，以及编辑时读取当前数据。 |

使用现有索引进行 PostgreSQL 金额和排序对账。按相同筛选、时间窗和样本记录冷缓存与快照命中的请求数、首屏及完整加载 P50/P95。

## 上游运营调用成本与 Profile 290

| 范围 | 最低回归合同 |
| --- | --- |
| HTTP 采集与持久重放 | `upstream_operational_cost_test.go` 验证每次协议尝试、多行事件、分帧用量、部分用量按实际模型与倍率计价、HTTP 403、502、503 无用量时按零入报表、保留诊断、发送前取消、验答失败、DeepSeek Flash 别名峰谷成本与持久重放。`upstream_operational_cost_usage_test.go` 对照网关的缓存、图片和推理用量口径。数据库写入失败后的补记沿用原尝试 ID。`upstream_health_probe_client_test.go` 验证已绑定的自适应 DeepSeek 账号按 Responses 能力选择短健康探针的首个协议。 |
| PostgreSQL 归属与对账 | `upstream_cost_reporting_integration_test.go` 验证只有探针的渠道仍有成本、托管流水只计一次、用户 1 普通 Key 仍属业务、诊断性零成本与 `no_charge` 明细、历史 DeepSeek Flash 只读补算的范围和金额，以及卡片、详情、趋势和全站统计的美元金额一致。 |
| 批量图片结算 | `batch_image_settlement_test.go` 与 `batch_image_usage_outbox_postgres_test.go` 验证合同基价独立于用户折扣，用户余额、批次状态、事件和统计待写记录原子保存，捕获失败全部回滚，并发重试只结算一次，旧版已经扣费的批次可继续补记。 |
| 第三方合同计量 | `operational_supplier_pricing_test.go` 和 `upstream_operational_cost_test.go` 验证实际计量单位、供应商金额优先及原币诊断证据。报表只累计有美元依据的第三方金额。 |
| 管理报表 | 验证预览、切换与回退，零收入毛利率缺失、运营零成本明细、历史待归属和只含额外成本的日统计。全站日级额外成本与小时趋势分别核对，执行前端定向回归及生产构建。 |
| 发布和覆盖 | Profile 290 继承 289，版本为 `0.2.26-baiyu`，新增 `314_upstream_operational_costs.sql`。先采集后切换，历史只按发生时的证据归类或补算。发布后使用相同 24 小时窗口核对实际尝试、计价金额、额度消耗和零成本诊断明细。 |

## 官方 0.2.29 与 Profile 294

- `test_profile294_release_contract.py` 核对版本、父级、空迁移列表、未知 profile 拒绝和 Go 1.27.5 构建依赖。历史 293 与迁移 316 沿用独立合同回归。
- 后端执行 `TestGPT63*`、`TestGPT62*` 及 Responses/Chat/Messages、WebSocket 逐轮模型与策略相关测试。覆盖 GPT‑6.3 Persistent 上限与拒绝时机，以及 fork 账号映射、图片并发与缓存用量归属。
- 账号管理执行自定义端点服务档位、额度重置、`upstream_account_edit_policy_test.go` 与三种账号编辑 Modal 的测试。覆盖官方单窗选择、派生账号继承字段与白名单、运行态剥离和前端类型检查及构建。

## 官方 0.2.30 与 Profile 298

- 官方目标为 bbdd6de93857a7c3c1a678488f9a963ba4406896。执行 test_profile296_release_contract.py 与 test_profile298_release_contract.py，验证 317、318 顺序及 297、298 的版本、父级和空迁移合同。
- 运行网关、调度快照、Responses、WebSocket、账号管理和前端账号编辑回归。核对 video_read 直连资格、多轮预留与分轮计价、蓝绿结算交接、非流式断连、派生账号白名单、支付结果标题和静态资源重载。

## 官方 0.2.33 与 Profile 302

- Profile 合同执行 `test_profile300_release_contract.py`、`test_profile301_release_contract.py` 和 `test_profile302_release_contract.py`，核对当前及历史版本、380 项迁移目录、328 与 329 的顺序及 329 续办。`TestImageSize8KNativePostgres` 在独立 PostgreSQL 测试库验证 8K、视频例外、非法尺寸与既有 `NOT VALID` 行。
- 发布清理用 `test_errexit_family_guards.py`、`test_production_space_clean.py`、`test_production_capture_clean.py` 和 `test_cli.py` 核对按消费时间保留最近三份、并列和未知时间的保护、mtime 保护线、无引用镜像范围、Buildx 集合漂移、`--details` 仅限预演及同一计划的脱敏明细。apply 复核身份与计划，现场释放量另按实际可用空间验收。
- 发布后抽验用 `test_postrelease_business.py` 和 `test_postrelease_business_failures.py` 核对单次查询、首尾身份和维护状态、SQL 失败分类及脱敏、无部分结果和退出码。`test_release_report.py` 核对生产机停写回执的同机计时、控制端入口开放区间、不同时钟偏移、回执缺失或倒序时的回退及旧报告来源标记。离线夹具和隔离数据库各自记录覆盖范围。
- 流式转发交叉验证先心跳后切换、开始输出后终止、断线用量和图片零计费，覆盖 Responses、Messages、Chat、HTTP bridge 逐轮重放和现有加密历史恢复。
- 上游管理覆盖派生账号编辑白名单、Codex MIME 输入能力归一、OAuth 重授权、创建与编辑数值输入、批量负载因子清除和账号用量自动刷新。管理员限定 Key 覆盖 Claude 重置查询权限及账号范围。
- 交叉回归覆盖 `TestGeminiNativeGroundingResponseModelBilling` 的低价、免费和未配置分支，`TestAntigravityStreamCumulativeUsage` 的累计计费与缓存原始证据，`TestCallProvider_BasePath` 的智谱版本边界，`TestOpenAIEncryptedHistoryTargetsAreConsistent` 与 `TestOpenAIEncryptedPendingAttributionFollowsTerminal` 的单项匹配和跨线程终态，`TestResponsesAccountMappedGPT62SuffixAppliesGroupPolicyOnce` 的后缀映射。
