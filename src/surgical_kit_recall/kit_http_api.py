"""纯标准库骨科跟台备包诊断与配发 HTTP 接口（ThreadingHTTPServer）。"""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from surgical_kit_recall.consumption_feedback import (
    OrderConsumptionConfirmedError,
    RecommendationSnapshotMissingError,
    StaleRevisionConflict,
    UnknownConsumptionLineError,
)
from surgical_kit_recall.dispatch_workflow import SurgicalKitWorkflow

ENDPOINTS_SPEC: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "desc": "运行健康探针与当前注册证停售快照版本"},
    {"method": "GET", "path": "/routes", "desc": "列出全部配包检索与禁售联动 API 路由"},
    {"method": "GET", "path": "/v1/bans", "desc": "查看当前生效的注册证停售快照与重叠冲突"},
    {"method": "POST", "path": "/v1/bans", "desc": "发布新版注册证停售黑名单规则集"},
    {"method": "POST", "path": "/v1/dispatch", "desc": "单条或批量手术申请单接单、多路召回、停售拦截与配包留痕"},
    {"method": "GET", "path": "/v1/ledger", "desc": "查询历史无菌配包台账与原子 JSON 凭证完整性审计"},
    {"method": "POST", "path": "/v1/consumption", "desc": "术后耗用回传/更正（含加领件与凭证对齐状态），返回召回准入裁决与历史版本"},
    {"method": "POST", "path": "/v1/consumption/align-vouchers", "desc": "原发包/加领件凭证补齐，重新裁决挂起耗用行并推进历史版本"},
    {"method": "GET", "path": "/v1/consumption", "desc": "查询耗用行最新态、事件流水、不可变历史版本链与推荐命中指标"},
    {"method": "GET", "path": "/v1/history-versions", "desc": "列出闭环历史版本链及各版本案例数与内容哈希"},
)

# M8 领域冲突类错误映射为 409，其余参数类错误保持 400
FEEDBACK_CONFLICT_ERRORS = (
    OrderConsumptionConfirmedError,
    StaleRevisionConflict,
    UnknownConsumptionLineError,
    RecommendationSnapshotMissingError,
)


class KitRecallHTTPServer(ThreadingHTTPServer):
    """绑定骨科配包编排工作流的多线程 HTTP 服务器。"""

    allow_reuse_address = True

    def __init__(self, bind_addr: tuple[str, int], workflow: SurgicalKitWorkflow) -> None:
        self.workflow = workflow
        super().__init__(bind_addr, KitRecallRequestHandler)


class KitRecallRequestHandler(BaseHTTPRequestHandler):
    """基于路由表分发的 JSON API 请求处理器。"""

    server: KitRecallHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _write_json(self, code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _parse_body(self) -> dict[str, Any]:
        length_hdr = self.headers.get("Content-Length", "0")
        length = int(length_hdr) if length_hdr.isdigit() else 0
        if length <= 0:
            return {}
        parsed = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("REQUEST_BODY_MUST_BE_JSON_OBJECT")
        return parsed

    def _handle_get_health(self, _params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return HTTPStatus.OK, self.server.workflow.runtime_probe()

    def _handle_get_routes(self, _params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return HTTPStatus.OK, {"endpoints": list(ENDPOINTS_SPEC)}

    def _handle_get_bans(self, _params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        snap = self.server.workflow.current_ban_snapshot()
        return HTTPStatus.OK, {
            "snapshot": snap.to_summary(),
            "rules": [rule.to_dict() for rule in snap.rules],
        }

    def _handle_get_ledger(self, params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        order_id = params.get("order_id", [None])[0]
        ban_hash = params.get("ban_snapshot_hash", [None])[0]
        limit = int(params.get("limit", ["30"])[0])
        rows = self.server.workflow.dispatch_log.list_dispatches(
            order_id=order_id,
            ban_snapshot_hash=ban_hash,
            limit=limit,
        )
        return HTTPStatus.OK, {
            "audit": self.server.workflow.dispatch_log.audit_ledger().to_dict(),
            "dispatches": [entry.to_dict() for entry in rows],
        }

    def _handle_post_bans(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        rules = body.get("rules")
        if not isinstance(rules, list):
            raise ValueError("RULES_FIELD_MUST_BE_LIST")
        policy_ver = body.get("policy_version")
        reject_overlap = body.get("reject_on_overlap")
        summary = self.server.workflow.load_ban_rules(
            rules,
            policy_version=str(policy_ver) if policy_ver else None,
            reject_on_overlap=bool(reject_overlap) if reject_overlap is not None else None,
        )
        return HTTPStatus.OK, {"snapshot": summary}

    def _handle_post_dispatch(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        packer = str(body.get("packer_name") or "api_packer")
        batch_id = body.get("batch_id")
        if isinstance(body.get("orders"), list):
            result = self.server.workflow.process_order_records(
                body["orders"],
                packer_name=packer,
                batch_id=str(batch_id) if batch_id else None,
            )
            return HTTPStatus.OK, result
        if isinstance(body.get("order"), dict):
            batch = self.server.workflow.intake.intake_records([body["order"]])
            if batch.rejected:
                return HTTPStatus.BAD_REQUEST, {
                    "error": "ORDER_REJECTED",
                    "rejected": batch.rejected[0].to_dict(),
                }
            return HTTPStatus.OK, self.server.workflow.plan_single_order(
                batch.accepted[0],
                packer_name=packer,
                batch_id=str(batch_id) if batch_id else None,
            )
        raise ValueError("PROVIDE_ORDER_OR_ORDERS_PAYLOAD")

    def _handle_post_consumption(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        events = body.get("events")
        if not isinstance(events, list) or not events:
            raise ValueError("EVENTS_FIELD_MUST_BE_NON_EMPTY_LIST")
        confirm = bool(body.get("confirm_order", True))
        return HTTPStatus.OK, self.server.workflow.report_consumption_events(
            events, confirm_order=confirm
        )

    def _handle_post_align_vouchers(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        order_id = body.get("order_id")
        sku_codes = body.get("sku_codes")
        if not order_id or not isinstance(sku_codes, list) or not sku_codes:
            raise ValueError("ORDER_ID_AND_NON_EMPTY_SKU_CODES_REQUIRED")
        return HTTPStatus.OK, self.server.workflow.align_consumption_vouchers(
            str(order_id), [str(item) for item in sku_codes]
        )

    def _handle_get_consumption(self, params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        order_id = params.get("order_id", [None])[0]
        return HTTPStatus.OK, self.server.workflow.consumption_feedback_overview(
            order_id=order_id
        )

    def _handle_get_history_versions(self, _params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        workflow = self.server.workflow
        versions = [item.to_dict() for item in workflow.feedback.list_versions()]
        return HTTPStatus.OK, {
            "current_version_no": workflow.feedback.latest_version().version_no,
            "versions": versions,
        }

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        params = parse_qs(parsed.query)
        get_table: dict[str, Callable[[dict[str, list[str]]], tuple[int, dict[str, Any]]]] = {
            "/healthz": self._handle_get_health,
            "/routes": self._handle_get_routes,
            "/v1/bans": self._handle_get_bans,
            "/v1/ledger": self._handle_get_ledger,
            "/v1/consumption": self._handle_get_consumption,
            "/v1/history-versions": self._handle_get_history_versions,
        }
        handler = get_table.get(route)
        if handler is None:
            self._write_json(HTTPStatus.NOT_FOUND, {"error": f"UNKNOWN_ENDPOINT:{route}"})
            return
        try:
            status, payload = handler(params)
            self._write_json(status, payload)
        except FEEDBACK_CONFLICT_ERRORS as exc:
            self._write_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except Exception as exc:
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        post_table: dict[str, Callable[[dict[str, Any]], tuple[int, dict[str, Any]]]] = {
            "/v1/bans": self._handle_post_bans,
            "/v1/dispatch": self._handle_post_dispatch,
            "/v1/consumption": self._handle_post_consumption,
            "/v1/consumption/align-vouchers": self._handle_post_align_vouchers,
        }
        handler = post_table.get(route)
        if handler is None:
            self._write_json(HTTPStatus.NOT_FOUND, {"error": f"UNKNOWN_ENDPOINT:{route}"})
            return
        try:
            body = self._parse_body()
            status, payload = handler(body)
            self._write_json(status, payload)
        except FEEDBACK_CONFLICT_ERRORS as exc:
            self._write_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._write_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


def serve_kit_api(workflow: SurgicalKitWorkflow, host: str = "0.0.0.0", port: int = 8000) -> None:
    """启动阻塞式骨科备包 HTTP 诊断与配发服务。"""
    httpd = KitRecallHTTPServer((host, int(port)), workflow)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
