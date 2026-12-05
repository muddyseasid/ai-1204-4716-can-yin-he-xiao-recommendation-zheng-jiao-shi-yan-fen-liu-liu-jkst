# 数据契约、持久化模式与接口规范

## 1. SQLite WAL 持久化表结构

数据库位于 `COUPON_AB_DB_PATH`（默认 `./data/coupon_ab_breaker.sqlite3`），启用 `PRAGMA journal_mode = WAL` 与 `PRAGMA busy_timeout = 5000`。

| 表名 | 主键 | 核心字段 | 跨模块状态传播作用 |
| --- | --- | --- | --- |
| `layers` | `layer_id` | `salt`, `total_buckets`, `allocations_json`, `experiment_start_ts`, `version`, `topology_hash` | M1 乐观锁写入；M2/M3 读取 `topology_hash` 触发缓存失效；M4/M5 读取期望比例与启动时刻 |
| `breaker_states` | `layer_id` | `state`, `fallback_variant`, `reason_code`, `srm_p_value`, `uplift_delta`, `version`, `tripped_at` | M6 乐观锁写回 `OPEN/HALF_OPEN/CLOSED`；M2/M3 实时感知 `version` 与 `OPEN` 状态并切回对照组 |
| `arm_guardrail_states` | `(layer_id, variant_id)` | `experiment_id`, `state` (`ACTIVE/STOPPED`), `reason_code`, `redemption_relative_uplift`, `ips_relative_uplift`, `raw_p_value`, `adjusted_p_value`, `effective_sample_size`, `version`, `stopped_at` | M8 逐臂乐观锁写回止损/恢复；M2 经 `get_layer_arm_guardrail_version()` 把护栏版本并入路由缓存指纹，止损臂立即切对照；M7 对账校验止损臂回执 |
| `targeting_rules` | `rule_id` | `layer_id`, `rule_type`, `priority`, `target_variant`, `match_field`, `match_values_json`, `window_start_ts`, `window_end_ts` | M3 按显式优先级和半开区间 `[window_start_ts, window_end_ts)` 裁决 |
| `redemption_events` | `event_id` | `layer_id`, `experiment_id`, `user_id`, `variant_id`, `event_ts`, `impression_ts`, `redeemed`, `gmv_cents`, `slot_position`, `propensity` | M4 读取 `event_ts >= start_ts` 校验 SRM；M5 按 `event_ts < start_ts` 严切 PIT 协变量并计算 SNIPS；M8 逐臂聚合；M9 聚合下游层人均核销 |
| `assignment_receipts` | `receipt_id` | `request_id`, `user_id`, `layer_id`, `variant_id`, `bucket_id`, `topology_version`, `breaker_state`, `breaker_version`, `arm_guardrail_version`, `arm_guard_state`, `forced_control_fallback` | M3 落盘分流凭证；M7 对账检查熔断后未回切对照组、止损臂未回切对照的违规回执；M9 据此划分跨层暴露队列 |
| `verdict_ledgers` | `verdict_id` | `layer_id`, `topology_version`, `breaker_version`, `arm_guardrail_version`, `stopped_arms`, `cannibalization_alert`, `decision`, `srm_status`, `cuped_uplift`, `ips_uplift`, `reconciliation_ok`, `payload_json` | M7 持久化可复核裁决单与 SHA-256 `audit_checksum` |

> 旧版本数据库在打开时由 `ExperimentStore._migrate_legacy_schema()` 幂等补列（`assignment_receipts.arm_guardrail_version` / `arm_guard_state`），历史回执默认 `arm_guardrail_version=0, arm_guard_state='ACTIVE'`。

## 2. 关键算法公式约定

1. **最大余额法（TRAP-24）**：对每个分组权重 $w_i$ 计算精确配额 $q_i = w_i \cdot B / \sum_j w_j$（$B = 10000$），先分配 $\lfloor q_i \rfloor$，剩余 $B - \sum_i \lfloor q_i \rfloor$ 个桶按余数 $q_i - \lfloor q_i \rfloor$ 降序、`(experiment_id, variant_id)` 升序逐一补齐。
2. **正交分桶哈希（M2）**：对每个正交层独立计算 $\text{bucket} = \text{uint64}(\text{SHA256}(\text{layer\_id} \mid \text{salt} \mid \text{user\_id})[0:8]) \bmod B$。
3. **SRM 卡方检验（M4）**：$\chi^2 = \sum_i (O_i - E_i)^2 / E_i$，p 值由正则化上不完全伽马函数 $Q(\text{df}/2, \chi^2/2)$ 精确求解；零曝光返回 `EMPTY_TRAFFIC`，零期望配额出现流量返回 `SRM_ZERO_QUOTA_LEAK`。
4. **Point-in-Time CUPED 与 SNIPS（M5）**：
   - 协变量 $X_u = \sum_{e \in u,\, t_e < t_{\text{start}}} m_e$，实验结果 $Y_u = \sum_{e \in u,\, t_e \ge t_{\text{start}}} m_e$。
   - Welford 单趟计算 $\hat{\theta} = \text{Cov}(X, Y) / \text{Var}(X)$（当 $\text{Var}(X) \le 10^{-15}$ 时退化为 $0$），调整值 $Y_{\text{cuped},u} = Y_u - \hat{\theta}(X_u - \bar{X})$。
   - SNIPS 展位去偏核销率：$\hat{\mu}_{\text{IPS}}(v) = \sum_{e \in v} w_e y_e / \sum_{e \in v} w_e$，其中 $w_e = \min(w_{\max}, 1 / \max(p_{\min}, p_e))$。
5. **逐臂两比例单侧 z 检验与 Holm–Bonferroni（M8，TRAP-56）**：对每个治疗臂 $a$ 与对照组 $c$，用合并比例 $\bar p = (x_c + x_a)/(n_c + n_a)$ 计算 $z = (\hat p_a - \hat p_c) / \sqrt{\bar p(1-\bar p)(1/n_c + 1/n_a)}$，左尾 $p = \Phi(z)$；相对收益取 $(\hat p_a - \hat p_c)/|\hat p_c|$，SNIPS 臂同理。设同层 $m$ 个治疗臂，按 p 值升序第 $k$ 小的校正值取 $\tilde p_{(k)} = \min(1, \max_{j \le k} (m-j+1)p_{(j)})$ 的单调包络。仅当 $\tilde p < \alpha$ **且** 核销或 IPS 相对收益 $< -\delta_{\max}$ 且两侧样本量均达 `min_sample_per_arm` 时才把该臂置 `STOPPED`。
6. **同域跨层蚕食两比例检验（M9，TRAP-57）**：以上游层分流回执把用户划分为暴露于某治疗臂的队列与对照队列，在下游同域层按用户聚合人均核销率 $\hat p_E, \hat p_U$，复用 M8 的单侧两比例 z 检验；仅当 $p < \alpha_{\text{canni}}$、$z<0$ 且相对变化 $(\hat p_E - \hat p_U)/|\hat p_U| < -\delta_{\text{canni}}$ 且两队列样本均达阈值时签发 `CANNIBALIZATION_ALERT`（只示警保护，不自动停流）。
7. **臂护栏路由缓存指纹（M2/M8，TRAP-58）**：层级护栏版本 $g = 1000 \cdot \max(v_{\text{arm}}) + |\{\text{STOPPED}\}|$，路由缓存指纹为 `(topology_hash, breaker_version, g)`；任意臂状态写回都改变 $g$ 并立即清空该层旧缓存重算。

## 3. HTTP API 路由清单

| 方法 | 路径 | 说明 | 错误码 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 探活与 SQLite WAL 日志模式检查 | — |
| `GET` | `/routes` | 返回完整 API 路由清单 | — |
| `GET` | `/api/layers` | 列出所有正交层及桶守恒/盐值冲突审计 | — |
| `POST` | `/api/layers` | 创建或按 `expected_version` 乐观锁更新正交层 | `400` 参数错误 / `409` 乐观锁冲突 |
| `POST` | `/api/rules` | 注册黑/白/灰名单与互斥域定向规则 | `400` 参数错误 |
| `POST` | `/api/assign` | 对餐饮推荐流量请求执行分流裁决并记录回执 | `400` 未知层或参数缺失 |
| `POST` | `/api/events` | 批量写入带时间戳与展位倾向的曝光核销日志 | `400` 参数错误 |
| `POST` | `/api/evaluate` | 执行 SRM 卡方检验与 PIT CUPED/IPS 收益评估 | `400` 未知层 |
| `GET` | `/api/breaker/<layer_id>` | 查询指定层的实时熔断状态快照 | — |
| `POST` | `/api/breaker/transition` | 带乐观锁版本号执行人工熔断/半开探针/恢复 | `400` 非法状态跃迁 / `409` 乐观锁冲突 |
| `GET` | `/api/arm-guardrail/<layer_id>` | 查询逐臂护栏状态、止损臂集合与层级护栏版本 | — |
| `POST` | `/api/arm-guardrail/evaluate` | 逐臂 Holm 校正评估并按 `enforce` 持久化单臂止损（不改对照配比） | `400` 未知层 / `409` 乐观锁冲突 |
| `POST` | `/api/arm-guardrail/reactivate` | 带乐观锁版本号恢复单个止损臂为 `ACTIVE` | `400` 未知臂 / `409` 乐观锁冲突 |
| `POST` | `/api/cannibalization/evaluate` | 评估指定业务域同域跨层蚕食并返回保护示警 | `400` 参数错误 |
| `POST` | `/api/verdict` | 触发熔断护栏、单臂护栏、蚕食哨兵执行、探针核验并签发对账裁决单 | `400` 未知层 |
| `GET` | `/api/verdicts` | 按层查询已持久化的可复核裁决单列表 | — |

## 4. CLI 子命令

- `python3 -m coupon_ab_breaker.cli demo`：加载健康正交分流、SRM 熔断与 IPS 展位偏置反例三组数据并输出 JSON 汇总。
- `python3 -m coupon_ab_breaker.cli degraded`：加载零转化、空曝光分片、规则冲突与半开边界数据验证安全退化。
- `python3 -m coupon_ab_breaker.cli assign --layer <id> --user <uid> [--db <path>] [--seed-scenario <json>]`
- `python3 -m coupon_ab_breaker.cli evaluate --layer <id> [--db <path>]`
- `python3 -m coupon_ab_breaker.cli trip-breaker --layer <id> --state OPEN --expected-version <v> [--db <path>]`
- `python3 -m coupon_ab_breaker.cli verdict --layer <id> [--db <path>]`
- `python3 -m coupon_ab_breaker.cli arm-guard --layer <id> [--no-enforce] [--seed-scenario <json>] [--db <path>]`：逐臂 Holm 校正评估并持久化单臂止损。
- `python3 -m coupon_ab_breaker.cli reactivate-arm --layer <id> --variant <vid> --expected-version <v> [--db <path>]`：乐观锁恢复单个止损臂。
- `python3 -m coupon_ab_breaker.cli cannibalization --domain <domain_id> [--seed-scenario <json>] [--db <path>]`：同域跨层蚕食保护示警。
