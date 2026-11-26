"""最小 JSON HTTP 接口与无套接字路由分发。"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .service import HandoffError, HandoffService


def _json_body(body: bytes | str | dict[str, Any] | None) -> dict[str, Any]:
    if body is None or body == b"" or body == "":
        return {}
    if isinstance(body, dict):
        return body
    if isinstance(body, bytes):
        text = body.decode("utf-8")
    else:
        text = body
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise HandoffError(f"请求体不是合法 JSON: {exc}", ) from exc
    if not isinstance(value, dict):
        raise HandoffError("请求体必须是 JSON 对象")
    return value


def _query(query: str) -> dict[str, str]:
    parsed = parse_qs(query)
    return {k: v[-1] for k, v in parsed.items() if v}


def dispatch(
    service: HandoffService,
    method: str,
    path: str,
    body: bytes | str | dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any] | list[Any]]:
    """分发一个 API 请求；测试可直接调用本函数而不监听端口。"""
    url = urlparse(path)
    parts = [p for p in url.path.split("/") if p]
    # data/intake.json 的资料名词别名；子资源路径与 /api/applications 完全一致。
    if len(parts) >= 2 and parts[:2] == ["api", "intake"]:
        parts[1] = "applications"
    q = _query(url.query)
    method = method.upper()
    data = _json_body(body)

    try:
        # Root / health / reference
        if not parts and method == "GET":
            return 200, {
                "name": "accessible-textbook-handoff",
                "docs": "/api/contract",
                "endpoints": [
                    "/api/health",
                    "/api/catalog",
                    "/api/editor/graph",
                    "/api/applications",
                    "/api/commissions",
                    "/api/outputs",
                    "/api/deliveries",
                    "/api/corrections",
                    "/api/schools/{school}/board",
                    "/api/vendors/{vendor}/board",
                    "/api/verifiers/queue",
                ],
            }
        if parts == ["api", "health"] and method == "GET":
            return 200, {"ok": True, "current_version": service.get_meta("current_version")}
        if parts == ["api", "contract"] and method == "GET":
            contract_path = Path(__file__).resolve().parents[1] / "docs" / "api.md"
            return 200, {"contract_markdown": contract_path.read_text(encoding="utf-8") if contract_path.exists() else ""}
        if parts == ["api", "catalog"] and method == "GET":
            return 200, service.catalog()
        if parts == ["api", "editor", "graph"] and method == "GET":
            return 200, service.editor_graph()
        if parts == ["api", "vendors"] and method == "GET":
            vendors = []
            for row in service.catalog()["vendors"]:
                vendors.append({**row, "capacity": service.vendor_capacity(row["id"])})
            return 200, {"vendors": vendors}
        if parts == ["api", "modes"] and method == "GET":
            return 200, {"modes": service.catalog()["modes"]}
        if parts == ["api", "chapters"] and method == "GET":
            return 200, {"chapters": service.catalog()["chapters"]}
        if parts == ["api", "materials"] and method == "GET":
            return 200, {"materials": service.catalog()["materials"]}
        if parts == ["api", "audit"] and method == "GET":
            return 200, {"events": service.list_audit(int(q.get("limit", "100")))}

        # Applications
        if parts == ["api", "applications"]:
            if method == "GET":
                return 200, {"applications": service.list_applications(q.get("school"))}
            if method == "POST":
                return 201, service.create_application(data)

        if len(parts) >= 3 and parts[:2] == ["api", "applications"]:
            app_id = parts[2]
            if len(parts) == 3 and method == "GET":
                return 200, service.application_detail(app_id)
            if len(parts) == 4 and parts[3] == "plan" and method == "GET":
                return 200, service.delivery_plan(app_id, q.get("requested_mode") or q.get("mode"))
            if len(parts) == 4 and parts[3] == "confirm-temporary" and method == "POST":
                return 201, service.confirm_temporary_mode(app_id, data)
            if len(parts) == 4 and parts[3] == "commissions":
                if method == "GET":
                    return 200, {"commissions": service.list_commissions(application_id=app_id)}
                if method == "POST":
                    if data.get("all") or data.get("auto"):
                        return 201, service.create_application_commissions(app_id, data)
                    data["application_id"] = app_id
                    return 201, service.create_commission(data)
            if len(parts) == 4 and parts[3] in {"claim", "delivery"} and method == "POST":
                return 201, service.claim_delivery(app_id, data)

        # School / vendor / verifier boards
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "schools" and method == "GET":
            return 200, service.school_board(parts[2])
        if len(parts) == 4 and parts[:2] == ["api", "schools"] and parts[3] == "board" and method == "GET":
            return 200, service.school_board(parts[2])
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "vendors" and method == "GET":
            return 200, service.vendor_board(parts[2])
        if len(parts) == 4 and parts[:2] == ["api", "vendors"] and parts[3] == "board" and method == "GET":
            return 200, service.vendor_board(parts[2])
        if parts in (["api", "verifiers", "queue"], ["api", "verifier", "queue"]) and method == "GET":
            return 200, service.verifier_queue()
        if parts == ["api", "verifications"] and method == "POST":
            output_id = data.get("output_id") or data.get("deliverable_id")
            if not output_id:
                raise HandoffError("verification 记录必须包含 output_id/deliverable_id")
            return 201, service.submit_verification(output_id, data)
        if parts == ["api", "claims"] and method == "POST":
            application_id = data.get("application_id")
            if not application_id:
                raise HandoffError("claim 记录必须包含 application_id")
            return 201, service.claim_delivery(application_id, data)

        # Commissions
        if parts == ["api", "commissions"]:
            if method == "GET":
                return 200, {
                    "commissions": service.list_commissions(
                        status=q.get("status"),
                        vendor=q.get("vendor"),
                        application_id=q.get("application_id"),
                    )
                }
            if method == "POST":
                return 201, service.create_commission(data)
        if parts == ["api", "commissions", "expire-due"] and method == "POST":
            return 200, service.expire_due_commissions(data.get("at") or q.get("at"))

        if len(parts) >= 3 and parts[:2] == ["api", "commissions"]:
            cid = parts[2]
            if len(parts) == 3 and method == "GET":
                return 200, service.get_commission(cid)
            if len(parts) == 4 and parts[3] == "claim" and method == "POST":
                return 200, service.claim_commission(cid, data.get("vendor_id"))
            if len(parts) == 4 and parts[3] == "cancel" and method == "POST":
                return 200, service.cancel_commission(
                    cid, actor=data.get("actor", "coordinator"), reason=data.get("reason")
                )
            if len(parts) == 4 and parts[3] == "expire" and method == "POST":
                return 200, service.expire_commission(
                    cid, actor=data.get("actor", "system"), reason=data.get("reason")
                )
            if len(parts) == 4 and parts[3] == "reassign" and method == "POST":
                return 200, service.reassign_commission(cid, data, actor=data.get("actor", "coordinator"))

        # Outputs / external receipts. “deliverables” follows the seed document name;
        # “deliveries” below means the school-facing claimed group record.
        if parts in (["api", "outputs"], ["api", "receipts"], ["api", "deliverables"]):
            if method == "GET":
                return 200, {
                    "outputs": service.list_outputs(
                        chapter=q.get("chapter"), mode=q.get("mode"), vendor=q.get("vendor")
                    )
                }
            if method == "POST":
                return 201, service.record_output(data)

        if len(parts) >= 3 and parts[:2] in (
            ["api", "outputs"],
            ["api", "receipts"],
            ["api", "deliverables"],
        ):
            oid = parts[2]
            if len(parts) == 3 and method == "GET":
                return 200, service.get_output(oid)
            if len(parts) == 4 and parts[3] == "verifications" and method == "POST":
                return 201, service.submit_verification(oid, data)

        # Deliveries
        if parts == ["api", "deliveries"] and method == "GET":
            return 200, {
                "deliveries": service.list_deliveries(
                    school=q.get("school"), application_id=q.get("application_id")
                )
            }
        if len(parts) >= 3 and parts[:2] == ["api", "deliveries"]:
            did = parts[2]
            if len(parts) == 3 and method == "GET":
                return 200, service.get_delivery(did)
            if len(parts) == 4 and parts[3] == "supplement" and method == "POST":
                return 201, service.supplement_temporary_delivery(did, data)
            if len(parts) == 4 and parts[3] == "corrections" and method == "POST":
                return 201, service.create_correction(did, data)

        # Corrections
        if parts == ["api", "corrections"]:
            if method == "GET":
                return 200, {"corrections": service.list_corrections(school=q.get("school"))}
            if method == "POST":
                raise HandoffError("请通过 /api/deliveries/{delivery_id}/corrections 对实际交付范围发起纠正")
        if len(parts) >= 3 and parts[:2] == ["api", "corrections"]:
            cor_id = parts[2]
            if len(parts) == 3 and method == "GET":
                return 200, service.get_correction(cor_id)
            if len(parts) == 4 and parts[3] == "resolve" and method == "POST":
                return 200, service.resolve_correction(cor_id, data)
            if len(parts) == 4 and parts[3] == "commissions" and method == "POST":
                correction = service.get_correction(cor_id)
                created = []
                for item in correction["items"]:
                    if item["status"] != "open" or item.get("new_commission_id"):
                        continue
                    payload = {
                        **data,
                        "application_id": correction["application_id"],
                        "chapter": item["chapter"],
                        "requested_mode": item["requested_mode"],
                        "mode": item["delivered_mode"],
                        "correction_id": cor_id,
                        "correction_item_id": item["id"],
                        "allow_alternative": True,
                    }
                    commission = service.create_commission(payload)
                    with service._lock:
                        service.db.execute(
                            "UPDATE correction_items SET new_commission_id=? WHERE id=?",
                            (commission["id"], item["id"]),
                        )
                        service.db.commit()
                    created.append(commission)
                return 201, {"commissions": created, "correction": service.get_correction(cor_id)}

        # Editor
        if parts == ["api", "editor", "revisions"] and method == "POST":
            return 200, service.confirm_edition(
                data["version"],
                actor=data.get("actor", "editor"),
                rebase_open=bool(data.get("rebase_open", True)),
                application_ids=data.get("application_ids"),
                rebase_commissions=bool(data.get("rebase_commissions", True)),
            )

        return 404, {"error": "接口不存在", "code": "not_found", "method": method, "path": path}

    except HandoffError as exc:
        return exc.status, exc.to_response()
    except KeyError as exc:
        return 400, {"error": f"缺少必要字段: {exc}", "code": "missing_field"}
    except (ValueError, TypeError) as exc:
        return 400, {"error": str(exc), "code": "bad_request"}


class HandoffHTTPHandler(BaseHTTPRequestHandler):
    service: HandoffService

    def _send(self, status: int, payload: dict[str, Any] | list[Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length else None
        # 本地 SQLite 服务用可重入锁串行化请求，避免线程服务器下的写竞争。
        with self.service._lock:  # noqa: SLF001 - 同包内的请求串行化边界
            status, payload = dispatch(self.service, self.command, self.path, body)
        self._send(status, payload)

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def do_PUT(self) -> None:  # noqa: N802
        self._handle()

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle()

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle()

    def log_message(self, fmt: str, *args: Any) -> None:
        # 测试和本地演练时保持控制台简洁；需要访问日志可用标准 logging 接管。
        return


def create_server(
    db_path: str | Path = ":memory:",
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    data_dir: str | Path | None = None,
) -> ThreadingHTTPServer:
    service = HandoffService(db_path, data_dir=data_dir)

    class ConfiguredHandler(HandoffHTTPHandler):
        pass

    ConfiguredHandler.service = service
    server = ThreadingHTTPServer((host, port), ConfiguredHandler)
    server.service = service  # type: ignore[attr-defined]
    return server
