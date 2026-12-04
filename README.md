> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 骨科耗材跟台备包召回（`surgical_kit_recall`）

面向骨科手术耗材跟台配包中心的多路召回、注册证停售强拦截与无菌配包台账系统。全部代码基于 Python 3.11 标准库实现，零第三方依赖，提供命令行工具与标准库 HTTP API。

## 核心能力

- **手术排台接单与脏单隔离（M1）**：强制以字符串保留 `order_id`、`hospital_code`、`requested_sku`、`requested_license` 的前导零，校验 ISO 日期、尺寸与数量边界，坏单落入隔离区而不阻断批次。
- **植入物规格/尺寸检索召回（M2）**：结合解剖部位、手术入路、规格词项权重与直径/长度高斯核相似度召回适配耗材，空目录与空正样本批次均安全返回。
- **托盘与工具兼容图谱召回（M3）**：基于有向无环图（DAG）检验阶段拓扑并在 2 跳兼容图上扩散召回配套螺钉/套筒，绑定停售快照哈希与超参哈希实现精确缓存失效。
- **历史跟台共现召回（M4）**：基于逆倾向加权（IPS）纠偏历史展示位置偏差，并通过动态长度掩码确保单条与混合长度批次推理结果严格一致。
- **注册证停售与效期强拦截（M5）**：以显式优先级与版本规则裁决多条冲突停售规则，按左闭右开区间检测生效时间窗重叠，并叠加无菌效期安全缓冲校验。
- **多路融合、置信度校准与 OOD 拒识（M6）**：采用 RRF 与分位数秩融合消除异构通道量纲差异，施加停售硬拦截，通过温度缩放降低校准误差（ECE），对罕见未见部位执行显式 OOD 拒识。
- **无菌配包留痕与防篡改台账（M7）**：在 SQLite WAL 持久化台账并绑定 `ban_snapshot_hash`，同步原子写出 JSON 配包凭证与 SHA-256 摘要，支持逐条核验篡改。
- **术后耗用回传与闭环历史召回（M8）**：排台备包入口固化当次推荐顺位；术后耗用按来源/凭证/展示三态裁决先入召回或挂起待补；确认后迟到旧上报不可覆盖、更正走乐观并发号；历史以 append-only 不可变版本存储，排台批次钉选同一版历史，未展示耗材进入共现学习但永不计推荐命中。

## 目录结构

```text
.
├── Dockerfile
├── compose.yaml
├── pyproject.toml
├── requirements.txt
├── configs/
│   ├── ban_policy.json
│   └── fusion_calibration.json
├── docs/
│   ├── DEPTH.md
│   └── SPEC.md
├── sample_data/
│   ├── implant_catalog.json
│   ├── license_bans_2026.json
│   ├── orthopedic_orders_mixed.csv
│   └── surgical_cases_history.jsonl
├── src/surgical_kit_recall/
│   ├── __init__.py
│   ├── __main__.py
│   ├── dispatch_workflow.py
│   ├── kit_cli.py
│   ├── kit_http_api.py
│   ├── vault_storage.py
│   ├── surgery_order_intake/
│   ├── implant_spec_recall/
│   ├── tray_compat_graph/
│   ├── case_history_recall/
│   ├── license_ban_enforcer/
│   ├── kit_rank_fuser/
│   ├── consumption_feedback/
│   └── sterile_dispatch_log/
└── tests/
    ├── test_surgery_order_intake.py
    ├── test_implant_spec_recall.py
    ├── test_tray_compat_graph.py
    ├── test_case_history_recall.py
    ├── test_license_ban_enforcer.py
    ├── test_kit_rank_fuser.py
    ├── test_consumption_feedback.py
    ├── test_sterile_dispatch_log.py
    └── test_e2e_workflow.py
```

## 快速运行

### 1. 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 常用命令

```bash
# 运行完整演示（前导零保形、停售拦截、OOD拒识、脏单隔离与台账审计）
PYTHONPATH=src python3 -m surgical_kit_recall \
  --vault-db /tmp/kit_demo.sqlite3 \
  --export-dir /tmp/kit_receipts \
  walkthrough

# 仅校验手术申请单 CSV 并输出隔离明细
PYTHONPATH=src python3 -m surgical_kit_recall \
  --vault-db /tmp/kit_demo.sqlite3 \
  --export-dir /tmp/kit_receipts \
  intake-orders --csv sample_data/orthopedic_orders_mixed.csv

# 导入新版停售规则集并检查时间窗重叠
PYTHONPATH=src python3 -m surgical_kit_recall \
  --vault-db /tmp/kit_demo.sqlite3 \
  --export-dir /tmp/kit_receipts \
  load-bans --rules sample_data/license_bans_2026.json

# 查询并核验台账与 JSON 凭证完整性
PYTHONPATH=src python3 -m surgical_kit_recall \
  --vault-db /tmp/kit_demo.sqlite3 \
  --export-dir /tmp/kit_receipts \
  audit-ledger --limit 20

# 回传术后耗用事件（JSONL，含加领件与凭证对齐状态），输出 ADMITTED/HELD/VOIDED 裁决
PYTHONPATH=src python3 -m surgical_kit_recall \
  --vault-db /tmp/kit_demo.sqlite3 \
  --export-dir /tmp/kit_receipts \
  report-consumption --jsonl sample_data/consumption_events_sample.jsonl

# 原发包/加领件凭证补齐后，对挂起耗用行重新裁决并推进历史版本
PYTHONPATH=src python3 -m surgical_kit_recall \
  --vault-db /tmp/kit_demo.sqlite3 \
  --export-dir /tmp/kit_receipts \
  align-vouchers --order-id 004201 --skus 008420

# 查看耗用行、事件流水、不可变历史版本链与推荐命中指标
PYTHONPATH=src python3 -m surgical_kit_recall \
  --vault-db /tmp/kit_demo.sqlite3 \
  --export-dir /tmp/kit_receipts \
  feedback-overview --order-id 004201
```

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m surgical_kit_recall \
  --vault-db /tmp/kit_demo.sqlite3 \
  --export-dir /tmp/kit_receipts \
  run-server --host 127.0.0.1 --port 18327
```

容器部署配置见 `Dockerfile` 与 `compose.yaml`（宿主机映射端口 `18327 -> 8000`）。

## HTTP API 端点

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 服务健康探针、SQLite WAL 状态与当前停售快照哈希 |
| `GET` | `/routes` | 返回全部已注册 HTTP 路由清单 |
| `GET` | `/v1/bans` | 查看当前生效的注册证停售快照、规则明细与重叠冲突 |
| `POST` | `/v1/bans` | 发布新版注册证停售规则集并触发图谱缓存失效 |
| `POST` | `/v1/dispatch` | 提交单条或批量手术申请单，返回配包结果、拦截证据与凭证路径 |
| `GET` | `/v1/ledger` | 查询历史无菌配包台账与原子凭证完整性审计摘要 |
| `POST` | `/v1/consumption` | 术后耗用回传/更正，返回召回准入裁决、推荐命中与历史版本（确认后迟到旧上报返回 409） |
| `POST` | `/v1/consumption/align-vouchers` | 凭证补齐后重新裁决挂起耗用行并推进历史版本 |
| `GET` | `/v1/consumption` | 查询耗用行最新态、事件流水与推荐命中指标（可按 `order_id` 过滤） |
| `GET` | `/v1/history-versions` | 列出闭环历史版本链、各版本案例数与内容哈希 |

## 相关文档

- 架构设计与数据契约：[docs/SPEC.md](docs/SPEC.md)
- 模块边界与风险点映射：[docs/DEPTH.md](docs/DEPTH.md)
