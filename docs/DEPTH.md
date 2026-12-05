# 工程深度与模块隔离登记

- 项目：餐饮核销推荐正交实验分流与流量互斥熔断引擎（`coupon_ab_breaker`）
- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 形态：纯后端（CLI + ThreadingHTTPServer API）
- 持久化：SQLite WAL（`src/coupon_ab_breaker/core/exp_store.py`）
- 主业务流：餐饮推荐实验流量请求 → 正交分层分桶分配 → 规则优先级裁决 → SRM 与 CUPED/IPS 评估 → 自动熔断切回对照组 → 对账裁决单

## 功能模块

| 模块 | 职责 | 边界与输入输出 | 核心文件 | 测试 |
| --- | --- | --- | --- | --- |
| M1 `layer_topology` | 正交层与互斥域配置管理、最大余额法 10,000 桶精确守恒切分、乐观锁版本控制 | 输入权重清单与期望版本号；输出连续互不重叠分桶配置与拓扑指纹哈希 | `src/coupon_ab_breaker/layer_topology/__init__.py` `src/coupon_ab_breaker/layer_topology/contracts.py` `src/coupon_ab_breaker/layer_topology/allocator.py` `src/coupon_ab_breaker/layer_topology/service.py` | `tests/test_layer_topology.py` |
| M2 `ortho_hasher` | 基于独立层盐值的 SHA-256 确定性正交分桶、版本变更缓存失效、跨层正交独立性卡方检验 | 输入用户与层标识；读取 SQLite WAL 拓扑与熔断状态，输出分桶路由与正交核验报告 | `src/coupon_ab_breaker/ortho_hasher/__init__.py` `src/coupon_ab_breaker/ortho_hasher/contracts.py` `src/coupon_ab_breaker/ortho_hasher/hash_router.py` `src/coupon_ab_breaker/ortho_hasher/service.py` | `tests/test_ortho_hasher.py` |
| M3 `mutex_arbiter` | 同层互斥与黑/白/灰名单规则顺序无关优先级裁决、半开时间窗归因校验、熔断态强制回退对照组 | 输入流量请求上下文与定向规则；输出持久化分流回执与归因裁定 | `src/coupon_ab_breaker/mutex_arbiter/__init__.py` `src/coupon_ab_breaker/mutex_arbiter/contracts.py` `src/coupon_ab_breaker/mutex_arbiter/arbiter.py` `src/coupon_ab_breaker/mutex_arbiter/service.py` | `tests/test_mutex_arbiter.py` |
| M4 `srm_watchdog` | 实验流量样本比例失配（SRM）卡方检验、纯标准库正则化不完全伽马 p 值、空流量与零转化除零保护 | 输入各组曝光与核销观测或实验期日志；输出卡方统计量、p 值及显式空态诊断码 | `src/coupon_ab_breaker/srm_watchdog/__init__.py` `src/coupon_ab_breaker/srm_watchdog/contracts.py` `src/coupon_ab_breaker/srm_watchdog/chi_square.py` `src/coupon_ab_breaker/srm_watchdog/service.py` | `tests/test_srm_watchdog.py` |
| M5 `cuped_estimator` | 严格 Point-in-Time 历史核销协变量截取、Welford 单趟在线方差/协方差 CUPED 缩减与 SNIPS 展位去偏 | 输入带时间戳的曝光核销日志与启动时刻；输出去偏前后收益、方差缩减比与检验 p 值 | `src/coupon_ab_breaker/cuped_estimator/__init__.py` `src/coupon_ab_breaker/cuped_estimator/contracts.py` `src/coupon_ab_breaker/cuped_estimator/estimator.py` `src/coupon_ab_breaker/cuped_estimator/service.py` | `tests/test_cuped_estimator.py` |
| M6 `breaker_controller` | `CLOSED/OPEN/HALF_OPEN` 熔断状态机、SRM 与核销/IPS 退化触发自动熔断、乐观锁写回 SQLite WAL | 输入 SRM 与 CUPED/IPS 报告或人工操作命令；写回最新熔断状态并通知路由层回切对照组 | `src/coupon_ab_breaker/breaker_controller/__init__.py` `src/coupon_ab_breaker/breaker_controller/contracts.py` `src/coupon_ab_breaker/breaker_controller/circuit.py` `src/coupon_ab_breaker/breaker_controller/service.py` | `tests/test_breaker_controller.py` |
| M7 `exp_verdict` | 跨模块状态传播核验、分桶守恒与熔断后回执对账、生成带 SHA-256 校验码的可复核发布/熔断裁决单 | 串联 M1..M9 输出；写入 `verdict_ledgers` 并暴露 CLI/HTTP 查询接口 | `src/coupon_ab_breaker/exp_verdict/__init__.py` `src/coupon_ab_breaker/exp_verdict/contracts.py` `src/coupon_ab_breaker/exp_verdict/reconciler.py` `src/coupon_ab_breaker/exp_verdict/service.py` | `tests/test_exp_verdict.py` `tests/test_end_to_end.py` |
| M8 `arm_guardrail` | 同层多臂逐臂核销率与 SNIPS 位置去偏收益评估、两比例单侧 z 检验、Holm–Bonferroni 多重检验校正、单臂止损隔离（只切该臂、对照配比与健康臂不变）、乐观锁恢复 | 输入分层拓扑与曝光核销日志；输出逐臂指标与止损决策并写回 `arm_guardrail_states` | `src/coupon_ab_breaker/arm_guardrail/__init__.py` `src/coupon_ab_breaker/arm_guardrail/contracts.py` `src/coupon_ab_breaker/arm_guardrail/arm_stats.py` `src/coupon_ab_breaker/arm_guardrail/service.py` | `tests/test_arm_guardrail.py` |
| M9 `cannibalization_watch` | 同 `domain_id` 跨层蚕食队列构建、人均核销两比例 z 检验、显著负向且超阈值的保护示警（只告警不自动停流） | 输入同域各层分流回执与下游核销日志；输出逐对跨层蚕食告警报告 | `src/coupon_ab_breaker/cannibalization_watch/__init__.py` `src/coupon_ab_breaker/cannibalization_watch/contracts.py` `src/coupon_ab_breaker/cannibalization_watch/detector.py` `src/coupon_ab_breaker/cannibalization_watch/service.py` | `tests/test_cannibalization_watch.py` |

## 模块依赖图（严格 DAG）

- `core/exp_store.py` ← 所有模块共享的 SQLite WAL 持久化底座与策略加载器。
- `M1 layer_topology` → 仅依赖 `core`
- `M2 ortho_hasher` → `M1`（仅经 `contracts.py` / `service.py`）
- `M3 mutex_arbiter` → `M1`, `M2`（仅经 `contracts.py` / `service.py`）
- `M4 srm_watchdog` → `M1`（仅经 `contracts.py`）
- `M5 cuped_estimator` → `M1`（仅经 `contracts.py`）
- `M6 breaker_controller` → `M1`, `M4`, `M5`（仅经 `contracts.py`）
- `M8 arm_guardrail` → `M1`, `M5`（仅经 `contracts.py` / 纯函数 `estimator.py`）
- `M9 cannibalization_watch` → `M1`, `M8`（仅复用 `arm_stats` 的两比例 z 检验纯函数）
- `M7 exp_verdict` → `M1..M6`, `M8`, `M9`（仅经 `contracts.py` / `service.py`）

## 陷阱登记

| 编号 | 陷阱描述 | 防护策略 | 处理位置 | 测试 |
| --- | --- | --- | --- | --- |
| TRAP-19 | 黑名单/白名单/灰名单/互斥域多条规则同时命中且输入顺序不固定导致结果漂移 | 按显式类型位次（BLACKLIST > WHITELIST > GRAYLIST > MUTEX_DOMAIN）、规则优先级降序与 `rule_id` 字典序确定性裁决 | `src/coupon_ab_breaker/mutex_arbiter/arbiter.py` | `tests/test_mutex_arbiter.py::TestMutexArbiter::test_trap19_rule_arbitration_is_invariant_to_all_rule_permutations` |
| TRAP-23 | 曝光到核销归因时间窗在边界时刻发生跨窗重复归因或遗漏 | 全链路规则有效期与核销归因窗严格采用半开区间 `[start, end)`，精确命中 `end` 时排除当前窗并唯一落入下一邻接窗 | `src/coupon_ab_breaker/mutex_arbiter/arbiter.py` | `tests/test_mutex_arbiter.py::TestMutexArbiter::test_trap23_half_open_attribution_window_excludes_exact_end_boundary` |
| TRAP-24 | 流量比例折算 10,000 桶配额时简单四舍五入导致总桶数漂移（如 9,999 或 10,001） | 基于 `Decimal` 精确算术实现最大余额法（Hamilton method），保证各组区间连续互不重叠且总桶数恒等于 10,000 | `src/coupon_ab_breaker/layer_topology/allocator.py` | `tests/test_layer_topology.py::TestLayerTopology::test_trap24_largest_remainder_exact_10000_conservation_three_way` |
| TRAP-26 | 并发修改实验分桶配置或熔断状态时陈旧提交静默覆盖最新变更 | 在 SQLite WAL 层与业务服务层强制校验 `expected_version`，版本号不匹配时抛出 `OptimisticLockError`（HTTP 409） | `src/coupon_ab_breaker/core/exp_store.py` `src/coupon_ab_breaker/layer_topology/service.py` `src/coupon_ab_breaker/breaker_controller/service.py` | `tests/test_layer_topology.py::TestLayerTopology::test_trap26_optimistic_lock_rejects_stale_version_update` `tests/test_breaker_controller.py::TestBreakerController::test_trap26_breaker_manual_transition_rejects_stale_version` |
| TRAP-32 | CUPED 协方差/方差计算在大偏移量下发生灾难性抵消或常数协变量零方差除零产生 NaN | 采用 Welford 单趟在线均值/方差/协方差归约，并在 `var_x <= 1e-15` 时安全回退 `theta=0.0` 与显式状态码 `ZERO_VARIANCE_FALLBACK` | `src/coupon_ab_breaker/cuped_estimator/estimator.py` | `tests/test_cuped_estimator.py::TestCupedEstimator::test_trap32_welford_handles_large_offset_without_catastrophic_cancellation` `tests/test_cuped_estimator.py::TestCupedEstimator::test_trap32_constant_covariate_zero_variance_falls_back_safely` |
| TRAP-42 | 实验前历史核销协变量混入实验启动后数据导致特征穿越（未来信息泄露） | 严格按时间戳 `event_ts < experiment_start_ts` 截取协变量（不轻信 `phase` 标记），篡改或追加实验后记录绝不改变协变量 | `src/coupon_ab_breaker/cuped_estimator/estimator.py` | `tests/test_cuped_estimator.py::TestCupedEstimator::test_trap42_pit_covariate_unaffected_by_mutating_post_start_records` |
| TRAP-43 | 零转化/全负样本桶、空曝光分片或 0% 配额泄露桶在核销率与卡方计算中触发 0/0 崩溃 | 对零曝光、零转化与零期望配额桶分别返回 `EMPTY_TRAFFIC`、`ZERO_CONVERSION`、`SRM_ZERO_QUOTA_LEAK` 等显式状态码，严禁静默 NaN | `src/coupon_ab_breaker/srm_watchdog/chi_square.py` | `tests/test_srm_watchdog.py::TestSRMWatchdog::test_trap43_empty_traffic_returns_explicit_empty_state_no_div_zero` `tests/test_srm_watchdog.py::TestSRMWatchdog::test_trap43_zero_conversion_buckets_report_explicit_code` |
| TRAP-50 | 实验组将高核销优惠券倾斜投放至首屏高曝光展位制造朴素均值假升 | 引入带倾向裁剪的自归一化逆倾向加权（SNIPS）位置去偏收益估计，剥离展位偏置并在真实收益负向时触发 `IPS_DEGRADATION_TRIP` 熔断 | `src/coupon_ab_breaker/cuped_estimator/estimator.py` `src/coupon_ab_breaker/breaker_controller/circuit.py` | `tests/test_cuped_estimator.py::TestCupedEstimator::test_trap50_ips_exposes_position_bias_false_lift_anti_naive` |
| TRAP-54 | 实验层盐值、分桶配额或熔断版本号变更后路由缓存未失效导致继续输出旧分流结果 | `VersionedRouteCache` 持续比对 SQLite WAL 中的 `(topology_hash, breaker_version)`，一旦指纹漂移立即清除该层旧缓存并重算 | `src/coupon_ab_breaker/ortho_hasher/hash_router.py` | `tests/test_ortho_hasher.py::TestOrthoHasher::test_trap54_salt_change_invalidates_stale_route_cache_automatically` `tests/test_ortho_hasher.py::TestOrthoHasher::test_trap54_breaker_state_change_invalidates_cache_and_forces_control` |
| TRAP-55 | 同层多臂中某一臂核销指标退化时，按整层熔断会连坐健康策略；直接摘单臂又会改写对照配比 | 臂级护栏只把命中止损的臂流量切回对照组，整层熔断器保持独立承担 SRM 等层级故障；止损不重写拓扑分配，对照组与健康臂的分流配比原样保持，回执标记 `ARM_GUARDRAIL_STOP_FALLBACK` 并在裁决对账中校验止损臂必回对照 | `src/coupon_ab_breaker/arm_guardrail/service.py` `src/coupon_ab_breaker/ortho_hasher/service.py` `src/coupon_ab_breaker/exp_verdict/reconciler.py` | `tests/test_arm_guardrail.py::TestArmGuardrailService::test_trap55_only_bad_arm_is_stopped_healthy_arm_and_layer_breaker_unaffected` `tests/test_arm_guardrail.py::TestArmGuardrailService::test_trap55_stopped_arm_traffic_reroutes_to_control_but_healthy_arm_keeps_share` `tests/test_arm_guardrail.py::Test_control_allocation_ratio_unchanged_after_single_arm_stop` |
| TRAP-56 | 同层多臂逐臂反复显著性检验抬高家族错误率，朴素 p 值阈值产生多重检验假阳止损 | 对同层全部治疗臂的单侧 z 检验 p 值统一做 Holm–Bonferroni 单调包络校正，并要求「校正后显著」与「相对退化超效应量门槛」双条件同时成立才止损；样本不足臂返回 `INSUFFICIENT_ARM_SAMPLE` 显式 withhold | `src/coupon_ab_breaker/arm_guardrail/arm_stats.py` | `tests/test_arm_guardrail.py::TestHolmBonferroni::test_trap56_holm_is_less_conservative_than_plain_bonferroni_and_monotone` `tests/test_arm_guardrail.py::TestArmGuardrailService::test_insufficient_sample_withholds_stop_to_avoid_false_positive` |
| TRAP-57 | 召回排序共享业务域的跨层实验相互蚕食，只盯首臂单层指标会漏掉对下游层核销的显著负向影响 | 按 `domain_id` 聚合同域各层，用上游分流队列划分暴露/未暴露人群，对下游层人均核销做单侧两比例 z 检验，仅当校正显著负向且相对降幅超阈值时签发 `CANNIBALIZATION_ALERT` 保护示警（不自动停流），空队列/样本不足返回显式状态码 | `src/coupon_ab_breaker/cannibalization_watch/detector.py` `src/coupon_ab_breaker/cannibalization_watch/service.py` | `tests/test_cannibalization_watch.py::TestCannibalizationWatchService::test_trap57_significant_negative_cross_layer_cannibalization_alerts` `tests/test_cannibalization_watch.py::TestCannibalizationDetector::test_empty_cohort_returns_explicit_code_no_alert` |
| TRAP-58 | 单臂止损版本号变更后旧分流缓存未失效，止损臂仍按旧决策继续放量 | 路由缓存指纹扩展为 `(topology_hash, breaker_version, arm_guardrail_version)`，臂护栏任意状态写回都会抬高层级护栏版本，`VersionedRouteCache` 立即清空该层旧缓存并按新止损集合重算，经裁决入口回执验收 | `src/coupon_ab_breaker/ortho_hasher/hash_router.py` `src/coupon_ab_breaker/core/exp_store.py` | `tests/test_arm_guardrail.py::TestArmGuardrailService::test_trap58_arm_stop_invalidates_stale_route_cache_immediately` |
