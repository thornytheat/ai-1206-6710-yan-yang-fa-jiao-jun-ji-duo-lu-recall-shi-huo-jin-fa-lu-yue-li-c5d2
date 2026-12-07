# biogas_strain_recall 技术规格与算法契约

## 1. 核心数据契约

### 1.1 厌氧消化检索请求 (`NormalizedDigesterRequest`)
- `request_id`: 非空字符串，请求唯一编号。
- `plant_id`: 非空字符串，污水处理厂标识。
- `temperature_regime`: 枚举 `"mesophilic"`（30–44°C）或 `"thermophilic"`（48–62°C）。
- `target_temp_c`, `cod_load_mg_l`, `vfa_tolerance_mg_l`, `ammonia_nh4_mg_l`, `ph_target`: 有限浮点数；要求 `cod_load_mg_l > 0`、`vfa_tolerance_mg_l >= 0`、`ammonia_nh4_mg_l >= 0`、`4.5 <= ph_target <= 9.5`。
- `target_drums`: 正整数，需求包装桶数。
- `requested_at_utc`: 必须携带显式时区偏移或 `Z` 的 ISO-8601 时间戳（禁止无时区裸时间，拒绝返回 `BSR_NAIVE_TIMESTAMP`），内部归一为 UTC。
- `transit_eta_hours`: 正浮点数，预计冷链在途小时数；`ambient_route_temp_c`: 沿途环境温度（°C）。
- `substrate_tags`: 非空去重小写底物标签元组。
- `desired_methanogen_profile`: 长度固定为 `6` 的非负菌群功能向量。

### 1.2 菌剂库存批次 (`StrainBatchRecord`)
- 含 `substrate_affinities`（底物亲和度字典）、`methanogen_vector`（6 维菌群向量）、耐受上限（`cod_ceiling_mg_l`、`vfa_ceiling_mg_l`、`ammonia_ceiling_mg_l`、`ph_min`..`ph_max`）。
- 效期窗口严格定义为半开 UTC 区间 `[ferment_ready_utc, expiry_utc)`。
- 热失活遥测字段：`peak_transit_temp_c`、`thermal_excursion_hours`、`transit_hours_to_hub`、`viability_cfu_ratio`、`available_drums`。
- 历史曝光与转化统计：`observed_propensity`、`historical_conversion_rate`。

## 2. 核心数学模型与容限

### 2.1 三路异构召回与 RRF 融合 (`culture_tri_hit`)
1. **底物亲和 BM25 路**（原始量纲 `0..45+`）：按匹配底物 IDF 与 BM25 词频饱和公式打分。
2. **产甲烷菌群余弦路**（原始量纲 `[-1, 1]`）：计算请求菌群向量与批次向量的 L2 归一化余弦相似度（零模保护返回 `0.0`）。
3. **冷链时效邻近路**（原始量纲 `0..100`）：在满足温型与 COD/VFA/NH4/pH 裕量前提下按 `100 / (1 + 0.05 * total_hours)` 打分。
4. **RRF 秩融合**：
   $$S_{\text{RRF}}(d) = \sum_{p \in \text{hit\_paths}(d)} \frac{w_p}{k_{\text{rrf}} + \text{rank}_p(d)}$$
   各路原始分任意正比例放大（如 `1000x`）不改变各路排序及最终融合得分。

### 2.2 半开效期与失活隔离门禁 (`thermal_kill_gate`)
- 策略与批次效期均按严格半开区间判定：`start_utc <= requested_at_utc < end_utc`。
- 当 `requested_at_utc >= expiry_utc` 时立即拦截并签发含 `CULTURE_WINDOW_EXPIRED` 原因码的隔离单 `QuarantineTicket`。
- 有效温度上限为 `max_transit_temp_c + (allow_thermophilic_buffer_c if regime == "thermophilic" else 0)`；超出温度、超温时长、总在途时效或低于活菌率下限均进入隔离单。

### 2.3 裁剪 IPS 与批不变平移 Softmax (`strain_ips_rank`)
- **裁剪 IPS 权重**：
  $$p_{\text{clip}} = \max(p_{\text{obs}}, p_{\text{floor}}), \quad w_{\text{IPS}} = \min\!\left(\frac{1}{p_{\text{clip}}},\ w_{\text{cap}}\right)$$
- **单样本掩码 Welford 标准化**：仅对 `mask == True` 位置在当前请求内部单趟计算均值与方差（`sqrt(var + 1e-9)`），禁止跨请求或填充位泄漏。
- **平移 LogSumExp 与 Decimal 归一**：对活跃位先减去 `max(scaled_logits)` 再在 60 位 `Decimal` 上下文中求指数并量化至 `1e-18`，余数补齐主峰位确保 `sum(prob_decimal) == Decimal("1")`。批内混合填充位输出与单条推理误差 `< 1e-9`。

### 2.4 库存约束 Hamilton 最大余额配额 (`drum_quota_alloc`)
- 使用 `Decimal` 计算未封顶批次精确配额 `q_i = remaining_target * w_i / sum(w)`，先取整数下界（受限于 `available_drums`），余数按 `(-remainder, -weight, batch_id)` 确定性分配；触发单批库存封顶后迭代重算剩余桶数，保证 `sum(allocated) == min(target_drums, sum(available_drums))`。

## 3. SQLite WAL 版本控制与跨模块状态传播
- 持久化表结构：`rule_pointer`、`rule_revisions`、`shipment_ledger`、`invalidation_events`。
- 所有规则发布与回滚均在 `BEGIN IMMEDIATE` 事务中检验 `expected_version == active_version`，失败抛出 `BSR_STALE_RULE_VERSION`。
- 每次变更生成规范化 SHA-256 `config_hash` 并同步清理 `thermal_kill_gate`、`strain_ips_rank` 与 `strain_ship_log` 缓存命名空间。
- 账本导出使用 `tempfile.NamedTemporaryFile` + `os.fsync` + `os.replace` 原子落盘，并在不可写路径下触发结构化 `BSR_READONLY_STORAGE` 错误或回退路径写入。

## 4. 错误码清单
- `BSR_NAIVE_TIMESTAMP`: 请求时间戳缺少时区标识。
- `BSR_STALE_RULE_VERSION`: 规则提交或回滚携带过期 `expected_version`。
- `BSR_RULE_WINDOW_OVERLAP`: 非替代规则生效半开区间与现有活跃规则交叉。
- `BSR_DEPENDENCY_CYCLE`: 规则依赖图存在有向环。
- `BSR_READONLY_STORAGE`: SQLite 或 JSON 原子写入遇到只读/非法父路径。
- `EMPTY_RECALL_POOL` / `ALL_BATCHES_QUARANTINED` / `NO_POSITIVE_GROUND_TRUTH`: 零命中或全隔离安全保护状态。
