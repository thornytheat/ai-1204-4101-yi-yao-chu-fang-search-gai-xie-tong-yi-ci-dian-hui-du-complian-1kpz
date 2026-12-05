# SPEC — rx_synonym_router 领域契约与接口规范

## 1. 业务目标与边界

`rx_synonym_router` 面向医药电商搜索前处理链路，解决三个核心工程问题：

1. **受版本约束的查询理解与改写**：把患者口语化、中英混排、含全角或特殊符号的购药输入归一化为保留原串偏移的词元，抽取剂量与剂型约束，按当前生效的通用名同义词典展开为可执行的布尔/加权查询树（AST）。
2. **灰度生效与事务回滚**：以 SQLite WAL 持久化词典版本，在二维区间（半开生效时间窗 × 半开流量桶）上强制排重，支持确定性分桶灰度发布与一键回滚，并同步更新下游缓存与合规规则。
3. **合规禁售拦截与可审计账本**：对麻醉药、一/二类精神药与处方药实施严格优先级仲裁；对分布外（OOD）未知字符串进行置信度拒识；每次改写或阻断均写入带 SHA-256 链式摘要的审计回执表。

## 2. 数据契约（SQLite WAL 表结构）

核心表均由 `src/rx_synonym_router/core/lexicon_db.py` 初始化并启用 `PRAGMA journal_mode=WAL` 与外键约束：

| 表名 | 主键 | 关键字段 | 业务语义 |
| --- | --- | --- | --- |
| `lexicon_versions` | `version_id` | `channel`, `status`, `effective_from`, `effective_to`, `bucket_start`, `bucket_end`, `fingerprint` | 词典版本主记录与二维生效窗口 |
| `lexicon_synonym_pairs` | `id` | `version_id`, `left_term`, `right_term`, `atc_code`, `otc_class` | 商品名/通用名/英文名无向同义边 |
| `lexicon_compliance_rules` | `id` | `version_id`, `rule_id`, `term`, `action`, `risk_category`, `priority`, `notice_code` | 版本绑定的合规禁售与处方校验规则 |
| `lexicon_rollback_events` | `event_id` | `channel`, `from_version_id`, `to_version_id`, `reason`, `operator`, `rolled_back_at` | 渠道词典回滚操作留痕 |
| `rewrite_audit_receipts` | `receipt_id` | `request_id`, `lexicon_version_id`, `lexicon_fingerprint`, `compliance_action`, `query_dsl`, `lineage_json`, `prev_chain_hash`, `chain_hash` | 链式防篡改改写回执与跨模块血缘 |

此外，每次词典发布与回滚会通过临时文件 + `fsync` + `os.replace` 原子写入 JSON 清单快照至 `manifest_dir`。

## 3. HTTP JSON API 规范

服务由 `rx_synonym_router.api` 基于 Python 3.11 `http.server.ThreadingHTTPServer` 暴露，默认容器监听 `0.0.0.0:8000`（Compose 映射宿主机 `18201`）：

| 方法 | 路径 | 说明 | 关键返回状态码 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 探活、SQLite WAL 模式、已注册版本数与审计链完整性状态 | `200` |
| `GET` | `/routes` | 返回完整路由目录 | `200` |
| `POST` | `/api/rewrite` | 执行患者购药搜索改写、合规仲裁与审计落库 | `200` / `400` / `404` |
| `POST` | `/api/lexicon/publish` | 发布词典版本并校验生效区间与流量桶重叠 | `201` / `400` / `409` |
| `POST` | `/api/lexicon/rollback` | 回滚指定渠道词典、失效旧缓存并输出影响对账报告 | `200` / `400` / `404` |
| `GET` | `/api/audit` | 按 `version_id` / `action` / `limit` 检索改写回执与缓存统计 | `200` / `400` |

### 3.1 `POST /api/rewrite` 请求与响应摘要

请求体：

```json
{
  "query": "芬必得布洛芬缓释胶囊300mg",
  "user_id": "u-10012",
  "channel": "app_search",
  "evaluated_at": "2026-12-01T10:00:00Z"
}
```

响应体包含：`request_id`、`receipt`（含 6 阶段 `lineage` 与 `chain_hash`）、`lexicon`、`dosage`、`expansion`、`compliance`（含 `block_notice` 或 `calibration`）、`query_tree`（含 `must`/`should`/`filter`/`must_not` 与 `dsl`）及 `highlights`（原串偏移切片）。

### 3.2 错误码映射

- `LEXICON_WINDOW_OVERLAP` → HTTP `409 Conflict`
- `LEXICON_VERSION_NOT_FOUND` → HTTP `404 Not Found`
- `QUERY_VALIDATION_ERROR` / `MISSING_FIELD` / `INVALID_JSON` → HTTP `400 Bad Request`

## 4. CLI 命令规范

通过 `PYTHONPATH=src python3 -m rx_synonym_router.cli <subcommand>` 调用，所有子命令输出标准 JSON：

- `demo`：隔离临时库跑通基线 v1 + 灰度 v2 发布、6 条常规购药查询改写、灰度命中验证、回滚对账与哈希链校验。
- `degraded`：隔离临时库验证窗口重叠拒绝（TRAP-25）、全角合字与 Emoji 偏移对齐（TRAP-45）、重复词泛洪剪枝（TRAP-49）、麻醉/精神药高优拦截（TRAP-19）及未知编码 OOD 拒识（TRAP-44）。
- `publish --file <json>`：发布词典版本至指定 SQLite DB。
- `rollback --channel <ch> --target-version <vid>`：回滚渠道并输出对账明细。
- `rewrite --query <q> [--user-id <u>] [--channel <ch>] [--at <iso>]`：单条查询实时改写。
- `audit [--version-id <vid>] [--action <act>] [--limit <n>]`：检索审计回执并验证哈希链。

## 5. 配置项（`configs/rx_policy.json`）

- `tokenizer`：查询最大字符数、零宽字符剥离、ASCII 大小写折叠与化学编码连字符保留开关。
- `dosage`：单次剂量异常上限（`max_single_mg`）、复方浓度解析开关。
- `expander`：LRU 缓存容量、每等价类最大展开别名数。
- `compliance`：校准温度 `calibration_temperature`、OOD 置信度阈值、词典覆盖率下限与动作优先级权重表。
- `beam_rewriter`：束宽 `beam_width`、全局展开词数预算 `max_expanded_terms`、单子句长度上限 `max_clause_length`、重复 n-gram 阶数与惩罚系数。
