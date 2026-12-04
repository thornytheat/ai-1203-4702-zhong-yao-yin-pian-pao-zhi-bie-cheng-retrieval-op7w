# 处方饮片检索与审方数据契约规范

## 1. 持久化存储模型（SQLite WAL）

`DecoctionVault` 在 `PRAGMA journal_mode=WAL` 下维护六张核心数据表：

- `pharmacopoeia_revisions`：记录药典版本、修订编号、半开生效时间窗 `[valid_from, valid_until)`、生命周期状态（`CURRENT` / `SUPERSEDED` / `REJECTED_OVERLAP`）、冲突标记与内容摘要 `revision_digest`。
- `herb_alias_edges`：保存原始地方俗称到目标饮片的有向边、地域标签与药典编码。
- `herb_canonical_groups`：保存经并查集等价类归并后的成员到规范代表元映射表，确保重启后查询结果稳定。
- `materia_catalog`：医院中药房饮片目录，含炮制方法、性味、归经、配伍族属、孕产风险等级、剂量范围与历史调剂位次。
- `incompatibility_rules`：十八反、十九畏、妊娠禁用/慎用及地方经验注记规则库。
- `prescription_reviews`：处方审单账本，将审方结论、阻断饮片清单与当前生效药典修订哈希及策略摘要绑定落库。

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
