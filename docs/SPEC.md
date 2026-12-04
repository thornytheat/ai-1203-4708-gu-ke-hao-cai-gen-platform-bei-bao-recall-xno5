# 骨科耗材跟台备包召回技术规格（SPEC）

## 1. 业务背景与目标

骨科手术跟台备包需在术前根据手术部位、入路方式、主植入物目标尺寸与临床备注，快速拼装主钉板、锁定螺钉与配套导向套筒，并在出库前确保任何被药监召回、注册证过期、灭菌批次留置或临近无菌效期下限的耗材绝对不被放行。同时，配包结果需留存与当时停售快照强绑定的可验证电子凭证，便于术后追溯。

## 2. 模块拓扑与依赖边界

系统按 7 个独立领域子包组织，严格遵循有向无环依赖（DAG），跨子包调用仅通过各子包 `__init__.py` 公开门面进行：

```text
M1 surgery_order_intake ──┬──▶ M2 implant_spec_recall ──┐
                          ├──▶ M3 tray_compat_graph  ───┼──▶ M6 kit_rank_fuser ──▶ M7 sterile_dispatch_log
                          ├──▶ M4 case_history_recall ──┘           ▲
                          │                                         │
                  M5 license_ban_enforcer ──────────────────────────┘
                  (亦被 M3 注入用于停售节点剪枝与快照哈希绑定)
```

编排层 `dispatch_workflow.py` 串联 M1–M7，`vault_storage.py` 封装 SQLite WAL 存储表，`kit_cli.py` 与 `kit_http_api.py` 提供薄入口。

## 3. 核心数据契约

### 3.1 手术申请单（M1 `SurgicalOrder`）
- 字符串保形编码：`order_id`、`hospital_code`、`requested_sku`、`requested_license` 仅接受字符串，严禁经数值类型转型导致前导零丢失。
- 校验规则：`surgery_date` 须满足合法 `YYYY-MM-DD`；`anatomy` 必填；`target_diameter_mm` ∈ `(0.5, 40.0]`、`target_length_mm` ∈ `(5.0, 500.0]`、`quantity` ∈ `[1, 64]`。
- 脏单策略：单条字段异常不会中断整批，记录原因并写入 `OrderIntakeBatch.rejected`。

### 3.2 注册证停售规则与快照（M5 `LicenseBanSnapshot`）
- 规则动作：`BLOCK`（硬拦截）与 `ALLOW_WITH_WARN`（附提示放行）。
- 优先级档位：见 `configs/ban_policy.json`（`NMPA_RECALL_BAN=100` > `LICENSE_EXPIRED_BAN=90` > `STERILITY_LOT_HOLD=75` > `HOSPITAL_TEMP_LIMIT=50` > `EMERGENCY_WAIVER=30`）。
- 生效时间窗：统一采用左闭右开 `[effective_from, effective_to)`，相邻窗口（前窗终点等于后窗起点）视为零重叠，交集非空时生成 `VersionOverlapConflict`，并在 `strict_overlap_reject=true` 时拒绝发布。
- 快照指纹：对规范化排序后的规则与策略版本计算 SHA-256 `snapshot_hash`，持久化至 SQLite `ban_snapshots` 表。

### 3.3 三路召回与融合校准（M2 / M3 / M4 / M6）
- **M2 规格召回**：综合解剖部位匹配、入路匹配、词袋余弦相似度与直径/长度高斯核；空目录或空正样本评估批次返回显式状态与有限指标，不产生除零或伪高分。
- **M3 托盘兼容图谱**：建图前使用 Kahn 拓扑排序检测阶段环依赖；缓存键由 `ban_snapshot_hash` 与图超参（`max_hops`、`hop_decay`、`catalog_digest`）联合哈希构成，任意变更自动失效重建。
- **M4 历史跟台召回**：根据历史展示位次计算位置倾向分 `p(r) = 1 / (1 + ln(1 + r))^gamma` 并采用截断 IPS 权重纠偏；批推理采用动态填充 + 精确长度掩码，单条与混长批量推理误差控制在 `1e-9` 内。
- **M6 融合与 OOD 拒识**：各路先转 RRF + 百分位秩分数再按 `configs/fusion_calibration.json` 权重融合，单路线性放大 1000 倍不改变排序；停售命中直接移出 `approved_items` 并写入 `blocked_items`；未知解剖部位或低支持度高能量样本触发 `OOD_REJECTED`；全候选取空或全被拦截返回 `ALL_BLOCKED` / `NO_CANDIDATE` 安全态。

### 3.4 持久化与原子凭证（M7 `SterileDispatchLogService`）
- SQLite 开启 `PRAGMA journal_mode=WAL` 与 `synchronous=NORMAL`，表 `sterile_dispatches` 通过 `ban_snapshot_hash` 关联当时停售规则快照。
- 凭证文件通过临时文件写入、`fsync` 后 `os.replace` 原子落盘至 `export_dir`，并记录 canonical JSON 的 SHA-256；`verify_receipt` 可检出文件缺失或任何字节篡改。

### 3.5 耗用回传闭环与版本化历史召回（M8 `ConsumptionFeedbackService`）
- **推荐顺位固化**：排台备包入口（融合裁决后）将当次实际展示的 SKU 与位次写入 `recommendation_snapshots`，每申请单一条且不可变，重复进入只回放原快照；快照同时记录该单使用的历史版本号与停售快照哈希。
- **批次版本钉选**：排台批次开始时在 `recall_batch_pins` 钉选当前最新历史版本；批次内全部单据基于同一版 `CaseHistoryRecallEngine` 召回。排台批次与术后耗用补报并发时，补报产生的新版本只影响后续批次，不改变在途批次的召回口径。
- **耗用事件模型**：`consumption_event_journal` 仅追加，`event_id` 为幂等键（重复投递回放首次裁决）；`consumption_lines` 按 `(order_id, sku_code, revision)` 保留全部修订，更正以新修订追加，旧修订永不就地覆盖。
- **确认与迟到保护**：`REPORT` 事件在单据确认后，对已存在耗材行的迟到旧上报抛出 `ORDER_CONSUMPTION_CONFIRMED`（HTTP 409）；全新耗材行（术后加领补报）仍允许补录。`CORRECTION` 必须携带 `expected_revision`，乐观并发号不匹配返回 `STALE_REVISION`。
- **召回准入裁决矩阵**（`adjudicate_recall_eligibility`）：
  - 凭证已对齐：直接 `ADMITTED`；展示过计推荐命中，从未展示的准入但不计命中。
  - 凭证未对齐 + 加领件（`ADD_ON_REQUISITION`）+ 当次推荐展示过：临时 `ADMITTED`（`ADD_ON_DISPLAYED_PROVISIONAL`），计推荐命中。
  - 凭证未对齐 + 加领件 + 从未展示：`HELD`，等凭证补齐。
  - 凭证未对齐 + 原发包（`ORIGINAL_PACK`）：`HELD`，等原发包凭证对齐。
  - 未展示过的耗材在任何路径下都不计推荐命中；其进入召回时使用合成位次 `NON_DISPLAYED_SYNTHETIC_RANK`，仅参与共现学习。
- **凭证补齐再裁决**：`VOUCHER_ALIGNMENT` 事件对挂起行重跑裁决，满足条件转 `ADMITTED` 并推进历史版本；已对齐行重复对齐为无操作，不新增修订。
- **不可变历史版本**：准入集合每次实际变化（新准入、挂起转准入、更正移除/改量）都在 `history_versions` 追加全量案例快照（基线案例 + 反馈案例），附 `version_hash`；旧版本永不就地修改，任意版本均可重建 M4 引擎，版本链可完整审计。
- **指标口径**：`FeedbackMetrics` 区分 `recommendation_hits`、`admitted_displayed_lines` 与 `admitted_non_displayed_lines`；推荐命中率 = 命中数 / 展示过且准入的行数，未展示准入行不进入命中分母。

## 4. 配置文件说明

- `configs/ban_policy.json`：定义 `policy_version`、`default_shelf_buffer_days`、`priority_tiers` 与 `strict_overlap_reject`。
- `configs/fusion_calibration.json`：定义 `fusion_version`、`rrf_k`、`channel_weights`、`compat_max_hops`、`compat_hop_decay`、`history_ips_gamma`、`calibration_temperature`、`ood_energy_threshold`、`ood_min_channel_support`、`top_k`。

## 5. 样例数据与预期行为

- `sample_data/implant_catalog.json`：包含股骨远端、胫骨平台与腰椎耗材，覆盖前导零编码（如 `008412`、`008490`、`000931`、`000990`）。
- `sample_data/license_bans_2026.json`：对 `008490` 同时存在高/低优先级停售规则与时间窗重叠案例。
- `sample_data/surgical_cases_history.jsonl`：历史跟台记录与展示位次 `display_ranks`。
- `sample_data/consumption_events_sample.jsonl`：术后耗用回传样例，覆盖原发包已对齐准入、加领件未对齐临时准入/挂起与原发包凭证待补挂起。
- `sample_data/orthopedic_orders_mixed.csv`：混合 6 条申请单——`004201`~`004203` 为正常单（`004201` 触发停售拦截 `008490`），`004204` 为颅底 OOD 单触发拒识，`004205`（非法日期）与 `004206`（缺部位与非法维度）进入脏单隔离。
