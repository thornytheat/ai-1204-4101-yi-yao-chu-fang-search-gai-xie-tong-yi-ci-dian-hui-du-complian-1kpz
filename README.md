> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# rx_synonym_router

医药电商处方/OTC搜索查询改写、通用名同义词典灰度生效与合规词拦截引擎（Python 3.11 纯标准库实现，无第三方依赖）。

## 核心能力

- **中英剂型混合分词与偏移保真（`pharma_tokenizer`）**：支持全角字符、合字单位（`㎎`→`mg`）、组合重音、零宽字符与 Emoji 清洗，保留每个归一化词元到原始输入字符串的精确字符区间。
- **剂量与剂型结构化解析（`dosage_extractor`）**：解析单剂量、复方浓度比（`100mg/5ml`）、包装规格（`20mg*7片`）、中文单位（`50毫克`）及缓释/肠溶/滴剂/注射液等剂型与给药途径。
- **词典版本灰度发布与回滚（`lexicon_release`）**：基于 SQLite WAL 存储词典版本，强制校验 `[effective_from, effective_to) × [bucket_start, bucket_end)` 窗口重叠，支持确定性用户分桶灰度、事务回滚与原子 JSON 清单快照；发布/回滚/单桶撤版均幂等，系统裁定切词表隔离范围（默认按版本严格隔离）并把不可变版本词表快照钉到每次改写上。
- **顺序无关通用名归并与指纹缓存（`generic_expander`）**：通过无向并查集将商品名/通用名/英文名归并为确定性等价类；展开缓存按词典指纹隔离，发布或回滚后自动失效旧缓存。
- **优先级合规拦截与 OOD 拒识（`rx_compliance_gate`）**：按监管动作优先级仲裁麻醉药、精神药、处方药与 OTC 规则，签发合规禁售阻断单；对分布外未知编码执行温度缩放置信度校准并降级复核。
- **束搜索改写保护与查询树编译（`query_tree_builder`）**：内置重复 n-gram 抑制与展开词数上限，编译输出带版本号与权重提升的 `MUST / SHOULD / FILTER / MUST_NOT` 查询 AST 与 DSL。
- **可审计回执账本与回滚对账（`rewrite_audit_log`）**：SQLite WAL 持久化每次改写与阻断回执，记录 6 个上游模块血缘、SHA-256 链式防篡改摘要及回滚前后的决策差异报告。

## 目录结构

```text
.
├── configs/rx_policy.json          # 分词、剂量、缓存、合规与束搜索策略配置
├── docs/
│   ├── DEPTH.md                    # 模块清单、DAG 与深度防错矩阵
│   └── SPEC.md                     # 数据表、HTTP API 与 CLI 契约规范
├── sample_data/                    # 正常/脏查询样例与 v1/v2/冲突词典载荷
├── src/rx_synonym_router/
│   ├── core/lexicon_db.py          # SQLite WAL、原子清单写入与异常定义
│   ├── pharma_tokenizer/           # M1：NFKC 偏移保真分词
│   ├── dosage_extractor/           # M2：剂量与剂型抽取
│   ├── lexicon_release/            # M3：词典版本、灰度窗口注册表、词表隔离裁定与版本钉选
│   │   ├── version_vocab.py        #      系统裁定 STRICT_VERSION/SHARED_CHANNEL 与指纹词表快照
│   ├── generic_expander/           # M4：无序等价类与指纹隔离缓存
│   ├── rx_compliance_gate/         # M5：优先级合规拦截与 OOD 校准
│   ├── query_tree_builder/         # M6：束搜索改写与查询 AST 编译
│   ├── rewrite_audit_log/          # M7：哈希链审计账本与回滚对账
│   ├── cli.py                      # 命令行入口
│   └── api.py                      # 纯标准库 HTTP JSON 服务
├── tests/                          # 7 个模块独立测试 + 端到端集成 + 版本钉选/隔离/幂等测试（共 60 用例）
├── Dockerfile
├── compose.yaml
├── pyproject.toml
└── requirements.txt
```

## 快速运行

### 1. 运行全部单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与降级压测

```bash
# 常规改写、灰度 v2 生效与回滚对账演示
PYTHONPATH=src python3 -m rx_synonym_router.cli demo

# 脏查询、窗口重叠拒绝、禁售拦截与 OOD 拒识验证
PYTHONPATH=src python3 -m rx_synonym_router.cli degraded

# 单条查询改写
PYTHONPATH=src python3 -m rx_synonym_router.cli rewrite --query "芬必得布洛芬缓释胶囊300mg"
```

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m rx_synonym_router.api --host 127.0.0.1 --port 18201
```

常用接口：

- `GET http://127.0.0.1:18201/healthz`
- `GET http://127.0.0.1:18201/routes`
- `POST http://127.0.0.1:18201/api/rewrite`
- `POST http://127.0.0.1:18201/api/lexicon/publish`（同内容重复发布幂等）
- `POST http://127.0.0.1:18201/api/lexicon/rollback`（重复回滚幂等）
- `POST http://127.0.0.1:18201/api/lexicon/withdraw`（单桶撤版，邻桶无损）
- `GET http://127.0.0.1:18201/api/audit`

### 4. 容器构建与启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18201/healthz
```
