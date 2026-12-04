# 深度与架构登记文档

- 领域分类：AI/ML - 搜索与推荐
- 核心场景：处方饮片地方俗称查询改写、药典炮制规范词典修订生效与配伍禁忌审核拦截
- 运行基线：Python 3.11 纯标准库（SQLite WAL + `http.server.ThreadingHTTPServer` + `argparse`）

## 功能模块

| 编号 | 模块名称 | 核心职责 | 跨模块依赖 | 核心代码 | 独立测试 |
|---|---|---|---|---|---|
| M1 | 处方饮片切分与偏移 | 处方饮片句段切分、炮制前缀与剂量提取及字符级 `[char_begin, char_end)` 对齐 | 无 | `src/herb_decoction_query/herb_span_parser/service.py` | `tests/test_herb_span_parser.py` |
| M2 | 药典修订与等价类表 | 药典版本 SQLite WAL 持久化、并查集等价类代表元归并与生效窗重叠检测 | `decoction_vault` | `src/herb_decoction_query/pharmacopoeia_reg/service.py` | `tests/test_pharmacopoeia_reg.py` |
| M3 | 炮制工艺与别称展开 | 炮制工艺/地方别称有向展开、环路拦截及上游修订/策略摘要变动缓存失效 | `M1`, `M2` | `src/herb_decoction_query/processing_expander/service.py` | `tests/test_processing_expander.py` |
| M4 | 饮片倒排与属性召回 | 字符 n-gram BM25、炮制适配与归经属性多路召回及空正样本安全返回 | `M1`, `M3`, `decoction_vault` | `src/herb_decoction_query/materia_retriever/service.py` | `tests/test_materia_retriever.py` |
| M5 | 配伍禁忌优先裁决 | 十八反、十九畏与妊娠禁忌显式数值优先级仲裁、顺序无关判定与冲突报告 | `M4`, `decoction_vault` | `src/herb_decoction_query/contraindication_guard/service.py` | `tests/test_contraindication_guard.py` |
| M6 | 炮制校准与拒识排序 | 异构分数分位数/RRF 融合、IPS 位置纠偏、温度缩放降低 ECE 与自由能 OOD 拒识 | `M4`, `M5` | `src/herb_decoction_query/dosage_ranker/service.py` | `tests/test_dosage_ranker.py` |
| M7 | 处方审单追溯账本 | 绑定药典修订哈希与策略指纹的审单落库与原子 JSON 封条快照导出 | `M2`, `M3`, `M5`, `M6`, `decoction_vault` | `src/herb_decoction_query/prescription_audit/service.py` | `tests/test_prescription_audit.py` |
| M8 | 分段接收与临时裁定 | 乱序分段持久化、幂等重传去重、撤回终态、缺口感知的临时候选裁定与补齐后原字追溯审单 | `M1`, `M2`, `M3`, `M4`, `M7`, `decoction_vault` | `src/herb_decoction_query/segmented_intake/service.py` | `tests/test_segmented_intake.py` |

## 深度陷阱登记（TRAP）

| TRAP 编号 | 风险现象 | 工程处理方案 | 处理位置 | 验证测试 |
|---|---|---|---|---|
| TRAP-45 | 处方含全角数字括号、组合变音符与 Emoji 混排导致饮片切回原文偏移错位 | 按源字符簇建立折叠映射表并在切分后还原 `[char_begin, char_end)` 逐字校验 | `src/herb_decoction_query/herb_span_parser/service.py:52` | `tests/test_herb_span_parser.py::TestHerbSpanParser::test_trap45_emoji_fullwidth_brackets_and_combining_marks_offsets` |
| TRAP-22 | 同一饮片存在多个地方俗称时输入合并顺序不同导致规范正名漂移 | 采用并查集等价类归并，按药典正名集合与确定性排序键选举唯一代表元 | `src/herb_decoction_query/pharmacopoeia_reg/service.py:73` | `tests/test_pharmacopoeia_reg.py::TestPharmacopoeiaReg::test_trap22_shuffled_alias_pairs_produce_identical_equivalence_classes_and_representative` |
| TRAP-25 | 两版药典炮制规范生效时间窗重叠导致同一时点取版含糊 | 校验半开区间 `[valid_from, valid_until)` 相交并打标 `WINDOW_OVERLAP`，拒绝替换现行版本 | `src/herb_decoction_query/pharmacopoeia_reg/service.py:128` | `tests/test_pharmacopoeia_reg.py::TestPharmacopoeiaReg::test_trap25_overlapping_effective_window_marked_and_not_activated` |
| TRAP-54 | 炮制别名映射成环导致死循环或修订版/策略变更后复用陈旧缓存 | 展开前执行 DFS 环检测输出环路径，缓存键绑定引擎版本+策略摘要+修订哈希自动失效 | `src/herb_decoction_query/processing_expander/service.py:72` | `tests/test_processing_expander.py::TestProcessingExpander::test_trap54_new_pharmacopoeia_revision_evicts_stale_expansion_cache` |
| TRAP-43 | 处方饮片无命中或评估集无正样本时触发 `0/0` 异常或假高指标 | 返回 `NO_MATCHING_HERB` / `EMPTY_POSITIVE_SET` 约定状态并零除保护输出 PR-AUC/F1/NDCG | `src/herb_decoction_query/materia_retriever/service.py:179` | `tests/test_materia_retriever.py::TestMateriaRetriever::test_trap43_empty_query_hits_return_no_matching_herb_without_zero_division` |
| TRAP-19 | 十八反禁令、妊娠禁忌与地方减毒注记同时命中时结果依赖规则书写顺序 | 按显式优先级权重（100>85>70>50>30）与规则 ID 裁决并记录被覆盖规则冲突报告 | `src/herb_decoction_query/contraindication_guard/service.py:108` | `tests/test_contraindication_guard.py::TestContraindicationGuard::test_trap19_rule_order_permutations_yield_identical_verdict_and_winner` |
| TRAP-50 | BM25、炮制适配与属性重叠异构分数直接相加被高量纲垄断且受调剂曝光位偏置影响 | 采用分位数与 RRF 秩融合保障尺度不变性，并施加截断 IPS 权重提升尾部高适配饮片 | `src/herb_decoction_query/dosage_ranker/service.py:55` | `tests/test_dosage_ranker.py::TestDosageRanker::test_trap50_channel_scaling_invariance_under_rrf_quantile` |
| TRAP-44 | 未校准原始打分对噪声查询给出过高置信度并导致误放行 | 温度缩放校准概率使 ECE 显著下降，结合自由能与词法覆盖门限对分布外噪声触发 `OOD_REJECTED` | `src/herb_decoction_query/dosage_ranker/service.py:114` | `tests/test_dosage_ranker.py::TestDosageRanker::test_trap44_temperature_scaling_reduces_ece_on_overconfident_logits` |
| TRAP-61 | 末段先到、中间缺段时仍按已收文字下整方结论 | 分段状态机按缺口索引维持 `COLLECTING`，finalize 在缺口未齐时拒绝（HTTP 409），临时查询强制 `withheld_verdict=true` | `src/herb_decoction_query/segmented_intake/service.py` | `tests/test_segmented_intake.py::TestSegmentLifecycle::test_last_segment_arrives_first_with_middle_gap_never_concludes` |
| TRAP-62 | 同段断线重传被重复计入，药味剂量翻倍 | 以 `(stream_id, segment_index)` 唯一存储并比对内容 SHA-256，一致重传回 `DUPLICATE_IGNORED`，冲突回 `SEGMENT_CONTENT_CONFLICT` | `src/herb_decoction_query/segmented_intake/service.py` | `tests/test_segmented_intake.py::TestSegmentLifecycle::test_retry_same_segment_is_idempotent_and_never_double_counts` |
| TRAP-63 | 撤回片段随晚到传输记录再次送达后重新进方 | 撤回为终态 `WITHDRAWN`，任何后续相同内容送达回 `REDELIVERY_REJECTED_WITHDRAWN`，装配只拼接 `RECEIVED` 段 | `src/herb_decoction_query/segmented_intake/service.py` | `tests/test_segmented_intake.py::TestSegmentLifecycle::test_withdrawn_fragment_rejected_on_late_redelivery_and_kept_out_of_formula` |
| TRAP-64 | 连写别称（如“酒炒大黄”）被段边界切开，单查残字“黄/酒炒大”认错药 | 硬边界先于折叠切分，跨界文字只接受词典严格前缀候选（`PREFIX_PENDING`，不可放行），残字无前缀回 `PENDING_NO_PREFIX_MATCH`，多饮片共享前缀回 `PENDING_AMBIGUOUS_PREFIX` | `src/herb_decoction_query/segmented_intake/service.py` | `tests/test_segmented_intake.py::TestProvisionalAdjudication::test_run_on_alias_boundary_fragment_is_withheld_not_misrecognized` |
| TRAP-65 | 补齐后无法解释临时候选为何变化、追不到原字 | 持久化每次临时查询快照，finalize 以全局原字区间（含跨界残片的邻接吸收关系）对照最终召回，输出 `recall_change_evidence` 原字依据 | `src/herb_decoction_query/workflow.py` | `tests/test_segmented_intake.py::TestFinalAuditAndTraceability::test_recall_change_evidence_cites_original_characters_after_gap_closes` |
