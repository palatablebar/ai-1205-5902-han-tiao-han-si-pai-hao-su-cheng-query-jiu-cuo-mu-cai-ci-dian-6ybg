# 接口与契约规范 (`SPEC.md`)

## 1. 服务契约概览

`welding_rod_query` 对外暴露纯标准库 `ThreadingHTTPServer` HTTP JSON 接口与命令行工具，端口默认为容器内 `8000`（Compose 映射宿主机 `18702`），状态存储通过环境变量 `WELD_DB_PATH` 指定（默认 `/app/var/welding_query.db`）。

## 2. HTTP API 规范

### 2.1 `GET /healthz`
- 返回 `200 OK`：
```json
{
  "status": "ok",
  "service": "welding-rod-query",
  "revision": 1,
  "version_tag": "dict-v2026.12.01-base",
  "config_hash": "4d3c...",
  "journal_mode": "wal"
}
```

### 2.2 `GET /routes`
- 返回 `200 OK`，列出所有受支持路由及方法摘要。

### 2.3 `POST /api/v1/welding/query`
- 请求体字段：
  - `query` (string, 必填)：焊工原始查询文本（允许包含全角字符、Emoji 与车间俗称）。
  - `base_metal` (string, 可选)：母材钢号，未提供时从查询文本提取。
  - `service_temp_c` (integer, 可选)：服役最低冲击试验温度（℃），允许 `-35` 这类两档之间的中间温度；未提供时依次取查询文本提取温度、当前激活灰度策略的母材 `grade_temp_overrides[grade].default_temp_c`、版本级 `default_service_temp_c`（旧的母材词典默认温度不再作为兜底）。
  - `expected_config_hash` (string, 可选)：调用方期望命中的词典 `config_hash`，不匹配时返回 `409 Conflict`。
  - `override_logits` (array[float], 可选)：校准探针原始 logits，用于 `±500` 极端数值稳定性检验。
- 成功响应 `200 OK`：返回 `trace_id`、`config_hash`、`version_tag`、`effective_service_temp_c`、`temp_default_source`（`request` / `query_text` / `active_policy_default`）、`lexer`、`base_metal`、`rewrite_graph`、`toughness_gate`（含插值后的 `required_kv2_joules` / `max_hydrogen_ml`、`passed` 新余量、`blocked_tickets` 与 `evidence_gaps` / `insufficient_evidence`）、顶层 `evidence_gaps`、`calibration`、`final_recommendations`（含 `kv2_margin_joules` / `hydrogen_margin_ml` / `margin_ratio`）与 `ledger_entry`。
- 中间温度判定规则：`-20℃` 与 `-40℃` 等相邻策略档之间的 KV2 门槛与扩散氢上限按温度线性插值；焊材实测温度包络之外（服务温度低于该焊材最冷实测点）的候选不参与插值放行，返回 `INSUFFICIENT_LOW_TEMP_EVIDENCE` 阻断单与中文证据不足说明，且不出现在 `final_recommendations` 中。门禁达标后，新的 `margin_ratio` 余量作为特征交给 M5 候选排序。

### 2.4 `POST /api/v1/welding/canary/publish`
- 请求体字段：
  - `expected_revision` (integer, 可选，默认当前修订号)
  - `version_tag` (string, 默认 `dict-v2026.12.05-arctic`)
  - `canary_percent` (integer, `[0, 100]`)
  - `policy_overrides` (object, 可选)
- 乐观锁冲突响应 `409 Conflict`：当数据库当前 `revision != expected_revision` 时拒绝提交。

### 2.5 `POST /api/v1/welding/canary/revert`
- 请求体字段：`expected_revision` (integer)、`operator` (string)、`reason` (string)。
- 将激活策略恢复为修订号 `1` 的基线策略并递增修订号，同时向 M3/M4/M7 广播失效。

### 2.6 `GET /api/v1/welding/ledger/summary`
- 返回 `WeldAuditLedgerService` 汇总快照，包含 `active_config_hash`、`total_queries`、`ood_rejected_count`、`blocked_tickets_total`、`top_grades` 与 `cache_hit`。

## 3. CLI 子命令规范

- `demo`：运行 `sample_data/welder_queries.json`，输出 JSON 结果摘要。
- `degraded`：运行 `sample_data/dirty_welding_cases.json`，校验字节 Offset 还原、环路消除、降级拦截、低温阻断、极端 logits 与 OOD 拒识。
- `normalize --query ... [--metal ...] [--temp ...]`：执行单条查询改写并输出完整决策 JSON。
- `rollout --action status|publish|revert [--version ...] [--canary-pct ...] [--expected-revision ...]`：查看或变更词典灰度版本。
