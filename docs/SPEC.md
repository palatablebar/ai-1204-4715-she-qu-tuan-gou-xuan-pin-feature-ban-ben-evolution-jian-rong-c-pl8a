# 契约与架构规范 (`SPEC.md`)

## 1. 模块依赖拓扑（严格有向无环图 DAG）

所有跨模块调用仅经由各子包公开门面（`__init__.py`、`contracts.py`、`service.py`），禁止穿透内部引擎文件：

```text
core/mesh_vault.py (SQLite WAL 共享持久化层)
  ├── M1 contract_catalog
  ├── M2 window_extractor
  ├── M3 transform_migrator  ---> M1.contracts, M2.contracts
  ├── M4 staleness_guard     ---> M1.contracts, M3.contracts
  ├── M5 repurchase_rank     ---> M3.contracts, M4.contracts
  ├── M6 timeout_cushion     ---> M5.contracts
  └── M7 lineage_voucher     ---> M1.contracts, M4.contracts, M5.contracts, M6.contracts
```

## 2. SQLite WAL 持久化表结构

位于 `src/grocery_feat_mesh/core/mesh_vault.py`，默认启用 `PRAGMA journal_mode=WAL`：

| 表名 | 主键 | 核心用途 |
| --- | --- | --- |
| `feature_contracts` | `(contract_id, schema_version)` | 特征契约定义、半开生效窗、`schema_fingerprint` 与 `lock_version` |
| `order_logs` | `order_id` | 团长历史订单流水，支持按 `(captain_id, event_ts)` 索引执行 PIT 回溯 |
| `feature_cache` | `cache_key` | 特征矩阵快照，记录 `schema_version`、`schema_fingerprint`、`transform_digest`、`ttl_seconds` 与失效标记 |
| `cushion_switches` | `switch_key` | 按区域独立的熔断/强制兜底开关（键形如 `regional_selection_cushion:<region>`），记录模式、预算阈值、连续失败计数、`opened_at_epoch`、区域与 `lock_version` |
| `static_fallback_items` | `sku_id` | 按大区/团长等级分层的静态热销兜底商品清单 |
| `lineage_vouchers` | `voucher_id` | 每次推荐签发的血缘凭证、`top_skus_json`、服务模式（在线/略超期缓存/静态兜底）、陈旧时长、熔断阶段与防篡改 `voucher_digest` |

## 3. 状态传播链路

1. **契约升版传播**：`contract_catalog.upgrade_contract()` 在 SQLite 事务内校验 `expected_lock_version` 并发布 `v2` 契约，随后 `staleness_guard.invalidate_stale_entries()` 标记旧版本缓存失效，下一次选品请求在 `staleness_guard` 命中 `STALE_CONTRACT_VERSION` / `INVALIDATED` 并重新执行 `window_extractor` + `transform_migrator` 生成新矩阵，最终 `repurchase_rank` 按 `v2` 权重精排并由 `lineage_voucher` 记录新指纹。
2. **熔断兜底与自愈传播（按区域独立）**：每个大区使用独立开关键与失败计数。在线特征拉取超出 `timeout_budget_ms` 或缺失率超过 `max_missing_ratio` 时，`timeout_cushion` 立即降级并递增该区域 `consecutive_failures`；达到阈值后持久化为 `circuit_open`，此后该区域请求在抽取前即被门控短路，**不跑特征抽取与精排**，直接出静态热销兜底单。冷却 `cooldown_seconds` 结束后首个请求经乐观锁原子切换为 `half_open` 并成为唯一探针：探针成功才闭合为 `normal` 并清零计数，失败则以新的冷却窗重新 `circuit_open` 继续兜底。降级时若存在仅 TTL 超期、仍在 `stale_grace_seconds` 宽限窗内且契约版本/指纹/转换哈希完全一致的快照，则复用该略超期缓存保住个性化（`stale_cache_ranked`）；版本漂移、显式失效或超出宽限窗则退回静态榜。所有服务模式、陈旧时长与熔断阶段均由 `lineage_voucher` 写入凭证摘要供审计对账。

## 4. HTTP JSON 接口规范

| Method | Path | 说明 | 状态码 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 服务健康状态、WAL 模式与当前熔断开关状态 | `200` |
| `GET` | `/routes` | 接口路由元信息 | `200` |
| `GET` | `/api/contracts` | 查询特征契约版本列表 | `200` |
| `POST` | `/api/contracts/migrate` | 乐观锁升版特征契约并失效陈旧缓存 | `200` / `409` / `400` |
| `POST` | `/api/recommend` | 单条团长选品推荐与血缘凭证签发 | `200` / `400` |
| `POST` | `/api/recommend/batch` | 批量拼批推荐（与单条输出严格逐项一致） | `200` / `400` |
| `POST` | `/api/cushion` | 乐观锁更新熔断兜底开关状态 | `200` / `409` / `400` |
| `GET` | `/api/vouchers` | 查询历史血缘回执 | `200` |
| `GET` | `/api/audit` | 跨模块契约窗、缓存、熔断状态与凭证一致性对账 | `200` |
| `POST` | `/api/eval` | 离线排序指标安全评测（NDCG@K、Recall@K、MRR、HitRate） | `200` / `400` |

## 5. CLI 子命令规范

入口：`python3 -m grocery_feat_mesh.cli [--db PATH] <subcommand>`

- `demo`：运行完整基线演进与对账流程（v1 首次计算 -> 缓存命中 -> v2 升版 -> 重算 -> 审计）。
- `degraded`：运行脏数据与降级演练（未来订单阻断、超时降级、高缺失率降级、空候选与零正样本评测）。
- `migrate-contract`：执行 v1 -> v2 契约升版。
- `recommend`：针对指定团长执行在线特征抽取、缓存检查、精排、熔断判断与凭证签发。
- `set-cushion`：通过乐观锁切换持久化兜底开关。
- `audit`：输出窗口重叠、熔断开关与血缘凭证对账报告。
