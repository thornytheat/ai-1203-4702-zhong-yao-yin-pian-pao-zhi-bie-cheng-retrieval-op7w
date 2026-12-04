> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 中药饮片炮制别称检索（herb_decoction_query）

面向医院中药房调剂审核员的处方饮片地方俗称查询改写、药典炮制规范修订版管理与配伍禁忌拦截后端系统。仅依赖 Python 3.11 标准库，无需安装第三方包。

## 核心能力

- **处方饮片切分与字符偏移对齐**：识别炮制前缀（如蜜炙、醋炙、酒炙、法制）、括号炮制注记与全半角剂量，支持 Emoji、全角符号与组合变音符混排并保留精确原文 `[char_begin, char_end)` 切片。
- **药典修订版与等价类归并**：使用并查集将地方俗称与药典正名归并为输入顺序无关的等价类并选举规范代表元；对半开生效窗 `[valid_from, valid_until)` 重叠修订版打标 `WINDOW_OVERLAP` 并拒绝激活。
- **炮制工艺展开与缓存治理**：展开前先做有向环检测并报告环路径；缓存键绑定引擎版本、策略摘要与药典修订哈希，上游变动即刻自动失效。
- **多路饮片召回与空集安全**：结合字符 n-gram BM25、炮制适配度与性味归经属性匹配；无命中或全负样本桶返回约定状态 `NO_MATCHING_HERB` 与零除保护指标。
- **配伍禁忌显式优先级裁决**：对十八反、十九畏、妊娠禁用/慎用与炮制减毒注记按显式数值优先级仲裁并输出冲突报告，任意打乱规则加载顺序结果保持不变。
- **异构校准排序与分布外拒识**：以分位数 + RRF 融合消除多路量纲差异并叠加 IPS 位置纠偏；采用温度缩放降低概率校准误差（ECE），并以自由能门限对非药材噪声触发 `OOD_REJECTED`。
- **处方审单追踪账本**：将审方结论绑定到药典修订哈希写入 SQLite WAL，并支持原子临时文件替换生成带 SHA-256 校验封条的 JSON 快照。
- **分段传输接收与缺口感知裁定**：按段持久化乱序到达的处方文字，断线重传凭内容摘要幂等去重（药味剂量不重复），撤回片段终态隔离、晚到重传不进方；缺口未齐只放行已收段内完整句段的候选并扣下整方结论，连写别称被段边界切开时仅给词典严格前缀的待定候选以防认错药，补齐后产出可追到 `[char_begin, char_end)` 原字的审单与召回变化依据。

## 快速开始

```bash
# 1. 导入饮片库、初始药典修订版与配伍禁忌规则
PYTHONPATH=src python3 -m herb_decoction_query bootstrap

# 2. 审单正常处方
PYTHONPATH=src python3 -m herb_decoction_query screen \
  --prescription "🌿 醋元胡（醋炙）９ｇ、蜜甘草６ｇ、酒军６ｇ" \
  --preferred-method "醋炙"

# 3. 运行脏数据退化探针（窗口重叠、炮制环、OOD 噪声与多规则冲突）
PYTHONPATH=src python3 -m herb_decoction_query probe-dirty

# 4. 提交新药典修订版并查看账本状态与导出原子快照
PYTHONPATH=src python3 -m herb_decoction_query revise-dict \
  --json-file sample_data/pharmacopoeia_rev_dirty.json \
  --key valid_next_revision
PYTHONPATH=src python3 -m herb_decoction_query ledger-inspect --write-snapshot

# 5. 启动纯标准库 HTTP 网关（默认监听 8000，compose 映射至 18321）
PYTHONPATH=src python3 -m herb_decoction_query listen --bind 127.0.0.1 --port 8000

# 6. 脚本化演示分段接收：乱序到达、幂等重传、跨界残片待定、补齐后原字追溯审单
PYTHONPATH=src python3 -m herb_decoction_query stream-demo
```

## 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

## HTTP 接口

- `GET /healthz`：存活探针与 SQLite WAL 状态检查
- `GET /routes`：返回已注册接口清单
- `GET /v1/ledger/overview`：查询数据库统计、当前生效药典版本与缓存状态
- `GET /v1/pharmacopoeia/revisions`：列出药典修订历史与重叠冲突标记
- `POST /v1/pharmacopoeia/activate`：提交新药典修订版（窗口重叠返回 HTTP 409）
- `POST /v1/prescriptions/screen`：执行处方饮片解析、改写、召回、配伍审核与校准排序
- `GET /v1/audit/entries`：按修订版筛选处方审单账本
- `POST /v1/audit/snapshot`：原子导出带 SHA-256 封条的 JSON 审计快照
- `POST /v1/streams/open`：开流，声明 `stream_id`、`rx_id` 与总段数
- `POST /v1/streams/segments`：幂等投递一段原文（重传同摘要去重，异摘要 409；撤回段重传被拒）
- `POST /v1/streams/withdraw`：撤回指定段，置终态 `WITHDRAWN`
- `GET /v1/streams/status?stream_id=...`：查缺口、分段台账与审单状态
- `POST /v1/streams/provisional-query`：缺口未齐时的临时裁定（扣下整方结论，跨界残片只给待定前缀候选）
- `POST /v1/streams/finalize`：缺口补齐后还原逐字全文并出带原字依据的审单（缺口未齐返回 409）
