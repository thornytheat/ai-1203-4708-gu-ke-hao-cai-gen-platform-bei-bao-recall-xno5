# 工程深度与风险点映射（DEPTH）

- **项目名称**：骨科耗材跟台备包召回（`surgical_kit_recall`）
- **所属分类**：`AI/ML - 搜索与推荐`
- **运行约束**：Python 3.11 纯标准库（零第三方依赖），SQLite WAL 持久化，支持 CLI 与 HTTP API 独立运行。

## 功能模块

| 模块编号 | 模块名称 | 核心职责 | 核心实现文件 | 独立单元测试 |
| --- | --- | --- | --- | --- |
| M1 | `surgery_order_intake` | 手术排台接单解析、前导零编码保形、临床分词与脏单隔离 | `src/surgical_kit_recall/surgery_order_intake/service.py` | `tests/test_surgery_order_intake.py` |
| M2 | `implant_spec_recall` | 植入物解剖部位/入路词项检索、尺寸高斯核召回与空正样本安全评估 | `src/surgical_kit_recall/implant_spec_recall/service.py` | `tests/test_implant_spec_recall.py` |
| M3 | `tray_compat_graph` | 托盘工具兼容图谱多跳召回、Kahn DAG 环检测与版本/超参哈希缓存失效 | `src/surgical_kit_recall/tray_compat_graph/service.py` | `tests/test_tray_compat_graph.py` |
| M4 | `case_history_recall` | 历史跟台共现召回、IPS 展示位置纠偏与动态填充掩码批不变推理 | `src/surgical_kit_recall/case_history_recall/service.py` | `tests/test_case_history_recall.py` |
| M5 | `license_ban_enforcer` | 注册证停售显式优先级裁决、冲突明细记录、左闭右开生效窗重叠检测与效期校验 | `src/surgical_kit_recall/license_ban_enforcer/service.py` | `tests/test_license_ban_enforcer.py` |
| M6 | `kit_rank_fuser` | 三路异构 RRF+分位数融合、停售硬拦截、温度缩放校准与 OOD 显式拒识 | `src/surgical_kit_recall/kit_rank_fuser/service.py` | `tests/test_kit_rank_fuser.py` |
| M7 | `sterile_dispatch_log` | 绑定停售快照哈希的 SQLite WAL 无菌配包台账、原子 JSON 凭证导出与防篡改核验 | `src/surgical_kit_recall/sterile_dispatch_log/service.py` | `tests/test_sterile_dispatch_log.py` |
| M8 | `consumption_feedback` | 推荐顺位固化、术后耗用回传裁决、凭证补齐再准入、不可变历史版本与批次版本钉选 | `src/surgical_kit_recall/consumption_feedback/service.py` | `tests/test_consumption_feedback.py` |

## 工程风险点（TRAP）映射

| 编号 | 风险主题 | 工程设计与防护机制 | 核心代码位置 | 验证测试用例 |
| --- | --- | --- | --- | --- |
| TRAP-08 | 编码前导零丢失与静默脏单 | `preserve_leading_zero_code` 拒绝整型输入并强制字符原样保形，CSV 读取全程按字符串解析，异常行入隔离列表 | `src/surgical_kit_recall/surgery_order_intake/service.py:23` | `tests/test_surgery_order_intake.py::TestSurgeryOrderIntake::test_trap08_csv_preserves_leading_zeros_in_codes` |
| TRAP-19 | 多规则冲突与顺序依赖 | `evaluate_item` 按 `(priority, action_severity, version_tag, rule_id)` 显式排序裁决，规则乱序结果恒定并输出完整冲突覆盖记录 | `src/surgical_kit_recall/license_ban_enforcer/service.py:246` | `tests/test_license_ban_enforcer.py::TestLicenseBanEnforcer::test_trap19_rule_priority_invariant_under_shuffled_rule_order` |
| TRAP-25 | 生效时间窗重叠与边界误判 | `detect_version_overlaps` 统一采用左闭右开 `[start, end)` 判定，相邻窗口零误报，重叠区间显式标记并在严格模式下阻断发布 | `src/surgical_kit_recall/license_ban_enforcer/service.py:40` | `tests/test_license_ban_enforcer.py::TestLicenseBanEnforcer::test_trap25_overlapping_effective_windows_detected_and_marked` |
| TRAP-43 | 空正样本除零与伪高分 / 全拦截退化 | `evaluate_spec_recall_batch` 跳过空正样本分母并返回有限统计；空目录或全候选被拦截返回 `ALL_BLOCKED` 安全态 | `src/surgical_kit_recall/implant_spec_recall/service.py:183` | `tests/test_implant_spec_recall.py::TestImplantSpecRecall::test_trap43_empty_positive_batch_eval_no_zero_division` |
| TRAP-44 | 置信度过自信与 OOD 未拒识 | `fit_temperature_scaler` 网格搜索最优温度降低 ECE/NLL；对未知解剖部位或低支持高能量样本返回 `OOD_REJECTED` 并压低置信度 | `src/surgical_kit_recall/kit_rank_fuser/service.py:79` | `tests/test_kit_rank_fuser.py::TestKitRankFuser::test_trap44_temperature_scaling_reduces_ece_and_nll` |
| TRAP-50 | 异构通道尺度失衡与历史位置偏差 | `_rank_based_channel_scores` 采用 RRF 与分位数秩融合保证 1000 倍尺度不变；M4 同步使用 IPS 权重纠偏位置展示偏差 | `src/surgical_kit_recall/kit_rank_fuser/service.py:115` | `tests/test_kit_rank_fuser.py::TestKitRankFuser::test_trap50_scaling_single_channel_by_1000x_preserves_fused_ranking` |
| TRAP-53 | 批推理填充污染导致样本间串扰 | `_infer_single_masked` 与 `recall_batch` 采用显式有效长度掩码截断填充槽位，保证单条与混长 batch=8 输出误差低于 `1e-9` | `src/surgical_kit_recall/case_history_recall/service.py:115` | `tests/test_case_history_recall.py::TestCaseHistoryRecall::test_trap53_batch_invariance_single_vs_mixed_length_batch_eight` |
| TRAP-54 | 图谱拓扑环依赖与过期缓存命中 | `validate_stage_dag` 基于 Kahn 算法拒绝环状阶段依赖；缓存键纳入 `ban_snapshot_hash` 与图超参哈希，变更即时失效 | `src/surgical_kit_recall/tray_compat_graph/service.py:20` | `tests/test_tray_compat_graph.py::TestTrayCompatGraph::test_trap54_ban_snapshot_change_invalidates_stale_graph_cache` |
| TRAP-61 | 已确认耗用被迟到旧记录覆盖 | 单据确认后对既有耗材行的 `REPORT` 抛 `ORDER_CONSUMPTION_CONFIRMED`；更正强制携带 `expected_revision` 做乐观并发校验，旧修订在 `consumption_lines` 全量保留 | `src/surgical_kit_recall/consumption_feedback/service.py:438` | `tests/test_consumption_feedback.py::TestConsumptionFeedbackService::test_confirmed_order_blocks_late_report_on_existing_line_but_allows_new_line` |
| TRAP-62 | 排台批次与耗用补报并发导致同批历史口径漂移 | `pin_batch` 在批次开始钉选不可变历史版本，批次内单据快照与引擎全部绑定该版本；新版本仅对后续批次可见 | `src/surgical_kit_recall/consumption_feedback/service.py:206` | `tests/test_consumption_feedback.py::TestConsumptionFeedbackService::test_batch_pin_keeps_one_history_version_even_when_consumption_arrives_mid_batch` |
| TRAP-63 | 加领件先签耗用但凭证未对齐的准入裁定 | `adjudicate_recall_eligibility` 区分来源/凭证/展示三态：展示过的加领件临时准入，未展示加领件与未对齐原发包挂起，凭证补齐事件再裁决准入 | `src/surgical_kit_recall/consumption_feedback/service.py:61` | `tests/test_consumption_feedback.py::TestAdjudicationRules` |
| TRAP-64 | 未展示耗材被误计为推荐命中 | 命中判定要求 `was_displayed AND ADMITTED`；未展示耗材以合成位次进入共现学习但永不计命中，命中率分母仅含展示过的准入行 | `src/surgical_kit_recall/consumption_feedback/service.py:491` | `tests/test_consumption_feedback.py::TestConsumptionFeedbackService::test_voucher_alignment_admits_held_line_without_recommendation_hit` |
| TRAP-65 | 历史就地改写导致旧批次无法复现 | `history_versions` 以 append-only 全量快照 + `version_hash` 存储，准入集合变化即落新版本，任意旧版本可独立重建 M4 召回引擎 | `src/surgical_kit_recall/consumption_feedback/service.py:171` | `tests/test_consumption_feedback.py::TestConsumptionFeedbackService::test_versions_are_immutable_and_old_engine_still_rebuildable` |

## 端到端与运维验证

- **端到端工作流测试**：`tests/test_e2e_workflow.py` 覆盖混合 CSV 批处理、新版停售规则触发图谱缓存失效、配置覆盖重算摘要、真实 HTTP 端点通信与 CLI 命令执行。
- **数据完整性审计**：M7 对每一笔配包记录同步维护 SQLite WAL 记录与磁盘原子 JSON 凭证，任意手工修改凭证内容均可被 `verify_receipt` 识别。
