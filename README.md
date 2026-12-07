> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# biogas_strain_recall — 厌氧发酵菌剂多路召回与失活禁发履约联动引擎

纯 Python 3.11 标准库实现的污水厂厌氧消化菌剂多路召回、热失活/效期履约门禁、IPS 纠偏重排与整数桶配额分配服务，配备 SQLite WAL 乐观锁规则库与原子化出库隔离台账。

## 核心能力与架构
- **零第三方依赖**：仅使用 Python 3.11 标准库（`http.server.ThreadingHTTPServer`、`sqlite3`、`decimal`、`dataclasses`、`argparse`、`unittest`），兼容 `linux/arm64` 与 `linux/amd64`。
- **8 个物理独立业务子包 + 1 个 WAL 核心层**：
  - `digester_req_in`：厌氧消化来水请求校验与严格 UTC 归一化
  - `culture_tri_hit`：底物 BM25 + 产甲烷菌余弦 + 冷链时效三路异构召回与 RRF 融合
  - `thermal_kill_gate`：严格半开 `[start, end)` UTC 效期与高温失活隔离门禁
  - `strain_ips_rank`：裁剪 IPS 位置纠偏、60 位 `Decimal` 平移 Softmax 与批不变重排
  - `drum_quota_alloc`：库存封顶约束下的 Hamilton 最大余额整数桶分配（严格守恒）
  - `bio_rule_vault`：SQLite WAL `BEGIN IMMEDIATE` 乐观锁规则发布/回滚与 `config_hash` 广播
  - `strain_ship_log`：`config_hash` 绑定的活菌出库池与隔离单归档及原子 JSON 导出
  - `fulfillment_confirm`：试算单持久化（不扣库存）、备货保留/缺口按现行禁发规则重召回、事务化核销单与幂等确认
  - `core/bio_wal_store.py`：WAL 事务引擎、非递归 Tarjan 环检测与多模块缓存失效中心

## 快速启动与测试

### 本地运行全套单测与端到端测试
```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### CLI 子命令
```bash
# 运行标准来水召回与配额分配演示
PYTHONPATH=src python3 -m biogas_strain_recall.cli demo

# 运行脏时间戳、边界过期与极端零命中退化场景
PYTHONPATH=src python3 -m biogas_strain_recall.cli degraded

# 查询出库与热失活隔离台账并原子导出
PYTHONPATH=src python3 -m biogas_strain_recall.cli shiplog --active-hash-only --export-path data/exports/shiplog.json

# 试算：持久化配货单但不扣库房库存
PYTHONPATH=src python3 -m biogas_strain_recall.cli trial --request-file sample_data/one_request.json

# 确认发货：落成可对账核销单并原子扣桶（同单重试幂等，不重复扣桶）
PYTHONPATH=src python3 -m biogas_strain_recall.cli confirm --request-id REQ-WWTP-SH-20261206-01

# 查询库房余桶与累计出库对账总量
PYTHONPATH=src python3 -m biogas_strain_recall.cli stock
```

### HTTP API 服务（默认端口 8000，Compose 映射 `19210:8000`）
```bash
PYTHONPATH=src BSR_HOST=127.0.0.1 BSR_PORT=19210 python3 -m biogas_strain_recall.server
```

主要接口：
- `GET /healthz`：健康检查、SQLite WAL 状态与当前 `config_hash`
- `GET /routes`：HTTP 路由与 CLI 子命令清单
- `POST /api/strain/recall`：执行多路召回、失活隔离、IPS 重排与整数桶分配并归档
- `POST /api/strain/trial`：试算配货并持久化试算单，库房库存不扣减
- `POST /api/strain/confirm`：按当前库存与禁发规则确认发货，返回对账核销单（幂等）
- `GET /api/strain/writeoff?request_id=...`：按请求编号查询已确认核销单
- `GET /api/strain/stock`：查询各批次余桶、累计出库与守恒对账总量
- `POST /api/strain/rules/publish`：乐观锁校验并发布新效期/温控策略，广播失效下游缓存
- `POST /api/strain/rules/rollback`：乐观锁校验并回滚至指定规则版本
- `GET /api/strain/shiplog`：查询活菌出库池与失活隔离单台账

### Docker Compose 启动
```bash
docker compose up --build -d
curl -s http://127.0.0.1:19210/healthz
docker compose down --remove-orphans
```
