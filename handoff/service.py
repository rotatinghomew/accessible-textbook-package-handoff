"""无障碍教材交接后端的核心领域服务。

仅使用 Python 标准库。服务同时提供：

* JSON 资料载入与 SQLite 持久化；
* 申请、委托、制作回执、核验、领取、临时读法、补正等领域规则；
* 面向学校、制作方、核验员和编辑的只读看板。

HTTP 层只做 JSON 与方法转发，业务规则全部集中在本类，便于直接被测试或
其他本地接口复用。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Iterable


STATUS_OPEN = "open"
STATUS_ACTIVE = "active"
STATUS_SUBMITTED = "submitted"
STATUS_REWORK = "rework"
STATUS_COMPLETED = "completed"
STATUS_CANCELLED = "cancelled"
STATUS_EXPIRED = "expired"
STATUS_REASSIGNED = "reassigned"

VENDOR_UNFINISHED = (STATUS_ACTIVE, STATUS_SUBMITTED, STATUS_REWORK)
# 制作方提交回执后即退出“正在制作”的容量占用；若核验退回 rework，再重新占用。
VENDOR_CAPACITY_STATUSES = (STATUS_ACTIVE, STATUS_REWORK)
COMMISSION_OPENISH = (STATUS_OPEN, STATUS_ACTIVE, STATUS_SUBMITTED, STATUS_REWORK)


class HandoffError(Exception):
    """所有可预期业务错误的基类。"""

    status = 400
    code = "bad_request"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_response(self) -> dict[str, Any]:
        return {"error": self.message, "code": self.code, **self.details}


class NotFound(HandoffError):
    status = 404
    code = "not_found"


class ValidationFailed(HandoffError):
    status = 400
    code = "validation_failed"


class Conflict(HandoffError):
    status = 409
    code = "conflict"


def _uuid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _loads(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (list, dict)):
        return value
    return json.loads(value)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _digest_set(values: Iterable[str]) -> list[str]:
    return sorted(set(values))


class HandoffService:
    """交接领域服务。一个实例封装一个 SQLite 数据库连接。"""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        data_dir: str | Path | None = None,
        today: Callable[[], date] | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self._lock = RLock()
        self._today_fn = today or date.today
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self._init_schema()
        if data_dir is not None:
            self.seed_data_dir(data_dir)

    # ------------------------------------------------------------------
    # 基础结构
    # ------------------------------------------------------------------

    def _init_schema(self) -> None:
        with self._lock:
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS materials (
                    id TEXT PRIMARY KEY,
                    release_name TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    name TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chapters (
                    id TEXT PRIMARY KEY,
                    version TEXT NOT NULL,
                    chapter TEXT NOT NULL,
                    materials_json TEXT NOT NULL,
                    UNIQUE(version, chapter)
                );

                CREATE TABLE IF NOT EXISTS vendors (
                    id TEXT PRIMARY KEY,
                    modes_json TEXT NOT NULL,
                    max_active INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS modes (
                    id TEXT PRIMARY KEY,
                    description TEXT NOT NULL,
                    mix_cover TEXT NOT NULL,
                    temporary_for_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS applications (
                    id TEXT PRIMARY KEY,
                    school TEXT NOT NULL,
                    selected_version TEXT NOT NULL,
                    effective_version TEXT NOT NULL,
                    chapters_json TEXT NOT NULL,
                    modes_json TEXT NOT NULL,
                    mix_ok INTEGER NOT NULL DEFAULT 0,
                    need_by TEXT,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS temporary_confirmations (
                    id TEXT PRIMARY KEY,
                    application_id TEXT NOT NULL,
                    chapter TEXT NOT NULL,
                    requested_mode TEXT NOT NULL,
                    temporary_mode TEXT NOT NULL,
                    confirmed_by TEXT NOT NULL,
                    confirmed_at TEXT NOT NULL,
                    note TEXT,
                    FOREIGN KEY(application_id) REFERENCES applications(id)
                );

                CREATE TABLE IF NOT EXISTS commissions (
                    id TEXT PRIMARY KEY,
                    application_id TEXT,
                    chapter TEXT NOT NULL,
                    requested_mode TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    version TEXT NOT NULL,
                    digests_json TEXT NOT NULL,
                    vendor_id TEXT,
                    status TEXT NOT NULL,
                    due TEXT,
                    expires_at TEXT,
                    parent_commission_id TEXT,
                    reassigned_to TEXT,
                    correction_id TEXT,
                    correction_item_id TEXT,
                    basis_changed INTEGER NOT NULL DEFAULT 0,
                    note TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS outputs (
                    id TEXT PRIMARY KEY,
                    source_record_id TEXT,
                    commission_id TEXT,
                    vendor TEXT NOT NULL,
                    chapter TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    digests_json TEXT NOT NULL,
                    manifest TEXT,
                    locator TEXT,
                    arrived TEXT,
                    recorded_at TEXT NOT NULL,
                    link_status TEXT NOT NULL,
                    link_note TEXT,
                    raw_json TEXT
                );

                CREATE TABLE IF NOT EXISTS verifications (
                    id TEXT PRIMARY KEY,
                    output_id TEXT NOT NULL,
                    verifier TEXT NOT NULL,
                    verified_at TEXT NOT NULL,
                    format_passed INTEGER NOT NULL,
                    content_passed INTEGER NOT NULL,
                    digest_match INTEGER NOT NULL,
                    matched_versions_json TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    reason TEXT,
                    adopt_after_takeover INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY(output_id) REFERENCES outputs(id)
                );

                CREATE TABLE IF NOT EXISTS deliveries (
                    id TEXT PRIMARY KEY,
                    application_id TEXT NOT NULL,
                    school TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    requested_mode TEXT,
                    mix_cover TEXT,
                    formal_complete INTEGER NOT NULL DEFAULT 0,
                    original_delivery_id TEXT,
                    correction_id TEXT,
                    note TEXT,
                    created_at TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS acceptances (
                    id TEXT PRIMARY KEY,
                    application_id TEXT NOT NULL,
                    school TEXT NOT NULL,
                    chapter TEXT NOT NULL,
                    requested_mode TEXT NOT NULL,
                    delivered_mode TEXT NOT NULL,
                    output_id TEXT NOT NULL,
                    delivery_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    basis_version TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'occupied',
                    correction_open INTEGER NOT NULL DEFAULT 0,
                    replaced_by TEXT,
                    created_at TEXT NOT NULL,
                    released_at TEXT
                );

                CREATE UNIQUE INDEX IF NOT EXISTS one_active_school_mode_slot
                    ON acceptances(application_id, chapter, delivered_mode)
                    WHERE status = 'occupied';

                CREATE TABLE IF NOT EXISTS delivery_items (
                    id TEXT PRIMARY KEY,
                    delivery_id TEXT NOT NULL,
                    ord INTEGER NOT NULL,
                    chapter TEXT NOT NULL,
                    requested_mode TEXT NOT NULL,
                    delivered_mode TEXT NOT NULL,
                    output_id TEXT NOT NULL,
                    acceptance_id TEXT NOT NULL,
                    temporary INTEGER NOT NULL DEFAULT 0,
                    basis_version TEXT NOT NULL,
                    digests_json TEXT NOT NULL,
                    manifest TEXT,
                    locator TEXT,
                    status TEXT NOT NULL DEFAULT 'delivered',
                    FOREIGN KEY(delivery_id) REFERENCES deliveries(id)
                );

                CREATE TABLE IF NOT EXISTS corrections (
                    id TEXT PRIMARY KEY,
                    delivery_id TEXT NOT NULL,
                    application_id TEXT NOT NULL,
                    school TEXT NOT NULL,
                    editor TEXT NOT NULL,
                    defect_code TEXT,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );

                CREATE TABLE IF NOT EXISTS correction_items (
                    id TEXT PRIMARY KEY,
                    correction_id TEXT NOT NULL,
                    delivery_item_id TEXT NOT NULL,
                    chapter TEXT NOT NULL,
                    requested_mode TEXT NOT NULL,
                    delivered_mode TEXT NOT NULL,
                    old_output_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    replacement_output_id TEXT,
                    replacement_delivery_id TEXT,
                    new_commission_id TEXT,
                    note TEXT
                );

                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at TEXT NOT NULL,
                    actor TEXT,
                    action TEXT NOT NULL,
                    entity_type TEXT,
                    entity_id TEXT,
                    detail_json TEXT
                );
                """
            )
            self.db.commit()

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def __enter__(self) -> "HandoffService":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _now(self) -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def _today(self) -> str:
        return self._today_fn().isoformat()

    def _audit(
        self,
        action: str,
        *,
        actor: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        self.db.execute(
            """INSERT INTO audit_events
               (at, actor, action, entity_type, entity_id, detail_json)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (self._now(), actor, action, entity_type, entity_id, _dumps(detail or {})),
        )

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["detail"] = _loads(item.pop("detail_json"), {})
            result.append(item)
        return result

    # ------------------------------------------------------------------
    # Seed / catalog
    # ------------------------------------------------------------------

    def seed_data_dir(self, data_dir: str | Path) -> None:
        root = Path(data_dir)
        fmt = json.loads((root / "format.json").read_text(encoding="utf-8"))
        documents = fmt["documents"]

        def load(name: str) -> list[dict[str, Any]]:
            return json.loads((root / f"{name}.json").read_text(encoding="utf-8"))

        with self._lock:
            for material in load("materials"):
                self.db.execute(
                    """INSERT OR IGNORE INTO materials
                       (id, release_name, digest, name) VALUES (?, ?, ?, ?)""",
                    (material["id"], material["release"], material["digest"], material["name"]),
                )

            for chapter in load("chapters"):
                self.db.execute(
                    """INSERT OR IGNORE INTO chapters
                       (id, version, chapter, materials_json) VALUES (?, ?, ?, ?)""",
                    (
                        chapter["id"],
                        chapter["version"],
                        chapter["chapter"],
                        _dumps(chapter["materials"]),
                    ),
                )

            for vendor in load("vendors"):
                self.db.execute(
                    "INSERT OR IGNORE INTO vendors (id, modes_json, max_active) VALUES (?, ?, ?)",
                    (vendor["id"], _dumps(vendor["modes"]), vendor["max_active"]),
                )

            for mode in load("modes"):
                self.db.execute(
                    """INSERT OR IGNORE INTO modes
                       (id, description, mix_cover, temporary_for_json)
                       VALUES (?, ?, ?, ?)""",
                    (
                        mode["id"],
                        mode["description"],
                        mode["mix_cover"],
                        _dumps(mode.get("temporary_for", [])),
                    ),
                )

            for app in load("intake"):
                now = self._now()
                self.db.execute(
                    """INSERT OR IGNORE INTO applications
                       (id, school, selected_version, effective_version,
                        chapters_json, modes_json, mix_ok, need_by, status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)""",
                    (
                        app["id"],
                        app["school"],
                        app["version"],
                        app["version"],
                        _dumps(app["chapters"]),
                        _dumps(app["modes"]),
                        1 if app.get("mix_ok") else 0,
                        app.get("need_by"),
                        now,
                    ),
                )

            for receipt in load("deliverables"):
                self.db.execute(
                    """INSERT OR IGNORE INTO outputs
                       (id, source_record_id, commission_id, vendor, chapter, mode,
                        digests_json, manifest, locator, arrived, recorded_at,
                        link_status, link_note, raw_json)
                       VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 'unlinked', ?, ?)""",
                    (
                        receipt["id"],
                        receipt["id"],
                        receipt["vendor"],
                        receipt["chapter"],
                        receipt["mode"],
                        _dumps(_digest_set(receipt["material_digests"])),
                        receipt.get("manifest"),
                        receipt.get("locator"),
                        receipt.get("arrived"),
                        self._now(),
                        "样例外部回执，尚未连接到接单号",
                        _dumps(receipt),
                    ),
                )

            versions = [
                row["version"]
                for row in self.db.execute("SELECT DISTINCT version FROM chapters ORDER BY version")
            ]
            if versions and self.get_meta("current_version") is None:
                self.set_meta("current_version", versions[-1])
            self.set_meta("seed_documents", ",".join(documents))
            self.db.commit()

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def catalog(self) -> dict[str, Any]:
        materials = [dict(r) for r in self.db.execute("SELECT * FROM materials ORDER BY id")]
        for item in materials:
            item["release"] = item.pop("release_name")

        chapters = []
        for row in self.db.execute("SELECT * FROM chapters ORDER BY version, chapter"):
            item = dict(row)
            item["materials"] = _loads(item.pop("materials_json"), [])
            chapters.append(item)

        vendors = []
        for row in self.db.execute("SELECT * FROM vendors ORDER BY id"):
            item = dict(row)
            item["modes"] = _loads(item.pop("modes_json"), [])
            vendors.append(item)

        modes = []
        for row in self.db.execute("SELECT * FROM modes ORDER BY id"):
            item = dict(row)
            item["temporary_for"] = _loads(item.pop("temporary_for_json"), [])
            modes.append(item)

        return {
            "current_version": self.get_meta("current_version"),
            "versions": sorted({c["version"] for c in chapters}),
            "materials": materials,
            "chapters": chapters,
            "vendors": vendors,
            "modes": modes,
        }

    def editor_graph(self) -> dict[str, Any]:
        """返回书版、章节素材及素材被哪些章节共用的关系。"""
        catalog = self.catalog()
        digest_to_material = {m["digest"]: m for m in catalog["materials"]}
        used_by: dict[str, list[dict[str, str]]] = {}
        for chapter in catalog["chapters"]:
            basis = self.chapter_basis(chapter["version"], chapter["chapter"])
            for digest in basis["digests"]:
                used_by.setdefault(digest, []).append(
                    {"version": chapter["version"], "chapter": chapter["chapter"]}
                )
        materials = []
        for material in catalog["materials"]:
            item = dict(material)
            item["used_by"] = used_by.get(material["digest"], [])
            item["shared"] = len({(u["version"], u["chapter"]) for u in item["used_by"]}) > 1
            materials.append(item)
        return {
            "current_version": catalog["current_version"],
            "chapters": catalog["chapters"],
            "materials": materials,
            "digest_index": {
                digest: digest_to_material.get(digest) for digest in sorted(used_by)
            },
        }

    # ------------------------------------------------------------------
    # Row converters and reference lookups
    # ------------------------------------------------------------------

    def _get_row(self, table: str, entity_id: str) -> sqlite3.Row:
        row = self.db.execute(
            f"SELECT * FROM {table} WHERE id=?", (entity_id,)  # noqa: S608 - fixed table names
        ).fetchone()
        if row is None:
            raise NotFound(f"{table} 记录不存在: {entity_id}", details={"id": entity_id})
        return row

    def get_mode(self, mode_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM modes WHERE id=?", (mode_id,)).fetchone()
        if row is None:
            raise ValidationFailed(f"未知读法: {mode_id}", details={"mode": mode_id})
        item = dict(row)
        item["temporary_for"] = _loads(item.pop("temporary_for_json"), [])
        return item

    def get_vendor(self, vendor_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM vendors WHERE id=?", (vendor_id,)).fetchone()
        if row is None:
            raise NotFound(f"制作方不存在: {vendor_id}", details={"vendor": vendor_id})
        item = dict(row)
        item["modes"] = _loads(item.pop("modes_json"), [])
        return item

    def chapter_basis(self, version: str, chapter: str) -> dict[str, Any]:
        row = self.db.execute(
            "SELECT * FROM chapters WHERE version=? AND chapter=?", (version, chapter)
        ).fetchone()
        if row is None:
            raise NotFound(
                f"书版 {version} 中不存在章节 {chapter}",
                details={"version": version, "chapter": chapter},
            )
        chapter_row = dict(row)
        material_ids = _loads(chapter_row["materials_json"], [])
        materials: list[dict[str, Any]] = []
        digests: list[str] = []
        for material_id in material_ids:
            material = self.db.execute(
                "SELECT * FROM materials WHERE id=?", (material_id,)
            ).fetchone()
            if material is None:
                raise NotFound(f"素材不存在: {material_id}")
            m = dict(material)
            materials.append(
                {"id": m["id"], "name": m["name"], "digest": m["digest"], "release": m["release_name"]}
            )
            digests.append(m["digest"])
        return {
            "version": version,
            "chapter": chapter,
            "chapter_record_id": chapter_row["id"],
            "material_ids": material_ids,
            "materials": materials,
            "digests": _digest_set(digests),
        }

    def versions_matching_digests(self, chapter: str, digests: Iterable[str]) -> list[str]:
        wanted = set(digests)
        matches = []
        for row in self.db.execute(
            "SELECT version, materials_json FROM chapters WHERE chapter=? ORDER BY version",
            (chapter,),
        ):
            basis = self.chapter_basis(row["version"], chapter)
            if set(basis["digests"]) == wanted:
                matches.append(row["version"])
        return matches

    def _application_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["chapters"] = _loads(item.pop("chapters_json"), [])
        item["modes"] = _loads(item.pop("modes_json"), [])
        item["mix_ok"] = bool(item["mix_ok"])
        item["rebased"] = item["effective_version"] != item["selected_version"]
        return item

    def get_application(self, application_id: str) -> dict[str, Any]:
        return self._application_dict(self._get_row("applications", application_id))

    def list_applications(self, school: str | None = None) -> list[dict[str, Any]]:
        if school:
            rows = self.db.execute(
                "SELECT * FROM applications WHERE school=? ORDER BY id", (school,)
            ).fetchall()
        else:
            rows = self.db.execute("SELECT * FROM applications ORDER BY id").fetchall()
        return [self._application_dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Applications and feasibility
    # ------------------------------------------------------------------

    def create_application(self, data: dict[str, Any]) -> dict[str, Any]:
        school = data.get("school")
        version = data.get("version") or data.get("base_version")
        chapters = _as_list(data.get("chapters"))
        modes = _as_list(data.get("modes") or data.get("required_modes"))
        if not school or not isinstance(school, str):
            raise ValidationFailed("school 不能为空")
        if not version:
            raise ValidationFailed("version/base_version 不能为空")
        if not chapters or not all(isinstance(x, str) and x for x in chapters):
            raise ValidationFailed("chapters 必须是非空字符串数组")
        if not modes or not all(isinstance(x, str) and x for x in modes):
            raise ValidationFailed("modes/required_modes 必须是非空字符串数组")

        # 校验申请时引用的公开资料，让学校立刻知道不可承诺项。
        for chapter in chapters:
            self.chapter_basis(version, chapter)
        for mode in modes:
            self.get_mode(mode)

        app_id = data.get("id") or _uuid("app")
        if self.db.execute("SELECT 1 FROM applications WHERE id=?", (app_id,)).fetchone():
            raise Conflict(f"申请单号已存在: {app_id}")
        mix_ok = bool(data.get("mix_ok", data.get("mix_allowed", False)))
        need_by = data.get("need_by") or data.get("use_by") or data.get("usage_time")
        with self._lock:
            self.db.execute(
                """INSERT INTO applications
                   (id, school, selected_version, effective_version, chapters_json,
                    modes_json, mix_ok, need_by, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)""",
                (
                    app_id,
                    school,
                    version,
                    version,
                    _dumps(chapters),
                    _dumps(modes),
                    1 if mix_ok else 0,
                    need_by,
                    self._now(),
                ),
            )
            self._audit("application.created", actor=school, entity_type="application", entity_id=app_id)
            self.db.commit()
        return self.application_detail(app_id)

    def confirm_edition(
        self,
        version: str,
        *,
        actor: str = "editor",
        rebase_open: bool = True,
        application_ids: list[str] | None = None,
        rebase_commissions: bool = True,
    ) -> dict[str, Any]:
        """编辑确认新的当期原书内容，并可将未结申请/委托切换到新版。"""
        versions = {
            r["version"] for r in self.db.execute("SELECT DISTINCT version FROM chapters")
        }
        if version not in versions:
            raise NotFound(f"书版不存在: {version}", details={"version": version})

        old_current = self.get_meta("current_version")
        self.set_meta("current_version", version)
        impacts: list[dict[str, Any]] = []

        if rebase_open:
            if application_ids is not None:
                apps = [self.get_application(aid) for aid in application_ids]
            else:
                apps = self.list_applications()
            for app in apps:
                if app["effective_version"] == version:
                    continue
                # 已有正式领取位的申请默认不全局改写历史；显式 ID 可强制。
                has_formal = self.db.execute(
                    """SELECT 1 FROM acceptances
                       WHERE application_id=? AND kind='formal' AND status='occupied'
                       LIMIT 1""",
                    (app["id"],),
                ).fetchone()
                if has_formal and application_ids is None:
                    continue

                old_bases = {
                    ch: self.chapter_basis(app["effective_version"], ch) for ch in app["chapters"]
                }
                new_bases = {ch: self.chapter_basis(version, ch) for ch in app["chapters"]}
                changed = []
                for ch in app["chapters"]:
                    if old_bases[ch]["digests"] != new_bases[ch]["digests"]:
                        changed.append(
                            {
                                "chapter": ch,
                                "old_digests": old_bases[ch]["digests"],
                                "new_digests": new_bases[ch]["digests"],
                            }
                        )
                with self._lock:
                    self.db.execute(
                        "UPDATE applications SET effective_version=? WHERE id=?",
                        (version, app["id"]),
                    )
                    commission_changes = []
                    if rebase_commissions:
                        rows = self.db.execute(
                            """SELECT * FROM commissions
                               WHERE application_id=? AND status IN (?, ?, ?, ?)""",
                            (app["id"], *COMMISSION_OPENISH),
                        ).fetchall()
                        for crow in rows:
                            c = dict(crow)
                            basis = new_bases.get(c["chapter"]) or self.chapter_basis(
                                version, c["chapter"]
                            )
                            self.db.execute(
                                """UPDATE commissions
                                   SET version=?, digests_json=?, basis_changed=1, updated_at=?
                                   WHERE id=?""",
                                (version, _dumps(basis["digests"]), self._now(), c["id"]),
                            )
                            commission_changes.append(c["id"])
                    impacts.append(
                        {
                            "application_id": app["id"],
                            "school": app["school"],
                            "old_version": app["effective_version"],
                            "new_version": version,
                            "changed_chapters": changed,
                            "open_commissions_rebased": commission_changes,
                        }
                    )
                    self._audit(
                        "edition.confirmed",
                        actor=actor,
                        entity_type="application",
                        entity_id=app["id"],
                        detail={"from": app["effective_version"], "to": version},
                    )
        with self._lock:
            self._audit(
                "edition.current_confirmed",
                actor=actor,
                entity_type="edition",
                entity_id=version,
                detail={"old_current": old_current, "impacts": impacts},
            )
            self.db.commit()
        return {"current_version": version, "old_current": old_current, "impacts": impacts}

    def vendor_capacity(self, vendor_id: str) -> dict[str, Any]:
        vendor = self.get_vendor(vendor_id)
        active_row = self.db.execute(
            f"""SELECT COUNT(*) AS n FROM commissions
                WHERE vendor_id=? AND status IN (?, ?)""",
            (vendor_id, *VENDOR_CAPACITY_STATUSES),
        ).fetchone()
        active = int(active_row["n"])
        verifying_row = self.db.execute(
            """SELECT COUNT(*) AS n FROM commissions
               WHERE vendor_id=? AND status=?""",
            (vendor_id, STATUS_SUBMITTED),
        ).fetchone()
        awaiting_verification = int(verifying_row["n"])
        return {
            "vendor": vendor_id,
            "max_active": vendor["max_active"],
            "active": active,
            "in_production": active,
            "awaiting_verification": awaiting_verification,
            "unfinished_total": active + awaiting_verification,
            "remaining": max(0, vendor["max_active"] - active),
            "has_capacity": active < vendor["max_active"],
        }

    def _vendors_for_mode(self, mode: str) -> list[dict[str, Any]]:
        result = []
        for row in self.db.execute("SELECT * FROM vendors ORDER BY id"):
            vendor = self.get_vendor(row["id"])
            if mode in vendor["modes"]:
                cap = self.vendor_capacity(vendor["id"])
                result.append({**vendor, "capacity": cap})
        return result

    def confirm_temporary_mode(
        self, application_id: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        app = self.get_application(application_id)
        chapter = data.get("chapter")
        requested_mode = data.get("requested_mode") or data.get("mode")
        temporary_mode = data.get("temporary_mode") or data.get("alternative_mode")
        confirmed_by = data.get("confirmed_by") or data.get("school_contact") or "school"
        if chapter not in app["chapters"]:
            raise ValidationFailed("章节不在申请范围内", details={"chapter": chapter})
        if requested_mode not in app["modes"]:
            raise ValidationFailed("正式需求读法不在申请范围内", details={"mode": requested_mode})
        req_mode = self.get_mode(requested_mode)
        temp_mode = self.get_mode(temporary_mode)
        # 公开读法表中，临时读法记录自己可替代的正式读法。
        # 例如 mp3.temporary_for = ["epub"]。
        if requested_mode not in temp_mode.get("temporary_for", []):
            raise ValidationFailed(
                "该读法不是公开允许的临时替代",
                details={"requested_mode": requested_mode, "temporary_mode": temporary_mode},
            )
        if req_mode["mix_cover"] != temp_mode["mix_cover"]:
            raise ValidationFailed(
                "临时读法与正式读法的感知覆盖不同，不能组合",
                details={
                    "requested_cover": req_mode["mix_cover"],
                    "temporary_cover": temp_mode["mix_cover"],
                },
            )
        if not app["mix_ok"]:
            raise ValidationFailed(
                "学校申请未允许读法组合；仍需单次实际确认也不能绕过该选择",
                details={"application_id": app["id"], "mix_ok": False},
            )

        confirmation_id = data.get("id") or _uuid("temp-confirm")
        with self._lock:
            self.db.execute(
                """INSERT INTO temporary_confirmations
                   (id, application_id, chapter, requested_mode, temporary_mode,
                    confirmed_by, confirmed_at, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    confirmation_id,
                    app["id"],
                    chapter,
                    requested_mode,
                    temporary_mode,
                    confirmed_by,
                    data.get("confirmed_at") or self._now(),
                    data.get("note"),
                ),
            )
            self._audit(
                "temporary.confirmed",
                actor=confirmed_by,
                entity_type="application",
                entity_id=app["id"],
                detail={"chapter": chapter, "from": requested_mode, "to": temporary_mode},
            )
            self.db.commit()
        return self.get_confirmation(confirmation_id)

    def get_confirmation(self, confirmation_id: str) -> dict[str, Any]:
        row = self._get_row("temporary_confirmations", confirmation_id)
        return dict(row)

    def find_confirmation(
        self, application_id: str, chapter: str, requested_mode: str, temporary_mode: str
    ) -> dict[str, Any] | None:
        row = self.db.execute(
            """SELECT * FROM temporary_confirmations
               WHERE application_id=? AND chapter=? AND requested_mode=?
                 AND temporary_mode=?
               ORDER BY rowid DESC LIMIT 1""",
            (application_id, chapter, requested_mode, temporary_mode),
        ).fetchone()
        return dict(row) if row else None

    def evaluate_requirement(
        self,
        app: dict[str, Any],
        chapter: str,
        requested_mode: str,
        *,
        at: str | None = None,
    ) -> dict[str, Any]:
        """判断单章单读法在申请时点/当前是否可承诺，并列出临时路径。"""
        blockers: list[str] = []
        basis = None
        try:
            basis = self.chapter_basis(app["effective_version"], chapter)
        except NotFound as exc:
            blockers.append(exc.message)

        try:
            mode = self.get_mode(requested_mode)
        except ValidationFailed as exc:
            blockers.append(exc.message)
            mode = None

        direct_vendors = self._vendors_for_mode(requested_mode) if mode else []
        direct_available = [v for v in direct_vendors if v["capacity"]["has_capacity"]]
        if mode and not direct_vendors:
            blockers.append(f"没有制作方可承接 {requested_mode}")

        formal_outputs = (
            self.qualified_outputs(chapter, requested_mode, app["effective_version"])
            if basis and mode
            else []
        )

        alternatives: list[dict[str, Any]] = []
        temporary_possible = False
        if mode and basis:
            # 公开读法表中由临时读法记录 temporary_for 指向正式读法。
            for temp_row in self.db.execute("SELECT id FROM modes ORDER BY id"):
                temp_id = temp_row["id"]
                temp_mode = self.get_mode(temp_id)
                if requested_mode not in temp_mode.get("temporary_for", []):
                    continue
                if temp_mode["mix_cover"] != mode["mix_cover"]:
                    continue
                vendors = self._vendors_for_mode(temp_id)
                available = [v for v in vendors if v["capacity"]["has_capacity"]]
                confirmation = self.find_confirmation(
                    app["id"], chapter, requested_mode, temp_id
                )
                outputs = self.qualified_outputs(chapter, temp_id, app["effective_version"])
                publicly_allowed = True
                conditions_met = bool(app["mix_ok"] and confirmation)
                if vendors:
                    temporary_possible = True
                alternatives.append(
                    {
                        "mode": temp_id,
                        "description": temp_mode["description"],
                        "mix_cover": temp_mode["mix_cover"],
                        "publicly_allowed": publicly_allowed,
                        "school_mix_ok": app["mix_ok"],
                        "actually_confirmed": confirmation is not None,
                        "confirmation": confirmation,
                        "can_use_in_claim": conditions_met and bool(outputs),
                        "vendors": [
                            {
                                "id": v["id"],
                                "remaining_capacity": v["capacity"]["remaining"],
                            }
                            for v in vendors
                        ],
                        "available_capacity_vendors": [v["id"] for v in available],
                        "qualified_outputs": [self.output_summary(o) for o in outputs],
                    }
                )

        if mode and direct_vendors and not direct_available and not formal_outputs:
            capacity_warning = "所有可接制作方当前容量已满，委托需排队或等待容量释放"
        else:
            capacity_warning = None

        if blockers:
            status = "unpromisable"
        elif formal_outputs or direct_available:
            status = "promisable"
        elif direct_vendors:
            status = "queued_capacity"
        elif alternatives:
            status = "temporary_only"
        else:
            status = "unpromisable"

        return {
            "chapter": chapter,
            "requested_mode": requested_mode,
            "basis_version": app["effective_version"],
            "basis": basis,
            "status": status,
            "blockers": blockers,
            "capacity_warning": capacity_warning,
            "direct_vendors": [
                {"id": v["id"], "capacity": v["capacity"]} for v in direct_vendors
            ],
            "formal_outputs": [self.output_summary(o) for o in formal_outputs],
            "alternatives": alternatives,
        }

    def application_detail(self, application_id: str) -> dict[str, Any]:
        app = self.get_application(application_id)
        requirements = [
            self.evaluate_requirement(app, chapter, mode)
            for chapter in app["chapters"]
            for mode in app["modes"]
        ]
        promises = []
        unpromisable = []
        for req in requirements:
            promises.append(
                {
                    "chapter": req["chapter"],
                    "mode": req["requested_mode"],
                    "status": req["status"],
                }
            )
            if req["status"] == "unpromisable":
                unpromisable.append(
                    {
                        "chapter": req["chapter"],
                        "mode": req["requested_mode"],
                        "blockers": req["blockers"],
                    }
                )
        return {
            **app,
            "current_version": self.get_meta("current_version"),
            "requirements": requirements,
            "promises": promises,
            "unpromisable": unpromisable,
            "can_promise_now": not unpromisable,
        }

    # ------------------------------------------------------------------
    # Commissions
    # ------------------------------------------------------------------

    def _commission_dict(self, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        c = dict(row) if isinstance(row, sqlite3.Row) else dict(row)
        c["digests"] = _loads(c.pop("digests_json"), [])
        c["basis_changed"] = bool(c["basis_changed"])
        return c

    def get_commission(self, commission_id: str) -> dict[str, Any]:
        return self._commission_dict(self._get_row("commissions", commission_id))

    def create_commission(self, data: dict[str, Any]) -> dict[str, Any]:
        application_id = data.get("application_id")
        app = None
        if application_id:
            app = self.get_application(application_id)
            chapter = data.get("chapter")
            requested_mode = data.get("requested_mode") or data.get("mode")
            mode = data.get("mode") or requested_mode
            version = data.get("version") or app["effective_version"]
            if chapter not in app["chapters"]:
                raise ValidationFailed("章节不在申请范围内", details={"chapter": chapter})
            if requested_mode not in app["modes"] and not data.get("allow_alternative"):
                raise ValidationFailed(
                    "委托读法不在申请范围内；临时/纠正替代必须显式 allow_alternative",
                    details={"requested_mode": requested_mode, "application_modes": app["modes"]},
                )
        else:
            chapter = data.get("chapter")
            requested_mode = data.get("requested_mode") or data.get("mode")
            mode = data.get("mode") or requested_mode
            version = data.get("version") or self.get_meta("current_version")
            if not chapter or not mode or not version:
                raise ValidationFailed("独立委托必须提供 chapter、mode、version")

        self.get_mode(mode)
        basis = self.chapter_basis(version, chapter)
        if data.get("digests") is not None:
            digests = _digest_set(data["digests"])
            if digests != basis["digests"] and not data.get("allow_digest_override"):
                raise ValidationFailed(
                    "委托素材摘要与书版章节资料不一致",
                    details={"expected": basis["digests"], "provided": digests},
                )
        else:
            digests = basis["digests"]

        duplicate = self.db.execute(
            """SELECT id FROM commissions
               WHERE application_id IS ? AND chapter=? AND requested_mode=? AND mode=?
                 AND status IN (?, ?, ?, ?)
               ORDER BY rowid DESC LIMIT 1""",
            (
                application_id,
                chapter,
                requested_mode,
                mode,
                *COMMISSION_OPENISH,
            ),
        ).fetchone()
        if duplicate and not data.get("allow_duplicate"):
            raise Conflict(
                "相同章节和读法已有未结委托",
                details={"existing_commission_id": duplicate["id"]},
            )

        commission_id = data.get("id") or _uuid("ord")
        vendor_id = data.get("vendor_id")
        status = STATUS_OPEN
        if vendor_id:
            # 创建时直接指定并接单，仍执行容量规则。
            self.get_vendor(vendor_id)
            cap = self.vendor_capacity(vendor_id)
            if not cap["has_capacity"]:
                raise Conflict("制作方已达 max_active 容量", details=cap)
            if mode not in self.get_vendor(vendor_id)["modes"]:
                raise Conflict("制作方不支持该读法", details={"vendor": vendor_id, "mode": mode})
            status = STATUS_ACTIVE

        now = self._now()
        with self._lock:
            self.db.execute(
                """INSERT INTO commissions
                   (id, application_id, chapter, requested_mode, mode, version,
                    digests_json, vendor_id, status, due, expires_at,
                    parent_commission_id, reassigned_to, correction_id,
                    correction_item_id, basis_changed, note, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)""",
                (
                    commission_id,
                    application_id,
                    chapter,
                    requested_mode,
                    mode,
                    version,
                    _dumps(digests),
                    vendor_id,
                    status,
                    data.get("due") or data.get("need_by"),
                    data.get("expires_at"),
                    data.get("parent_commission_id"),
                    None,
                    data.get("correction_id"),
                    data.get("correction_item_id"),
                    data.get("note"),
                    now,
                    now,
                ),
            )
            if vendor_id:
                self._audit(
                    "commission.assigned",
                    actor=vendor_id,
                    entity_type="commission",
                    entity_id=commission_id,
                )
            else:
                self._audit(
                    "commission.created",
                    actor=data.get("actor", "coordinator"),
                    entity_type="commission",
                    entity_id=commission_id,
                )
            self.db.commit()
        return self.get_commission(commission_id)

    def create_application_commissions(
        self, application_id: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """把申请中的“章节 × 正式读法”批量生成可领取委托。"""
        data = data or {}
        app = self.get_application(application_id)
        created: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for chapter in app["chapters"]:
            for mode in app["modes"]:
                existing = self.db.execute(
                    """SELECT id FROM commissions
                       WHERE application_id=? AND chapter=? AND requested_mode=?
                         AND mode=? AND status IN (?, ?, ?, ?)
                       ORDER BY rowid DESC LIMIT 1""",
                    (application_id, chapter, mode, mode, *COMMISSION_OPENISH),
                ).fetchone()
                if existing:
                    skipped.append(
                        {
                            "chapter": chapter,
                            "mode": mode,
                            "reason": "open_commission_exists",
                            "commission_id": existing["id"],
                        }
                    )
                    continue
                if data.get("skip_qualified") and self.qualified_outputs(
                    chapter, mode, app["effective_version"]
                ):
                    skipped.append({"chapter": chapter, "mode": mode, "reason": "qualified_output_exists"})
                    continue
                payload = {
                    "application_id": application_id,
                    "chapter": chapter,
                    "requested_mode": mode,
                    "mode": mode,
                    "due": data.get("due") or app.get("need_by"),
                    "expires_at": data.get("expires_at"),
                    "actor": data.get("actor", "coordinator"),
                }
                if data.get("vendor_id"):
                    payload["vendor_id"] = data["vendor_id"]
                commission = self.create_commission(payload)
                created.append(commission)
        return {"application_id": application_id, "created": created, "skipped": skipped}

    def list_commissions(
        self,
        *,
        status: str | None = None,
        vendor: str | None = None,
        application_id: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM commissions WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status=?"
            params.append(status)
        if vendor:
            sql += " AND vendor_id=?"
            params.append(vendor)
        if application_id:
            sql += " AND application_id=?"
            params.append(application_id)
        sql += " ORDER BY created_at, id"
        return [self._commission_dict(r) for r in self.db.execute(sql, params).fetchall()]

    def vendor_materials(self, commission_id: str) -> dict[str, Any]:
        c = self.get_commission(commission_id)
        basis = self.chapter_basis(c["version"], c["chapter"])
        # 只给制作生产所需信息；不包含学校、申请单或任何学生身份。
        return {
            "commission_id": c["id"],
            "chapter": c["chapter"],
            "mode": c["mode"],
            "version": c["version"],
            "due": c["due"],
            "expires_at": c["expires_at"],
            "material_digests": c["digests"],
            "materials": [
                {"id": m["id"], "name": m["name"], "digest": m["digest"]}
                for m in basis["materials"]
            ],
        }

    def claim_commission(self, commission_id: str, vendor_id: str) -> dict[str, Any]:
        with self._lock:
            c = self.get_commission(commission_id)
            vendor = self.get_vendor(vendor_id)
            if c["status"] != STATUS_OPEN or c["vendor_id"]:
                raise Conflict(
                    "委托当前不可领取",
                    details={"commission_id": commission_id, "status": c["status"], "vendor_id": c["vendor_id"]},
                )
            if c["mode"] not in vendor["modes"]:
                raise Conflict(
                    "制作方读法范围不包含该委托",
                    details={"vendor": vendor_id, "mode": c["mode"], "supported": vendor["modes"]},
                )
            cap = self.vendor_capacity(vendor_id)
            if not cap["has_capacity"]:
                raise Conflict("制作方未完成委托已达 max_active", details=cap)
            self.db.execute(
                "UPDATE commissions SET vendor_id=?, status=?, updated_at=? WHERE id=?",
                (vendor_id, STATUS_ACTIVE, self._now(), commission_id),
            )
            self._audit("commission.claimed", actor=vendor_id, entity_type="commission", entity_id=commission_id)
            self.db.commit()
        return self.vendor_materials(commission_id)

    def cancel_commission(
        self, commission_id: str, *, actor: str = "coordinator", reason: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            c = self.get_commission(commission_id)
            if c["status"] in (STATUS_COMPLETED, STATUS_CANCELLED):
                raise Conflict("已结束委托不能取消", details={"status": c["status"]})
            self.db.execute(
                "UPDATE commissions SET status=?, note=COALESCE(?, note), updated_at=? WHERE id=?",
                (STATUS_CANCELLED, reason, self._now(), commission_id),
            )
            self._audit("commission.cancelled", actor=actor, entity_type="commission", entity_id=commission_id, detail={"reason": reason})
            self.db.commit()
        return self.get_commission(commission_id)

    def expire_commission(
        self, commission_id: str, *, actor: str = "system", reason: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            c = self.get_commission(commission_id)
            if c["status"] in (STATUS_COMPLETED, STATUS_CANCELLED, STATUS_EXPIRED):
                raise Conflict("委托已处于结束状态", details={"status": c["status"]})
            self.db.execute(
                "UPDATE commissions SET status=?, note=COALESCE(?, note), updated_at=? WHERE id=?",
                (STATUS_EXPIRED, reason or "委托到期", self._now(), commission_id),
            )
            self._audit("commission.expired", actor=actor, entity_type="commission", entity_id=commission_id)
            self.db.commit()
        return self.get_commission(commission_id)

    def expire_due_commissions(self, at: str | None = None) -> dict[str, Any]:
        at = at or self._today()
        rows = self.db.execute(
            """SELECT id FROM commissions
               WHERE expires_at IS NOT NULL AND expires_at <= ?
                 AND status IN (?, ?)""",
            (at, STATUS_OPEN, STATUS_ACTIVE),
        ).fetchall()
        expired = []
        for row in rows:
            expired.append(self.expire_commission(row["id"], reason=f"到期时间 {at} 已过"))
        return {"at": at, "expired": expired}

    def reassign_commission(
        self,
        commission_id: str,
        data: dict[str, Any] | None = None,
        *,
        actor: str = "coordinator",
    ) -> dict[str, Any]:
        data = data or {}
        new_vendor_id = data.get("new_vendor_id") or data.get("vendor_id")
        reason = data.get("reason")
        with self._lock:
            old = self.get_commission(commission_id)
            if old["status"] == STATUS_COMPLETED:
                raise Conflict("已完成委托不能换派")
            new_id = data.get("new_commission_id") or _uuid("ord")
            now = self._now()
            self.db.execute(
                "UPDATE commissions SET status=?, reassigned_to=?, note=COALESCE(?, note), updated_at=? WHERE id=?",
                (STATUS_REASSIGNED, new_id, reason, now, commission_id),
            )
            new_status = STATUS_OPEN
            if new_vendor_id:
                vendor = self.get_vendor(new_vendor_id)
                if old["mode"] not in vendor["modes"]:
                    raise Conflict("接替制作方不支持该读法")
                cap = self.vendor_capacity(new_vendor_id)
                if not cap["has_capacity"]:
                    raise Conflict("接替制作方容量已满", details=cap)
                new_status = STATUS_ACTIVE
            self.db.execute(
                """INSERT INTO commissions
                   (id, application_id, chapter, requested_mode, mode, version,
                    digests_json, vendor_id, status, due, expires_at,
                    parent_commission_id, correction_id, correction_item_id,
                    basis_changed, note, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    new_id,
                    old["application_id"],
                    old["chapter"],
                    old["requested_mode"],
                    old["mode"],
                    old["version"],
                    _dumps(old["digests"]),
                    new_vendor_id,
                    new_status,
                    data.get("due", old["due"]),
                    data.get("expires_at", old["expires_at"]),
                    old["id"],
                    old["correction_id"],
                    old["correction_item_id"],
                    old["basis_changed"],
                    data.get("note") or "换派后的接替委托",
                    now,
                    now,
                ),
            )
            self._audit(
                "commission.reassigned",
                actor=actor,
                entity_type="commission",
                entity_id=commission_id,
                detail={"new_commission_id": new_id, "new_vendor_id": new_vendor_id},
            )
            self.db.commit()
        return {"old": self.get_commission(commission_id), "new": self.get_commission(new_id)}

    # ------------------------------------------------------------------
    # Outputs / external receipts
    # ------------------------------------------------------------------

    def output_summary(self, output: dict[str, Any]) -> dict[str, Any]:
        verification = output.get("latest_verification")
        return {
            "id": output["id"],
            "vendor": output["vendor"],
            "chapter": output["chapter"],
            "mode": output["mode"],
            "material_digests": output["material_digests"],
            "manifest": output.get("manifest"),
            "locator": output.get("locator"),
            "arrived": output.get("arrived"),
            "commission_id": output.get("commission_id"),
            "link_status": output.get("link_status"),
            "qualified": bool(verification and verification["decision"] == "accepted"),
            "latest_verification": verification,
            "matched_versions": output.get("matched_versions", []),
            "takeover_required": output.get("takeover_required", False),
            "takeover_exception_approved": output.get("takeover_exception_approved", False),
        }

    def _output_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["material_digests"] = _loads(item.pop("digests_json"), [])
        item["raw"] = _loads(item.pop("raw_json"), None)
        ver_row = self.db.execute(
            """SELECT * FROM verifications WHERE output_id=?
               ORDER BY rowid DESC LIMIT 1""",
            (item["id"],),
        ).fetchone()
        verification = dict(ver_row) if ver_row else None
        if verification:
            verification["format_passed"] = bool(verification["format_passed"])
            verification["content_passed"] = bool(verification["content_passed"])
            verification["digest_match"] = bool(verification["digest_match"])
            verification["adopt_after_takeover"] = bool(verification["adopt_after_takeover"])
            verification["matched_versions"] = _loads(
                verification.pop("matched_versions_json"), []
            )
        item["latest_verification"] = verification
        item["qualified"] = bool(verification and verification["decision"] == "accepted")
        item["matched_versions"] = self.versions_matching_digests(
            item["chapter"], item["material_digests"]
        )
        if item.get("commission_id"):
            crow = self.db.execute(
                "SELECT status, reassigned_to, vendor_id FROM commissions WHERE id=?",
                (item["commission_id"],),
            ).fetchone()
            item["commission_status"] = crow["status"] if crow else None
            item["commission_reassigned_to"] = crow["reassigned_to"] if crow else None
        else:
            item["commission_status"] = None
            item["commission_reassigned_to"] = None
        item["takeover_required"] = bool(
            item.get("commission_status") == STATUS_REASSIGNED
            or item.get("commission_reassigned_to")
        )
        item["takeover_exception_approved"] = bool(
            verification
            and verification.get("adopt_after_takeover")
            and verification.get("reason")
        )
        return item

    def get_output(self, output_id: str) -> dict[str, Any]:
        return self._output_dict(self._get_row("outputs", output_id))

    def list_outputs(
        self, *, chapter: str | None = None, mode: str | None = None, vendor: str | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM outputs WHERE 1=1"
        params: list[Any] = []
        if chapter:
            sql += " AND chapter=?"
            params.append(chapter)
        if mode:
            sql += " AND mode=?"
            params.append(mode)
        if vendor:
            sql += " AND vendor=?"
            params.append(vendor)
        sql += " ORDER BY arrived, id"
        return [self._output_dict(r) for r in self.db.execute(sql, params).fetchall()]

    def record_output(self, data: dict[str, Any]) -> dict[str, Any]:
        vendor = data.get("vendor")
        chapter = data.get("chapter")
        mode = data.get("mode")
        digests = data.get("material_digests") or data.get("digests")
        if not vendor or not chapter or not mode or digests is None:
            raise ValidationFailed("回执必须包含 vendor、chapter、mode、material_digests")
        self.get_vendor(vendor)
        self.get_mode(mode)
        digests = _digest_set(digests)
        output_id = data.get("id") or data.get("receipt_id") or _uuid("pack")
        if self.db.execute("SELECT 1 FROM outputs WHERE id=?", (output_id,)).fetchone():
            raise Conflict(f"成果/回执已存在: {output_id}")

        commission_id = data.get("commission_id") or data.get("order_id")
        link_status = "unlinked"
        link_note = data.get("link_note")
        if commission_id:
            c = self.get_commission(commission_id)
            if c["vendor_id"] and c["vendor_id"] != vendor:
                link_status = "vendor_mismatch_retained"
                link_note = "回执制作方与委托承接方不一致；真实产出已保留，但不能自动交付"
            elif c["status"] in (STATUS_CANCELLED, STATUS_EXPIRED, STATUS_REASSIGNED):
                link_status = "late_rejected_for_delivery"
                link_note = f"委托状态为 {c['status']}；晚到旧稿已保留，但不能自动占用验收位"
            elif c["status"] == STATUS_COMPLETED:
                link_status = "duplicate_after_completion"
                link_note = "委托已完成；回执作为额外真实产出保留"
            elif c["status"] in (STATUS_ACTIVE, STATUS_SUBMITTED, STATUS_REWORK) and (
                not c["vendor_id"] or c["vendor_id"] == vendor
            ):
                link_status = "linked"
            else:
                link_status = "retained_with_warning"
                link_note = f"委托状态 {c['status']}，未自动完结"

        with self._lock:
            self.db.execute(
                """INSERT INTO outputs
                   (id, source_record_id, commission_id, vendor, chapter, mode,
                    digests_json, manifest, locator, arrived, recorded_at,
                    link_status, link_note, raw_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    output_id,
                    data.get("source_record_id") or output_id,
                    commission_id,
                    vendor,
                    chapter,
                    mode,
                    _dumps(digests),
                    data.get("manifest"),
                    data.get("locator"),
                    data.get("arrived") or self._today(),
                    self._now(),
                    link_status,
                    link_note,
                    _dumps(data),
                ),
            )
            if link_status == "linked" and commission_id:
                self.db.execute(
                    "UPDATE commissions SET status=?, updated_at=? WHERE id=? AND status != ?",
                    (STATUS_SUBMITTED, self._now(), commission_id, STATUS_SUBMITTED),
                )
            self._audit(
                "output.recorded",
                actor=vendor,
                entity_type="output",
                entity_id=output_id,
                detail={"commission_id": commission_id, "link_status": link_status},
            )
            self.db.commit()
        result = self.get_output(output_id)
        result["warning"] = link_note
        return result

    # Backwards-friendly alias.
    receive_receipt = record_output

    def qualified_outputs(
        self, chapter: str, mode: str, version: str | None = None
    ) -> list[dict[str, Any]]:
        result = []
        for output in self.list_outputs(chapter=chapter, mode=mode):
            if not output["qualified"]:
                continue
            if version is not None:
                try:
                    basis = self.chapter_basis(version, chapter)
                except NotFound:
                    continue
                if set(output["material_digests"]) != set(basis["digests"]):
                    continue
            result.append(output)
        return result

    def submit_verification(self, output_id: str, data: dict[str, Any]) -> dict[str, Any]:
        output = self.get_output(output_id)
        verifier = data.get("verifier")
        if not verifier:
            raise ValidationFailed("verifier 不能为空")
        if "format_passed" not in data or "content_passed" not in data:
            raise ValidationFailed("必须分别提交 format_passed 和 content_passed")
        format_passed = bool(data["format_passed"])
        content_passed = bool(data["content_passed"])
        reason = data.get("reason") or data.get("notes")
        adopt = bool(data.get("adopt_after_takeover"))
        if adopt and not (reason and str(reason).strip()):
            raise ValidationFailed("接管后采用原产出必须给出有理由的 reason")

        matched_versions = self.versions_matching_digests(
            output["chapter"], output["material_digests"]
        )
        digest_match = bool(matched_versions)
        requested_decision = data.get("decision")
        if requested_decision == "rejected":
            decision = "rejected"
        elif format_passed and content_passed and digest_match:
            decision = "accepted"
        else:
            decision = "rejected"

        verification_id = data.get("id") or _uuid("ver")
        with self._lock:
            self.db.execute(
                """INSERT INTO verifications
                   (id, output_id, verifier, verified_at, format_passed, content_passed,
                    digest_match, matched_versions_json, decision, reason,
                    adopt_after_takeover)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    verification_id,
                    output_id,
                    verifier,
                    data.get("verified_at") or self._now(),
                    1 if format_passed else 0,
                    1 if content_passed else 0,
                    1 if digest_match else 0,
                    _dumps(matched_versions),
                    decision,
                    reason,
                    1 if adopt else 0,
                ),
            )

            # 只有内容摘要与委托基准一致且核验接受时，才完结委托并释放容量。
            if output.get("commission_id"):
                c = self.get_commission(output["commission_id"])
                commission_match = set(output["material_digests"]) == set(c["digests"])
                commission_fulfillable = c["status"] in (
                    STATUS_ACTIVE,
                    STATUS_SUBMITTED,
                    STATUS_REWORK,
                )
                if decision == "accepted" and commission_match and commission_fulfillable:
                    self.db.execute(
                        "UPDATE commissions SET status=?, updated_at=? WHERE id=?",
                        (STATUS_COMPLETED, self._now(), c["id"]),
                    )
                elif decision == "rejected" and c["status"] == STATUS_SUBMITTED:
                    self.db.execute(
                        "UPDATE commissions SET status=?, updated_at=? WHERE id=?",
                        (STATUS_REWORK, self._now(), c["id"]),
                    )

            self._audit(
                "verification.submitted",
                actor=verifier,
                entity_type="output",
                entity_id=output_id,
                detail={"decision": decision, "verification_id": verification_id},
            )
            self.db.commit()
        return self.get_verification(verification_id)

    def get_verification(self, verification_id: str) -> dict[str, Any]:
        row = self._get_row("verifications", verification_id)
        item = dict(row)
        item["format_passed"] = bool(item["format_passed"])
        item["content_passed"] = bool(item["content_passed"])
        item["digest_match"] = bool(item["digest_match"])
        item["adopt_after_takeover"] = bool(item["adopt_after_takeover"])
        item["matched_versions"] = _loads(item.pop("matched_versions_json"), [])
        item["output"] = self.output_summary(self.get_output(item["output_id"]))
        return item

    def verifier_queue(self) -> dict[str, Any]:
        pending = []
        verified = []
        for output in self.list_outputs():
            item = self.output_summary(output)
            item["takeover_required"] = output["takeover_required"]
            item["takeover_exception_approved"] = output["takeover_exception_approved"]
            if output["latest_verification"] is None:
                pending.append(item)
            else:
                verified.append(item)
        return {"pending": pending, "latest_verified": verified}

    # ------------------------------------------------------------------
    # Vendor / school boards
    # ------------------------------------------------------------------

    def vendor_board(self, vendor_id: str) -> dict[str, Any]:
        vendor = self.get_vendor(vendor_id)
        capacity = self.vendor_capacity(vendor_id)
        available = []
        for c in self.list_commissions(status=STATUS_OPEN):
            if c["mode"] not in vendor["modes"]:
                continue
            claimable = capacity["has_capacity"]
            available.append(
                {
                    **self.vendor_materials(c["id"]),
                    "claimable": claimable,
                    "blocker": None if claimable else "max_active_capacity_reached",
                }
            )
        active = []
        for status in VENDOR_UNFINISHED:
            for c in self.list_commissions(status=status, vendor=vendor_id):
                # 制作方视图只给接单号和生产素材；不带申请/学校等排工外信息，
                # 数据模型中也不保存学生身份。
                active.append(
                    {
                        **self.vendor_materials(c["id"]),
                        "status": c["status"],
                        "basis_changed": c["basis_changed"],
                        "note": c["note"],
                        "updated_at": c["updated_at"],
                    }
                )
        outputs = [
            self.output_summary(o)
            for o in self.list_outputs(vendor=vendor_id)
        ]
        return {
            "vendor": vendor,
            "capacity": capacity,
            "available_to_claim": available,
            "my_unfinished_commissions": active,
            "my_real_outputs_and_receipts": outputs,
        }

    # ------------------------------------------------------------------
    # Delivery planning and claiming
    # ------------------------------------------------------------------

    def _corrected_output_ids(self, application_id: str, *, open_only: bool = False) -> set[str]:
        sql = """SELECT ci.old_output_id
                 FROM correction_items ci
                 JOIN corrections c ON c.id = ci.correction_id
                 WHERE c.application_id=?"""
        if open_only:
            sql += " AND ci.status='open'"
        rows = self.db.execute(sql, (application_id,)).fetchall()
        return {r["old_output_id"] for r in rows}

    def _open_correction_output_ids(self, application_id: str) -> set[str]:
        return self._corrected_output_ids(application_id, open_only=True)

    def _select_output_for_requirement(
        self,
        app: dict[str, Any],
        chapter: str,
        requested_mode: str,
        *,
        explicit_output_id: str | None = None,
        allow_temporary: bool = True,
    ) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None, list[str]]:
        """返回 output、delivered_mode、confirmation、blockers。"""
        blockers: list[str] = []
        basis = self.chapter_basis(app["effective_version"], chapter)
        corrected_ids = self._corrected_output_ids(app["id"])

        def usable(output: dict[str, Any]) -> bool:
            if not output["qualified"]:
                return False
            if set(output["material_digests"]) != set(basis["digests"]):
                return False
            if output["id"] in corrected_ids:
                return False
            if output["takeover_required"] and not output["takeover_exception_approved"]:
                return False
            return True

        if explicit_output_id:
            output = self.get_output(explicit_output_id)
            if output["chapter"] != chapter:
                raise ValidationFailed("指定成果不属于该章节", details={"output_id": output["id"]})
            if not output["qualified"]:
                raise Conflict("指定成果尚未通过核验", details={"output_id": output["id"]})
            if set(output["material_digests"]) != set(basis["digests"]):
                raise Conflict(
                    "指定成果的素材摘要不是当期确认内容，不能补齐新组",
                    details={
                        "output_id": output["id"],
                        "expected_digests": basis["digests"],
                        "output_digests": output["material_digests"],
                        "matched_versions": output["matched_versions"],
                    },
                )
            if output["id"] in corrected_ids:
                raise Conflict(
                    "指定成果曾在本校实际交付纠正中被指出，不能在本校静默复用",
                    details={"output_id": output["id"]},
                )
            if output["mode"] == requested_mode:
                return output, requested_mode, None, []
            temp_mode = self.get_mode(output["mode"])
            req_mode = self.get_mode(requested_mode)
            if requested_mode not in temp_mode.get("temporary_for", []):
                raise Conflict("指定成果的读法不是公开允许的临时替代")
            if temp_mode["mix_cover"] != req_mode["mix_cover"]:
                raise Conflict("临时读法与需求读法的 mix_cover 不同")
            if not app["mix_ok"]:
                raise Conflict("学校申请未允许组合读法")
            confirmation = self.find_confirmation(
                app["id"], chapter, requested_mode, output["mode"]
            )
            if not confirmation:
                raise Conflict("学校尚未对该临时读法作实际确认")
            if output["takeover_required"] and not output["takeover_exception_approved"]:
                raise Conflict("被换派旧稿缺少核验员载明理由的采用决定")
            return output, output["mode"], confirmation, []

        formal = [o for o in self.qualified_outputs(chapter, requested_mode, app["effective_version"]) if usable(o)]
        if formal:
            formal.sort(key=lambda o: (o.get("latest_verification", {}).get("verified_at", ""), o.get("arrived", ""), o["id"]))
            return formal[-1], requested_mode, None, []

        if allow_temporary:
            req_mode = self.get_mode(requested_mode)
            for row in self.db.execute("SELECT id FROM modes ORDER BY id"):
                temp_id = row["id"]
                temp_mode = self.get_mode(temp_id)
                if requested_mode not in temp_mode.get("temporary_for", []):
                    continue
                if temp_mode["mix_cover"] != req_mode["mix_cover"] or not app["mix_ok"]:
                    continue
                confirmation = self.find_confirmation(app["id"], chapter, requested_mode, temp_id)
                if not confirmation:
                    continue
                candidates = [
                    o
                    for o in self.qualified_outputs(chapter, temp_id, app["effective_version"])
                    if usable(o)
                ]
                if candidates:
                    candidates.sort(key=lambda o: (o.get("latest_verification", {}).get("verified_at", ""), o.get("arrived", ""), o["id"]))
                    return candidates[-1], temp_id, confirmation, []

        blockers.append(
            f"章节 {chapter} 的 {requested_mode} 正式成果或已确认临时读法尚不齐备"
        )
        return None, None, None, blockers

    def delivery_plan(self, application_id: str, requested_mode: str | None = None) -> dict[str, Any]:
        app = self.get_application(application_id)
        modes = [requested_mode] if requested_mode else app["modes"]
        plan_modes = []
        for mode in modes:
            items = []
            complete = True
            for chapter in app["chapters"]:
                output, delivered_mode, confirmation, blockers = self._select_output_for_requirement(
                    app, chapter, mode
                )
                if blockers or output is None:
                    complete = False
                items.append(
                    {
                        "chapter": chapter,
                        "requested_mode": mode,
                        "ready": output is not None,
                        "selected_output_id": output["id"] if output else None,
                        "delivered_mode": delivered_mode,
                        "temporary": bool(delivered_mode and delivered_mode != mode),
                        "confirmation_id": confirmation["id"] if confirmation else None,
                        "blockers": blockers,
                        "formal_candidates": [
                            self.output_summary(o)
                            for o in self.qualified_outputs(chapter, mode, app["effective_version"])
                        ],
                    }
                )
            selected_modes = [i["delivered_mode"] for i in items if i["delivered_mode"]]
            covers = {self.get_mode(m)["mix_cover"] for m in selected_modes}
            compatible = len(covers) <= 1 and (
                len(set(selected_modes)) <= 1 or bool(app["mix_ok"])
            )
            plan_modes.append(
                {
                    "requested_mode": mode,
                    "complete": complete and compatible,
                    "chapter_count": len(app["chapters"]),
                    "ready_count": sum(1 for i in items if i["ready"]),
                    "mode_compatible": compatible,
                    "mix_cover": next(iter(covers)) if len(covers) == 1 else None,
                    "items": items,
                }
            )
        return {
            "application_id": app["id"],
            "effective_version": app["effective_version"],
            "plans": plan_modes,
        }

    def claim_delivery(self, application_id: str, data: dict[str, Any]) -> dict[str, Any]:
        app = self.get_application(application_id)
        requested_mode = data.get("requested_mode") or data.get("mode")
        if requested_mode is None:
            if len(app["modes"]) == 1:
                requested_mode = app["modes"][0]
            else:
                raise ValidationFailed("多读法申请必须指定本次领取的 requested_mode")
        if requested_mode not in app["modes"]:
            raise ValidationFailed("requested_mode 不在申请范围内")

        selections = data.get("selections") or data.get("outputs") or []
        explicit: dict[str, str] = {}
        if isinstance(selections, dict):
            explicit = dict(selections)
        else:
            for sel in selections:
                ch = sel.get("chapter")
                oid = sel.get("output_id") or sel.get("id")
                if not ch or not oid:
                    raise ValidationFailed("selections 每项必须包含 chapter 和 output_id")
                explicit[ch] = oid

        chosen = []
        all_blockers = []
        for chapter in app["chapters"]:
            output, delivered_mode, confirmation, blockers = self._select_output_for_requirement(
                app,
                chapter,
                requested_mode,
                explicit_output_id=explicit.get(chapter),
            )
            all_blockers.extend(blockers)
            if output is not None and delivered_mode is not None:
                chosen.append((chapter, output, delivered_mode, confirmation))

        plan = self.delivery_plan(app["id"], requested_mode)
        mode_plan = next(p for p in plan["plans"] if p["requested_mode"] == requested_mode)
        if len(chosen) != len(app["chapters"]):
            raise Conflict(
                "所需章节尚未齐备，不能领取成组交付",
                details={"plan": mode_plan, "blockers": all_blockers},
            )

        delivered_modes = [m for _, _, m, _ in chosen]
        covers = {self.get_mode(m)["mix_cover"] for m in delivered_modes}
        if len(covers) != 1:
            raise Conflict("所选成果的 mix_cover 不同，不能成组交付", details={"covers": sorted(covers)})
        if len(set(delivered_modes)) > 1 and not app["mix_ok"]:
            raise Conflict("学校未允许组合不同读法", details={"mix_ok": False})
        for chapter, output, delivered_mode, confirmation in chosen:
            if delivered_mode != requested_mode and confirmation is None:
                raise Conflict(f"章节 {chapter} 的临时读法缺少实际确认")
            existing = self.db.execute(
                """SELECT id, delivery_id FROM acceptances
                   WHERE application_id=? AND chapter=? AND delivered_mode=?
                     AND status='occupied'""",
                (app["id"], chapter, delivered_mode),
            ).fetchone()
            if existing:
                raise Conflict(
                    "同一章和读法已有一个成果占用学校验收位",
                    details={
                        "chapter": chapter,
                        "mode": delivered_mode,
                        "acceptance_id": existing["id"],
                        "delivery_id": existing["delivery_id"],
                    },
                )

        has_temporary = any(m != requested_mode for _, _, m, _ in chosen)
        delivery_id = data.get("id") or _uuid("delivery")
        now = self._now()
        snapshot_items = []
        with self._lock:
            self.db.execute(
                """INSERT INTO deliveries
                   (id, application_id, school, kind, requested_mode, mix_cover,
                    formal_complete, original_delivery_id, note, created_at, snapshot_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    delivery_id,
                    app["id"],
                    app["school"],
                    "temporary_group" if has_temporary else "full_group",
                    requested_mode,
                    next(iter(covers)),
                    0 if has_temporary else 1,
                    data.get("original_delivery_id"),
                    data.get("note"),
                    now,
                    "{}",
                ),
            )
            for index, (chapter, output, delivered_mode, confirmation) in enumerate(chosen):
                acceptance_id = _uuid("acc")
                item_id = _uuid("ditem")
                kind = "temporary" if delivered_mode != requested_mode else "formal"
                basis = self.chapter_basis(app["effective_version"], chapter)
                self.db.execute(
                    """INSERT INTO acceptances
                       (id, application_id, school, chapter, requested_mode,
                        delivered_mode, output_id, delivery_id, kind, basis_version,
                        status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'occupied', ?)""",
                    (
                        acceptance_id,
                        app["id"],
                        app["school"],
                        chapter,
                        requested_mode,
                        delivered_mode,
                        output["id"],
                        delivery_id,
                        kind,
                        app["effective_version"],
                        now,
                    ),
                )
                self.db.execute(
                    """INSERT INTO delivery_items
                       (id, delivery_id, ord, chapter, requested_mode, delivered_mode,
                        output_id, acceptance_id, temporary, basis_version,
                        digests_json, manifest, locator, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'delivered')""",
                    (
                        item_id,
                        delivery_id,
                        index,
                        chapter,
                        requested_mode,
                        delivered_mode,
                        output["id"],
                        acceptance_id,
                        1 if kind == "temporary" else 0,
                        app["effective_version"],
                        _dumps(output["material_digests"]),
                        output.get("manifest"),
                        output.get("locator"),
                    ),
                )
                snapshot_items.append({"delivery_item_id": item_id, "acceptance_id": acceptance_id})
            self.db.execute(
                "UPDATE deliveries SET snapshot_json=? WHERE id=?",
                (_dumps({"claimed_at": now, "items": snapshot_items, "request": data}), delivery_id),
            )
            self._audit(
                "delivery.claimed",
                actor=app["school"],
                entity_type="delivery",
                entity_id=delivery_id,
                detail={"application_id": app["id"], "temporary": has_temporary},
            )
            self.db.commit()
        return self.get_delivery(delivery_id)

    def get_delivery(self, delivery_id: str) -> dict[str, Any]:
        row = self._get_row("deliveries", delivery_id)
        delivery = dict(row)
        delivery["snapshot"] = _loads(delivery.pop("snapshot_json"), {})
        items = []
        for irow in self.db.execute(
            "SELECT * FROM delivery_items WHERE delivery_id=? ORDER BY ord, rowid",
            (delivery_id,),
        ):
            item = dict(irow)
            item["material_digests"] = _loads(item.pop("digests_json"), [])
            item["temporary"] = bool(item["temporary"])
            arow = self.db.execute(
                "SELECT status, correction_open, replaced_by FROM acceptances WHERE id=?",
                (item["acceptance_id"],),
            ).fetchone()
            item["acceptance_status"] = arow["status"] if arow else None
            item["correction_open"] = bool(arow["correction_open"]) if arow else False
            items.append(item)
        delivery["items"] = items
        delivery["formal_complete"] = bool(delivery["formal_complete"])
        return delivery

    def list_deliveries(
        self, *, school: str | None = None, application_id: str | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT id FROM deliveries WHERE 1=1"
        params: list[Any] = []
        if school:
            sql += " AND school=?"
            params.append(school)
        if application_id:
            sql += " AND application_id=?"
            params.append(application_id)
        sql += " ORDER BY created_at, id"
        return [self.get_delivery(r["id"]) for r in self.db.execute(sql, params).fetchall()]

    def supplement_temporary_delivery(
        self, delivery_id: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data = data or {}
        original = self.get_delivery(delivery_id)
        app = self.get_application(original["application_id"])
        if original["kind"] != "temporary_group":
            raise ValidationFailed("只有临时组合交付需要补齐正式版", details={"delivery_id": delivery_id})

        only_chapters = set(_as_list(data.get("chapters")))
        explicit: dict[str, str] = {}
        for sel in data.get("selections", []):
            explicit[sel["chapter"]] = sel.get("output_id")

        ready: list[tuple[dict[str, Any], dict[str, Any]]] = []
        pending = []
        for item in original["items"]:
            if not item["temporary"]:
                continue
            if only_chapters and item["chapter"] not in only_chapters:
                continue
            existing_formal = self.db.execute(
                """SELECT id FROM acceptances
                   WHERE application_id=? AND chapter=? AND requested_mode=?
                     AND delivered_mode=? AND status='occupied'""",
                (app["id"], item["chapter"], item["requested_mode"], item["requested_mode"]),
            ).fetchone()
            if existing_formal:
                continue
            output, delivered_mode, _, blockers = self._select_output_for_requirement(
                app,
                item["chapter"],
                item["requested_mode"],
                explicit_output_id=explicit.get(item["chapter"]),
                allow_temporary=False,
            )
            if output is None:
                pending.append(
                    {
                        "chapter": item["chapter"],
                        "requested_mode": item["requested_mode"],
                        "blockers": blockers,
                    }
                )
            else:
                ready.append((item, output))

        if not ready:
            raise Conflict(
                "没有可补齐的正式成果",
                details={"pending": pending},
            )

        supplement_id = data.get("id") or _uuid("supplement")
        now = self._now()
        with self._lock:
            self.db.execute(
                """INSERT INTO deliveries
                   (id, application_id, school, kind, requested_mode, mix_cover,
                    formal_complete, original_delivery_id, note, created_at, snapshot_json)
                   VALUES (?, ?, ?, 'supplement', ?, ?, 0, ?, ?, ?, '{}')""",
                (
                    supplement_id,
                    app["id"],
                    app["school"],
                    original.get("requested_mode"),
                    "formal",
                    original["id"],
                    data.get("note") or "临时读法后的正式版补齐",
                    now,
                ),
            )
            for old_item, output in ready:
                acceptance_id = _uuid("acc")
                new_item_id = _uuid("ditem")
                self.db.execute(
                    """INSERT INTO acceptances
                       (id, application_id, school, chapter, requested_mode,
                        delivered_mode, output_id, delivery_id, kind, basis_version,
                        status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'occupied', ?)""",
                    (
                        acceptance_id,
                        app["id"],
                        app["school"],
                        old_item["chapter"],
                        old_item["requested_mode"],
                        old_item["requested_mode"],
                        output["id"],
                        supplement_id,
                        "formal",
                        app["effective_version"],
                        now,
                    ),
                )
                self.db.execute(
                    """INSERT INTO delivery_items
                       (id, delivery_id, ord, chapter, requested_mode, delivered_mode,
                        output_id, acceptance_id, temporary, basis_version,
                        digests_json, manifest, locator, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'delivered')""",
                    (
                        new_item_id,
                        supplement_id,
                        len(ready),
                        old_item["chapter"],
                        old_item["requested_mode"],
                        old_item["requested_mode"],
                        output["id"],
                        acceptance_id,
                        app["effective_version"],
                        _dumps(output["material_digests"]),
                        output.get("manifest"),
                        output.get("locator"),
                    ),
                )
                # 正式版到位后，临时验收位让位；原始交付快照仍保留。
                self.db.execute(
                    """UPDATE acceptances
                       SET status='superseded', replaced_by=?, released_at=?
                       WHERE id=? AND status='occupied'""",
                    (acceptance_id, now, old_item["acceptance_id"]),
                )
            all_temp = [i for i in original["items"] if i["temporary"]]
            replaced = self.db.execute(
                """SELECT COUNT(*) AS n FROM acceptances
                   WHERE application_id=? AND kind='temporary' AND status='superseded'""",
                (app["id"],),
            ).fetchone()["n"]
            if replaced >= len(all_temp):
                self.db.execute("UPDATE deliveries SET formal_complete=1 WHERE id=?", (supplement_id,))
            self._audit(
                "delivery.supplemented",
                actor=app["school"],
                entity_type="delivery",
                entity_id=supplement_id,
                detail={"original": original["id"], "pending": pending},
            )
            self.db.commit()
        return {
            "supplement": self.get_delivery(supplement_id),
            "pending": pending,
            "formal_complete_for_original_group": not pending and len(ready) == len(only_chapters or all_temp),
        }

    # ------------------------------------------------------------------
    # Corrections
    # ------------------------------------------------------------------

    def create_correction(self, delivery_id: str, data: dict[str, Any]) -> dict[str, Any]:
        delivery = self.get_delivery(delivery_id)
        editor = data.get("editor")
        reason = data.get("reason") or data.get("description")
        if not editor:
            raise ValidationFailed("editor 不能为空")
        if not reason:
            raise ValidationFailed("reason/description 不能为空")

        item_ids = set(_as_list(data.get("item_ids")))
        chapter_modes = data.get("targets") or []
        targeted = []
        for item in delivery["items"]:
            if data.get("all_items") or (item["id"] in item_ids):
                targeted.append(item)
            else:
                for target in chapter_modes:
                    if item["chapter"] == target.get("chapter") and (
                        not target.get("mode")
                        or item["delivered_mode"] == target["mode"]
                        or item["requested_mode"] == target["mode"]
                    ):
                        targeted.append(item)
                        break
        # Deduplicate.
        seen = set()
        targeted = [x for x in targeted if not (x["id"] in seen or seen.add(x["id"]))]
        if not targeted:
            raise ValidationFailed("纠正必须指向该次实际交付中的至少一个 item")

        correction_id = data.get("id") or _uuid("cor")
        now = self._now()
        with self._lock:
            self.db.execute(
                """INSERT INTO corrections
                   (id, delivery_id, application_id, school, editor, defect_code,
                    reason, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)""",
                (
                    correction_id,
                    delivery["id"],
                    delivery["application_id"],
                    delivery["school"],
                    editor,
                    data.get("defect_code"),
                    reason,
                    now,
                ),
            )
            for item in targeted:
                ci_id = _uuid("citem")
                self.db.execute(
                    """INSERT INTO correction_items
                       (id, correction_id, delivery_item_id, chapter, requested_mode,
                        delivered_mode, old_output_id, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'open')""",
                    (
                        ci_id,
                        correction_id,
                        item["id"],
                        item["chapter"],
                        item["requested_mode"],
                        item["delivered_mode"],
                        item["output_id"],
                    ),
                )
                # 标记该学校槽位的当前占用记录；若历史交付已经被替换，
                # 当前 replacement 验收位也应在看板中显示为纠正处理中。
                self.db.execute(
                    """UPDATE acceptances SET correction_open=1
                       WHERE application_id=? AND chapter=? AND delivered_mode=?
                         AND status='occupied'""",
                    (delivery["application_id"], item["chapter"], item["delivered_mode"]),
                )
                if data.get("create_commissions"):
                    commission = self.create_commission(
                        {
                            "application_id": delivery["application_id"],
                            "chapter": item["chapter"],
                            "requested_mode": item["requested_mode"],
                            "mode": item["delivered_mode"],
                            "correction_id": correction_id,
                            "correction_item_id": ci_id,
                            "reason": reason,
                            "actor": editor,
                            "allow_alternative": True,
                            "version": data.get("version")
                            or self.get_application(delivery["application_id"])["effective_version"],
                        }
                    )
                    self.db.execute(
                        "UPDATE correction_items SET new_commission_id=? WHERE id=?",
                        (commission["id"], ci_id),
                    )
            self._audit(
                "correction.issued",
                actor=editor,
                entity_type="correction",
                entity_id=correction_id,
                detail={"delivery_id": delivery_id, "items": [i["id"] for i in targeted]},
            )
            self.db.commit()
        return self.get_correction(correction_id)

    def get_correction(self, correction_id: str) -> dict[str, Any]:
        row = self._get_row("corrections", correction_id)
        correction = dict(row)
        items = []
        for irow in self.db.execute(
            "SELECT * FROM correction_items WHERE correction_id=? ORDER BY rowid",
            (correction_id,),
        ):
            item = dict(irow)
            if item.get("new_commission_id"):
                item["commission"] = self.get_commission(item["new_commission_id"])
            if item.get("replacement_output_id"):
                item["replacement_output"] = self.output_summary(
                    self.get_output(item["replacement_output_id"])
                )
            items.append(item)
        correction["items"] = items
        correction["progress"] = {
            "total": len(items),
            "resolved": sum(1 for i in items if i["status"] == "resolved"),
            "open": sum(1 for i in items if i["status"] == "open"),
        }
        return correction

    def list_corrections(self, *, school: str | None = None) -> list[dict[str, Any]]:
        if school:
            rows = self.db.execute(
                "SELECT id FROM corrections WHERE school=? ORDER BY created_at", (school,)
            ).fetchall()
        else:
            rows = self.db.execute("SELECT id FROM corrections ORDER BY created_at").fetchall()
        return [self.get_correction(r["id"]) for r in rows]

    def resolve_correction(
        self, correction_id: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data = data or {}
        correction = self.get_correction(correction_id)
        app = self.get_application(correction["application_id"])
        explicit: dict[str, str] = {}
        school_corrected_ids = self._corrected_output_ids(app["id"])
        for rep in data.get("replacements", []):
            key = rep.get("correction_item_id") or rep.get("id")
            explicit[key] = rep.get("output_id")
            if rep.get("chapter"):
                explicit[f"chapter:{rep['chapter']}"] = rep.get("output_id")

        resolved: list[tuple[dict[str, Any], dict[str, Any]]] = []
        pending = []
        for citem in correction["items"]:
            if citem["status"] == "resolved":
                continue
            output_id = explicit.get(citem["id"]) or explicit.get(f"chapter:{citem['chapter']}")
            output = None
            original_ditem = self.db.execute(
                "SELECT * FROM delivery_items WHERE id=?", (citem["delivery_item_id"],)
            ).fetchone()
            original_digests = set(_loads(original_ditem["digests_json"], [])) if original_ditem else set()
            current_digests = set(
                self.chapter_basis(app["effective_version"], citem["chapter"])["digests"]
            )
            if output_id:
                output = self.get_output(output_id)
            else:
                # 默认寻找同读法的合格替代成果；它可以按原交付依据修复，
                # 也可以按改稿后的当期依据替代，但不能是无关内容。
                candidates = self.qualified_outputs(citem["chapter"], citem["delivered_mode"])
                candidates = [
                    o
                    for o in candidates
                    if o["id"] not in school_corrected_ids
                    and (
                        set(o["material_digests"]) == current_digests
                        or set(o["material_digests"]) == original_digests
                    )
                    and not (o["takeover_required"] and not o["takeover_exception_approved"])
                ]
                candidates.sort(
                    key=lambda o: (
                        o.get("latest_verification", {}).get("verified_at", ""),
                        o.get("arrived", ""),
                        o["id"],
                    )
                )
                if candidates:
                    output = candidates[-1]

            if output is None or not output["qualified"]:
                pending.append({"correction_item_id": citem["id"], "chapter": citem["chapter"]})
                continue

            if output["id"] in school_corrected_ids and not data.get("allow_corrected_output"):
                raise Conflict(
                    "替代成果本身曾在本校纠正范围内；如确需复用必须显式 allow_corrected_output",
                    details={"output_id": output["id"]},
                )

            if output["chapter"] != citem["chapter"] or output["mode"] != citem["delivered_mode"]:
                raise ValidationFailed("替代成果的章节或读法与纠正项不一致")
            output_digests = set(output["material_digests"])
            if output_digests != current_digests and output_digests != original_digests:
                raise Conflict(
                    "替代成果既不符合当期确认内容，也不符合原交付内容依据",
                    details={"output_id": output["id"]},
                )
            if output["takeover_required"] and not output["takeover_exception_approved"]:
                raise Conflict("被换派旧稿缺少载明理由的采用决定")
            resolved.append((citem, output))

        if not resolved:
            raise Conflict("没有可用于解决纠正的合格替代成果", details={"pending": pending})

        replacement_delivery_id = data.get("id") or _uuid("replacement")
        now = self._now()
        with self._lock:
            self.db.execute(
                """INSERT INTO deliveries
                   (id, application_id, school, kind, requested_mode, mix_cover,
                    formal_complete, original_delivery_id, correction_id, note,
                    created_at, snapshot_json)
                   VALUES (?, ?, ?, 'correction_replacement', ?, ?, 1, ?, ?, ?, ?, '{}')""",
                (
                    replacement_delivery_id,
                    app["id"],
                    app["school"],
                    correction["items"][0]["requested_mode"] if correction["items"] else None,
                    "replacement",
                    correction["delivery_id"],
                    correction["id"],
                    data.get("note") or "编辑纠正后的替代成果",
                    now,
                ),
            )
            for citem, output in resolved:
                old_acceptance = self.db.execute(
                    "SELECT * FROM acceptances WHERE delivery_id=? AND chapter=? AND delivered_mode=?",
                    (correction["delivery_id"], citem["chapter"], citem["delivered_mode"]),
                ).fetchone()
                if old_acceptance is None or old_acceptance["status"] != "occupied":
                    current_acceptance = self.db.execute(
                        """SELECT * FROM acceptances
                           WHERE application_id=? AND chapter=? AND delivered_mode=?
                             AND status='occupied'
                           ORDER BY rowid DESC LIMIT 1""",
                        (app["id"], citem["chapter"], citem["delivered_mode"]),
                    ).fetchone()
                    if current_acceptance is not None:
                        old_acceptance = current_acceptance
                acceptance_id = _uuid("acc")
                item_id = _uuid("ditem")
                if old_acceptance:
                    # 先释放同章同读法的旧验收位，满足部分唯一索引。
                    self.db.execute(
                        """UPDATE acceptances
                           SET status='superseded', correction_open=0, replaced_by=?,
                               released_at=?
                           WHERE id=? AND status='occupied'""",
                        (acceptance_id, now, old_acceptance["id"]),
                    )
                self.db.execute(
                    """INSERT INTO acceptances
                       (id, application_id, school, chapter, requested_mode,
                        delivered_mode, output_id, delivery_id, kind, basis_version,
                        status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'occupied', ?)""",
                    (
                        acceptance_id,
                        app["id"],
                        app["school"],
                        citem["chapter"],
                        citem["requested_mode"],
                        citem["delivered_mode"],
                        output["id"],
                        replacement_delivery_id,
                        "formal",
                        app["effective_version"],
                        now,
                    ),
                )
                self.db.execute(
                    """INSERT INTO delivery_items
                       (id, delivery_id, ord, chapter, requested_mode, delivered_mode,
                        output_id, acceptance_id, temporary, basis_version,
                        digests_json, manifest, locator, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'replacement')""",
                    (
                        item_id,
                        replacement_delivery_id,
                        0,
                        citem["chapter"],
                        citem["requested_mode"],
                        citem["delivered_mode"],
                        output["id"],
                        acceptance_id,
                        app["effective_version"],
                        _dumps(output["material_digests"]),
                        output.get("manifest"),
                        output.get("locator"),
                    ),
                )
                self.db.execute(
                    """UPDATE correction_items
                       SET status='resolved', replacement_output_id=?,
                           replacement_delivery_id=?
                       WHERE id=?""",
                    (output["id"], replacement_delivery_id, citem["id"]),
                )
            open_count = self.db.execute(
                "SELECT COUNT(*) AS n FROM correction_items WHERE correction_id=? AND status='open'",
                (correction_id,),
            ).fetchone()["n"]
            if open_count == 0:
                self.db.execute(
                    "UPDATE corrections SET status='resolved', resolved_at=? WHERE id=?",
                    (now, correction_id),
                )
            # 若同一槽位还挂着另一张未结纠正，新验收位仍应显示 correction_open。
            for citem, _output in resolved:
                other_open = self.db.execute(
                    """SELECT COUNT(*) AS n
                       FROM correction_items ci
                       JOIN corrections c ON c.id = ci.correction_id
                       WHERE c.application_id=? AND ci.chapter=? AND ci.delivered_mode=?
                         AND ci.status='open'""",
                    (app["id"], citem["chapter"], citem["delivered_mode"]),
                ).fetchone()["n"]
                self.db.execute(
                    """UPDATE acceptances SET correction_open=?
                       WHERE application_id=? AND chapter=? AND delivered_mode=?
                         AND status='occupied'""",
                    (1 if other_open else 0, app["id"], citem["chapter"], citem["delivered_mode"]),
                )
            self._audit(
                "correction.resolved",
                actor=data.get("actor", "coordinator"),
                entity_type="correction",
                entity_id=correction_id,
                detail={"delivery_id": replacement_delivery_id, "pending": pending},
            )
            self.db.commit()
        return {
            "correction": self.get_correction(correction_id),
            "replacement_delivery": self.get_delivery(replacement_delivery_id),
            "pending": pending,
        }

    # ------------------------------------------------------------------
    # School board
    # ------------------------------------------------------------------

    def school_board(self, school: str) -> dict[str, Any]:
        applications = self.list_applications(school=school)
        app_views = []
        for app in applications:
            detail = self.application_detail(app["id"])
            deliveries = self.list_deliveries(application_id=app["id"])
            corrections = self.list_corrections(school=school)
            corrections = [c for c in corrections if c["application_id"] == app["id"]]

            slots = self.db.execute(
                "SELECT * FROM acceptances WHERE application_id=? ORDER BY chapter, rowid",
                (app["id"],),
            ).fetchall()
            active_slots = []
            for row in slots:
                slot = dict(row)
                slot["output"] = self.output_summary(self.get_output(slot["output_id"]))
                active_slots.append(slot)
            app_commissions = self.list_commissions(application_id=app["id"])

            chapters = []
            for chapter in app["chapters"]:
                req_views = []
                for mode in app["modes"]:
                    req = next(
                        r
                        for r in detail["requirements"]
                        if r["chapter"] == chapter and r["requested_mode"] == mode
                    )
                    formal_slot = next(
                        (
                            s
                            for s in active_slots
                            if s["chapter"] == chapter
                            and s["requested_mode"] == mode
                            and s["delivered_mode"] == mode
                            and s["status"] == "occupied"
                        ),
                        None,
                    )
                    temp_slot = next(
                        (
                            s
                            for s in active_slots
                            if s["chapter"] == chapter
                            and s["requested_mode"] == mode
                            and s["kind"] == "temporary"
                            and s["status"] == "occupied"
                        ),
                        None,
                    )
                    correction = next(
                        (
                            c
                            for c in corrections
                            for ci in c["items"]
                            if ci["chapter"] == chapter
                            and ci["requested_mode"] == mode
                            and ci["status"] == "open"
                        ),
                        None,
                    )
                    if correction:
                        status = "correction_open"
                    elif formal_slot:
                        status = "formal_delivered"
                    elif temp_slot:
                        status = "temporary_delivered_awaiting_formal"
                    elif req["formal_outputs"]:
                        status = "ready_to_claim"
                    else:
                        status = "missing_or_in_production"
                    requirement_commissions = [
                        {
                            "id": c["id"],
                            "requested_mode": c["requested_mode"],
                            "production_mode": c["mode"],
                            "vendor_id": c["vendor_id"],
                            "status": c["status"],
                            "due": c["due"],
                            "expires_at": c["expires_at"],
                            "basis_version": c["version"],
                            "basis_changed": c["basis_changed"],
                            "reassigned_to": c["reassigned_to"],
                            "updated_at": c["updated_at"],
                        }
                        for c in app_commissions
                        if c["chapter"] == chapter
                        and (c["requested_mode"] == mode or c["mode"] == mode)
                    ]
                    req_views.append(
                        {
                            "requested_mode": mode,
                            "status": status,
                            "formal_slot": formal_slot,
                            "temporary_slot": temp_slot,
                            "open_correction_id": correction["id"] if correction else None,
                            "formal_candidates": req["formal_outputs"],
                            "alternatives": req["alternatives"],
                            "commissions": requirement_commissions,
                        }
                    )
                chapters.append({"chapter": chapter, "requirements": req_views})

            usable_deliveries = []
            for delivery in deliveries:
                usable_items = []
                unavailable_items = []
                for item in delivery["items"]:
                    if item["correction_open"] or item["acceptance_status"] != "occupied":
                        unavailable_items.append(item)
                    else:
                        usable_items.append(item)
                usable_deliveries.append(
                    {
                        "delivery": delivery,
                        "usable_items": usable_items,
                        "unavailable_items": unavailable_items,
                    }
                )

            total_requirements = len(app["chapters"]) * len(app["modes"])
            formal_done = sum(
                1
                for ch in chapters
                for r in ch["requirements"]
                if r["status"] == "formal_delivered"
            )
            temporary_done = sum(
                1
                for ch in chapters
                for r in ch["requirements"]
                if r["status"] == "temporary_delivered_awaiting_formal"
            )
            correction_open = sum(
                1
                for ch in chapters
                for r in ch["requirements"]
                if r["status"] == "correction_open"
            )
            app_views.append(
                {
                    "application": detail,
                    "chapters": chapters,
                    "progress": {
                        "requirements_total": total_requirements,
                        "formal_delivered": formal_done,
                        "temporary_only": temporary_done,
                        "correction_open": correction_open,
                        "formal_percent": round(100 * formal_done / total_requirements)
                        if total_requirements
                        else 0,
                    },
                    "delivery_history": deliveries,
                    "usable_delivery_views": usable_deliveries,
                    "corrections": corrections,
                    "original_sets_traceable": [
                        {
                            "delivery_id": d["id"],
                            "kind": d["kind"],
                            "created_at": d["created_at"],
                            "original_delivery_id": d["original_delivery_id"],
                            "output_ids": [i["output_id"] for i in d["items"]],
                            "locators": [i["locator"] for i in d["items"]],
                        }
                        for d in deliveries
                    ],
                }
            )
        return {"school": school, "applications": app_views}
