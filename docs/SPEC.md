# 处方饮片检索与审方数据契约规范

## 1. 持久化存储模型（SQLite WAL）

`DecoctionVault` 在 `PRAGMA journal_mode=WAL` 下维护六张核心数据表：

- `pharmacopoeia_revisions`：记录药典版本、修订编号、半开生效时间窗 `[valid_from, valid_until)`、生命周期状态（`CURRENT` / `SUPERSEDED` / `REJECTED_OVERLAP`）、冲突标记与内容摘要 `revision_digest`。
- `herb_alias_edges`：保存原始地方俗称到目标饮片的有向边、地域标签与药典编码。
- `herb_canonical_groups`：保存经并查集等价类归并后的成员到规范代表元映射表，确保重启后查询结果稳定。
- `materia_catalog`：医院中药房饮片目录，含炮制方法、性味、归经、配伍族属、孕产风险等级、剂量范围与历史调剂位次。
- `incompatibility_rules`：十八反、十九畏、妊娠禁用/慎用及地方经验注记规则库。
- `prescription_reviews`：处方审单账本，将审方结论、阻断饮片清单与当前生效药典修订哈希及策略摘要绑定落库。
- `rx_stream_segments`：分段传输账本，按 `(stream_id, segment_index)` 保存每段原文、内容 SHA-256 摘要、传输记录号与生命周期（`RECEIVED` / `WITHDRAWN`），重传凭摘要幂等去重。
- `rx_stream_states`：每张处方的分段装配状态机（`COLLECTING` / `COMPLETED` / `AUDITED`）、缺口索引、末段水位与绑定的审单 ID。
- `rx_provisional_queries`：缺口未齐时每次临时查询的快照（含当时缺口、临时裁定结果与查询号），供补齐后生成召回变化的原字依据。

## 2. 版本生效与下游传播链路

1. 通过 `PharmacopoeiaRegistry.register_revision` 提交修订版时，先完成等价类归并与半开时间窗重叠检测；存在重叠则写入 `REJECTED_OVERLAP` + `WINDOW_OVERLAP` 而不替换 `CURRENT`。
2. `ProcessingExpander.expand_prescription` 读取现行修订版，检查 `(engine_release, policy_digest, revision_digest)` 水位；任一变化立即清空旧缓存并重新验证无环后展开。
3. `MateriaRetriever` 执行多路倒排与归经属性召回，空命中时返回 `NO_MATCHING_HERB`。
4. `ContraindicationGuard` 对同方饮片对与患者孕产标记执行顺序无关的显式优先级裁决并生成冲突报告。
5. `DosageRanker` 完成分位数/RRF 融合、IPS 位置纠偏、温度缩放校准及自由能 OOD 拒识判定。
6. `PrescriptionAuditLedger` 将最终结果写入 SQLite 并通过临时文件 + `os.replace` 原子导出带 SHA-256 封条的 JSON 快照。

## 3. 状态码与裁决语义

- `APPROVED`：无配伍禁忌与 OOD 拒识，可正常调剂。
- `CAUTION_PASS`：触发妊娠慎用等提示级规则，需医师确认。
- `REVIEW_REQUIRED`：触发十九畏等复核级拦截。
- `BLOCKED`：触发十八反或妊娠禁用等高优先级硬阻断。
- `OOD_REJECTED`：非药材乱码或低覆盖低置信输入触发分布外拒识。
- `WINDOW_OVERLAP`：修订版生效窗重叠被拒，HTTP 网关返回 `409 Conflict`。

## 4. 分段传输接收与临时裁定语义（M8）

1. 客户端先 `POST /v1/streams/open` 声明 `stream_id`、`rx_id` 与 `total_segments`，随后按任意顺序 `POST /v1/streams/segments` 投递文本段；末段先到、中间缺失时状态保持 `COLLECTING`，缺口索引在回执中实时返回。
2. 同一段（同 `stream_id` + `segment_index`）断线重传：内容摘要一致返回 `DUPLICATE_IGNORED`，药味与剂量绝不重复计算；摘要不一致返回 `SEGMENT_CONTENT_CONFLICT` 与 HTTP 409，不覆盖已收原文。
3. `POST /v1/streams/withdraw` 将片段置为 `WITHDRAWN`；此后即使晚到的传输记录再次送达相同内容，也返回 `REDELIVERY_REJECTED_WITHDRAWN` 且该段文字永不进方。撤回是终态，更正须以新流重发。
4. 缺口未齐时 `POST /v1/streams/provisional-query` 只给临时裁定，`withheld_verdict=true`，禁止产生整方结论。被硬边界（段间断点）夹住的文字一律标记 `is_boundary_fragment`：
   - 完整落在已收段内的句段走真实 解析→展开→召回，返回 `RESOLVED` 且 `releasable=true` 的候选；
   - 跨界残片只允许“残字是词典词严格前缀”的候选，标 `PREFIX_PENDING` 且不可放行；残字为零词典前缀时返回 `PENDING_NO_PREFIX_MATCH`，多饮片共享前缀时返回 `PENDING_AMBIGUOUS_PREFIX`，杜绝单查残字认错药。
5. 仅当所有缺口闭合（状态 `COMPLETED`）才允许 `POST /v1/streams/finalize`：按段序还原逐字全文（无缺口时不含任何合成分隔符），复用 M1–M7 出审单，每个药味带 `[char_begin, char_end)` 原字切片，并将每次临时查询与最终召回对照生成 `recall_change_evidence`（临时/最终饮片编码、原字区间、原字是否变动），流状态置 `AUDITED` 并绑定 `review_id`。缺口未齐调用 finalize 返回 HTTP 409 `STREAM_STATE_CONFLICT`。
