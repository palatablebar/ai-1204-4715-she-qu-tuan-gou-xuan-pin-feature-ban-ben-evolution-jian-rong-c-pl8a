# 工程深度与模块设计登记 (`DEPTH.md`)

- 项目：社区团购选品特征版本演进兼容与超时兜底引擎 (`grocery_feat_mesh`)
- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 交互形态：CLI/API（纯 Python 3.11 标准库，无第三方依赖）
- 持久化状态：SQLite WAL (`src/grocery_feat_mesh/core/mesh_vault.py`)

## 功能模块

| 编号 | 模块子包 | 核心职责与跨模块传播 | 核心实现文件 | 独立测试 |
| --- | --- | --- | --- | --- |
| M1 | `contract_catalog` | 选品特征契约版本目录、半开生效窗重叠检测与乐观锁升版 | `src/grocery_feat_mesh/contract_catalog/__init__.py` `src/grocery_feat_mesh/contract_catalog/contracts.py` `src/grocery_feat_mesh/contract_catalog/catalog_engine.py` `src/grocery_feat_mesh/contract_catalog/service.py` | `tests/test_contract_catalog.py` |
| M2 | `window_extractor` | 团长近 7/14/30 日半开时间窗 `[start, end)` 复购/核销特征 Point-in-Time 回溯抽取 | `src/grocery_feat_mesh/window_extractor/__init__.py` `src/grocery_feat_mesh/window_extractor/contracts.py` `src/grocery_feat_mesh/window_extractor/pit_engine.py` `src/grocery_feat_mesh/window_extractor/service.py` | `tests/test_window_extractor.py` |
| M3 | `transform_migrator` | 跨版本 v1/v2 特征列映射、缺失字段回填与 Welford 稳健标准化 | `src/grocery_feat_mesh/transform_migrator/__init__.py` `src/grocery_feat_mesh/transform_migrator/contracts.py` `src/grocery_feat_mesh/transform_migrator/welford_engine.py` `src/grocery_feat_mesh/transform_migrator/service.py` | `tests/test_transform_migrator.py` |
| M4 | `staleness_guard` | 特征快照 TTL 时效校验与基于契约版本/转换参数哈希的陈旧缓存自动失效重算 | `src/grocery_feat_mesh/staleness_guard/__init__.py` `src/grocery_feat_mesh/staleness_guard/contracts.py` `src/grocery_feat_mesh/staleness_guard/cache_guard.py` `src/grocery_feat_mesh/staleness_guard/service.py` | `tests/test_staleness_guard.py` |
| M5 | `repurchase_rank` | 单条与批量严格一致（Batch Invariance）复购倾向精排及零正样本安全离线评测 | `src/grocery_feat_mesh/repurchase_rank/__init__.py` `src/grocery_feat_mesh/repurchase_rank/contracts.py` `src/grocery_feat_mesh/repurchase_rank/ranker_engine.py` `src/grocery_feat_mesh/repurchase_rank/service.py` | `tests/test_repurchase_rank.py` |
| M6 | `timeout_cushion` | 特征超时/高缺失率熔断降级至静态热销兜底表与乐观锁开关持久化 | `src/grocery_feat_mesh/timeout_cushion/__init__.py` `src/grocery_feat_mesh/timeout_cushion/contracts.py` `src/grocery_feat_mesh/timeout_cushion/cushion_engine.py` `src/grocery_feat_mesh/timeout_cushion/service.py` | `tests/test_timeout_cushion.py` |
| M7 | `lineage_voucher` | 选品推荐血缘回执签发、SHA-256 完整性校验与跨模块版本一致性对账 | `src/grocery_feat_mesh/lineage_voucher/__init__.py` `src/grocery_feat_mesh/lineage_voucher/contracts.py` `src/grocery_feat_mesh/lineage_voucher/voucher_engine.py` `src/grocery_feat_mesh/lineage_voucher/service.py` | `tests/test_lineage_voucher.py` |

## 陷阱登记

| 陷阱编号 | 工程风险与防退化约束 | 处理位置 | 测试 |
| --- | --- | --- | --- |
| TRAP-23 | 团长滚动历史统计窗口采用半开区间 `[start, end)`，起点包含、终点排除，边界订单不重不漏 | `src/grocery_feat_mesh/window_extractor/pit_engine.py` | `tests/test_window_extractor.py::TestWindowExtractor::test_half_open_boundary_exact_inclusion_and_exclusion_trap_23` |
| TRAP-25 | 选品特征契约版本生效时间窗重叠检测与冲突区间标记，相邻窗不误报、交叉窗必拦截 | `src/grocery_feat_mesh/contract_catalog/catalog_engine.py` | `tests/test_contract_catalog.py::TestContractCatalog::test_reject_overlapping_effective_windows_trap_25` |
| TRAP-26 | 特征契约升版与超时兜底开关更新采用 SQLite 事务乐观锁（CAS），拒绝陈旧版本号覆盖提交 | `src/grocery_feat_mesh/core/mesh_vault.py` `src/grocery_feat_mesh/contract_catalog/service.py` `src/grocery_feat_mesh/timeout_cushion/service.py` | `tests/test_contract_catalog.py::TestContractCatalog::test_upgrade_contract_optimistic_lock_rejects_stale_commit_trap_26` `tests/test_timeout_cushion.py::TestTimeoutCushion::test_switch_update_optimistic_lock_rejects_stale_commit_trap_26` |
| TRAP-32 | Welford 单遍在线均值方差标准化防止大额交易偏移量浮点相消，并对全同价零方差列保护防 0/0 | `src/grocery_feat_mesh/transform_migrator/welford_engine.py` | `tests/test_transform_migrator.py::TestTransformMigrator::test_welford_handles_large_gmv_offset_without_cancellation_trap_32` `tests/test_transform_migrator.py::TestTransformMigrator::test_constant_price_zero_variance_guard_avoids_nan_trap_32` |
| TRAP-42 | 滚动复购与核销特征严格按请求时刻 `as_of` Point-in-Time 回溯，增删改未来订单日志绝不改变当前特征 | `src/grocery_feat_mesh/window_extractor/pit_engine.py` | `tests/test_window_extractor.py::TestWindowExtractor::test_mutating_future_orders_never_changes_current_features_trap_42` |
| TRAP-43 | 零可用候选商品、空静态兜底池与零正样本离线评测查询防 0/0 除零崩溃，返回显式状态码 | `src/grocery_feat_mesh/repurchase_rank/ranker_engine.py` `src/grocery_feat_mesh/timeout_cushion/service.py` | `tests/test_repurchase_rank.py::TestRepurchaseRank::test_empty_candidate_list_returns_explicit_status_trap_43` `tests/test_repurchase_rank.py::TestRepurchaseRank::test_offline_eval_zero_positives_no_division_by_zero_trap_43` `tests/test_timeout_cushion.py::TestTimeoutCushion::test_empty_region_fallback_returns_explicit_empty_code_trap_43` |
| TRAP-53 | 单条团长选品请求与批量拼批推理采用独立确定性特征向量和固定顺序 `math.fsum` 求和，评分排序逐项一致 | `src/grocery_feat_mesh/repurchase_rank/ranker_engine.py` `src/grocery_feat_mesh/repurchase_rank/service.py` | `tests/test_repurchase_rank.py::TestRepurchaseRank::test_single_vs_batch_inference_strict_batch_invariance_trap_53` |
| TRAP-54 | 特征契约版本、Schema 指纹或转换参数哈希任一变更后，自动拒绝陈旧特征缓存并触发重算写回 | `src/grocery_feat_mesh/staleness_guard/cache_guard.py` `src/grocery_feat_mesh/staleness_guard/service.py` | `tests/test_staleness_guard.py::TestStalenessGuard::test_contract_version_change_rejects_stale_cache_and_recomputes_trap_54` `tests/test_staleness_guard.py::TestStalenessGuard::test_transform_parameter_hash_change_rejects_stale_cache_trap_54` |
