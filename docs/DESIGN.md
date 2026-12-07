# 厌氧发酵菌剂多路召回与失活禁发履约联动设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向环保污水处理厂厌氧消化罐的菌剂多路检索、热失活/效期履约门禁、IPS 位置纠偏排序及整数桶配额分配系统，底层采用 Python 3.11 标准库与 SQLite WAL 持久化，支撑策略版本原子发布回滚与跨模块缓存失效联动。
- 目标场景：污水厂工艺调度员根据来水 COD 负荷、VFA 耐受度、氨氮浓度、目标温型（中温/高温）及冷链到达时效提交菌剂检索请求，系统输出可发活菌批次池及对应的热失活/超期禁发隔离单。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `digester_req_in` | 污水厌氧消化请求解析与 UTC 时区校验 | `POST /api/strain/recall` / `CLI recall` | `src/biogas_strain_recall/digester_req_in/digester_parser.py` `src/biogas_strain_recall/digester_req_in/contracts.py` | `tests/test_digester_req_in.py` |
| `culture_tri_hit` | 底物 BM25、产甲烷菌余弦与冷链时效三路召回及 RRF 融合 | `POST /api/strain/recall` / `CLI demo` | `src/biogas_strain_recall/culture_tri_hit/tri_path_recall.py` `src/biogas_strain_recall/culture_tri_hit/contracts.py` | `tests/test_culture_tri_hit.py` |
| `thermal_kill_gate` | 严格半开 UTC 效期窗口与高温失活禁发隔离门禁 | `POST /api/strain/recall` / `CLI degraded` | `src/biogas_strain_recall/thermal_kill_gate/viability_gate.py` `src/biogas_strain_recall/thermal_kill_gate/contracts.py` | `tests/test_thermal_kill_gate.py` |
| `strain_ips_rank` | 裁剪逆倾向纠偏、平移 LogSumExp/Decimal 概率归一与批不变重排 | `POST /api/strain/recall` | `src/biogas_strain_recall/strain_ips_rank/ips_debiaser.py` `src/biogas_strain_recall/strain_ips_rank/contracts.py` | `tests/test_strain_ips_rank.py` |
| `drum_quota_alloc` | 库存上限约束下的 Hamilton 最大余额整数桶配额分配 | `POST /api/strain/recall` | `src/biogas_strain_recall/drum_quota_alloc/hamilton_allocator.py` `src/biogas_strain_recall/drum_quota_alloc/contracts.py` | `tests/test_drum_quota_alloc.py` |
| `bio_rule_vault` | SQLite WAL 乐观锁规则发布/回滚与 `config_hash` 广播 | `POST /api/strain/rules/publish` `POST /api/strain/rules/rollback` | `src/biogas_strain_recall/bio_rule_vault/rule_registry.py` `src/biogas_strain_recall/bio_rule_vault/contracts.py` | `tests/test_bio_rule_vault.py` |
| `strain_ship_log` | 绑定 `config_hash` 的活菌出库池与隔离单台账归档及原子导出 | `GET /api/strain/shiplog` / `CLI shiplog` | `src/biogas_strain_recall/strain_ship_log/shipment_archive.py` `src/biogas_strain_recall/strain_ship_log/contracts.py` | `tests/test_strain_ship_log.py` |
| `fulfillment_confirm` | 试算单持久化（不扣库存）、备货保留/缺口按现行禁发规则重召回、事务化核销单与幂等确认 | `POST /api/strain/trial` `POST /api/strain/confirm` `GET /api/strain/writeoff` `GET /api/strain/stock` / `CLI trial` `CLI confirm` `CLI stock` | `src/biogas_strain_recall/fulfillment_confirm/confirm_engine.py` `src/biogas_strain_recall/fulfillment_confirm/fulfillment_store.py` `src/biogas_strain_recall/fulfillment_confirm/contracts.py` | `tests/test_fulfillment_confirm.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 整数菌剂桶分配尾差 | 逐批四舍五入后总桶数与目标桶数不等 | 采用基于 `Decimal` 的迭代库存封顶 Hamilton 最大余额法，保证分配总桶数严格守恒 | `src/biogas_strain_recall/drum_quota_alloc/hamilton_allocator.py` | `tests/test_drum_quota_alloc.py::TestDrumQuotaAlloc::test_hamilton_quota_conservation_against_naive_round_drift` |
| 规则生效窗与批次效期边界重叠 | 闭区间端点导致同一时刻命中两版规则或过期批次放行 | 统一执行严格半开区间 `[start, end)` UTC 判定，检测非替代规则重叠并拒绝或标记 | `src/biogas_strain_recall/bio_rule_vault/rule_registry.py` `src/biogas_strain_recall/thermal_kill_gate/viability_gate.py` | `tests/test_thermal_kill_gate.py::TestThermalKillGate::test_half_open_expiry_boundary_exact_cutoff_quarantined` |
| 并发修改失活规则版本冲突 | 后发请求覆盖更新后的冷链温度阈值 | 在 SQLite WAL `BEGIN IMMEDIATE` 事务内校验 `expected_version == active_version`，过期提交返回 `BSR_STALE_RULE_VERSION` | `src/biogas_strain_recall/bio_rule_vault/rule_registry.py` | `tests/test_bio_rule_vault.py::TestBioRuleVault::test_stale_expected_version_rejected_by_optimistic_lock` |
| 极端 Logit 溢出与空正样本除零 | `exp(±500)` 出现 `NaN/Inf` 或无命中查询触发 `ZeroDivisionError` | 采用局部最大值平移 LogSumExp 与 60 位 `Decimal` 精确归一，空池/全掩码返回明确状态码 | `src/biogas_strain_recall/strain_ips_rank/ips_debiaser.py` `src/biogas_strain_recall/culture_tri_hit/tri_path_recall.py` | `tests/test_strain_ips_rank.py::TestStrainIpsRank::test_extreme_logits_shifted_softmax_no_nan_and_exact_decimal_unity` |
| 异构三路分数直接相加与曝光偏置 | 数值量级较大的一路垄断排序，高活菌长尾批次被首屏偏置淹没 | 使用 RRF 倒数秩融合消除量纲差异，结合裁剪 IPS 权重与动态掩码批不变重排 | `src/biogas_strain_recall/culture_tri_hit/tri_path_recall.py` `src/biogas_strain_recall/strain_ips_rank/ips_debiaser.py` | `tests/test_culture_tri_hit.py::TestCultureTriHit::test_heterogeneous_scale_invariance_under_1000x_multiplier` |
| 规则变更后下游缓存陈旧复用 | 温控阈值收紧后仍命中旧缓存放行受损菌剂 | 每次发布或回滚生成规范 `config_hash` 并广播清空下游三模块缓存槽位 | `src/biogas_strain_recall/core/bio_wal_store.py` | `tests/test_end_to_end.py::TestEndToEndBiogasRecall::test_cross_module_config_hash_propagation_on_publish_and_rollback` |
| 试算后库存被其他确认单占用或规则收紧 | 照原单发导致超发，整单重排又打乱已备货 | 逐批决策：合规且余桶充足的备货保留，缺桶/新禁发批次仅对缺口重跑召回与 Hamilton，禁止整单重排 | `src/biogas_strain_recall/fulfillment_confirm/confirm_engine.py` | `tests/test_fulfillment_confirm.py::TestStockDriftRetentionAndReallocation` `tests/test_fulfillment_confirm.py::TestRuleDrivenReRecall` |
| 多单并发确认同批次超发 / 回执丢失重试重复扣桶 | 并行事务读到相同余桶导致负库存，或重试二次出库 | 单 `BEGIN IMMEDIATE` 写事务 + 条件更新 `available_drums >= ?` 兜底；事务内先查幂等键，重试回放原核销单 | `src/biogas_strain_recall/fulfillment_confirm/service.py` `src/biogas_strain_recall/fulfillment_confirm/fulfillment_store.py` | `tests/test_fulfillment_confirm.py::TestConcurrentConfirmation` `tests/test_fulfillment_confirm.py::TestIdempotentConfirmation` |

## 4. 核心一致性与工程不变式
- **模块依赖有向无环**：7 个业务子包仅通过各自公开 `contracts.py` 与 `service.py` 门面交互，共享基础设施收敛于 `core/bio_wal_store.py`，无循环依赖或跨包私有导入。
- **版本单调与配置指纹绑定**：规则发布与回滚均推进单调递增版本号并更新 `config_hash`，出库归档记录永久关联决策时刻的 `rule_version` 与 `config_hash`。
- **概率与配额双守恒**：重排输出精确满足 `sum(probability_decimal) == Decimal("1")`，整数分桶精确满足 `sum(allocated_drums) == min(target_drums, sum(available_drums))`。
- **单条与拼批等价性**：单请求与动态填充批次在任意 `mask=False` 填充下输出结果误差严格小于 `1e-9`。

## 5. 当前范围与运行边界
- 全栈基于 Python 3.11 标准库离线运行，无第三方运行时依赖、外网模型权重或外部数据库服务。
- 当前覆盖单站点库存批次召回、热失活隔离与版本台账归档，不包含多仓库跨区调拨路径规划及 PLC 温控硬件直连驱动。
