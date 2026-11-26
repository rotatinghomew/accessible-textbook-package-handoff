"""覆盖交接后端关键业务约束的行为测试。"""

from __future__ import annotations

import json
import sys
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from handoff import Conflict, HandoffService, ValidationFailed, create_server, dispatch  # noqa: E402

DATA = ROOT / "data"


class HandoffBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = HandoffService(":memory:", data_dir=DATA)

    def tearDown(self) -> None:
        self.svc.close()

    def verify_seed_outputs(self, *ids: str) -> None:
        for output_id in ids:
            self.svc.submit_verification(
                output_id,
                {
                    "verifier": "independent-verifier",
                    "format_passed": True,
                    "content_passed": True,
                    "reason": "格式与素材摘要均符合",
                },
            )

    def test_application_reports_public_combinations_and_unpromisable_conditions(self):
        r01 = self.svc.application_detail("r01")
        self.assertTrue(r01["can_promise_now"])

        r02 = self.svc.application_detail("r02")
        u1_epub = next(
            r for r in r02["requirements"] if r["chapter"] == "u1" and r["requested_mode"] == "epub"
        )
        mp3 = next(a for a in u1_epub["alternatives"] if a["mode"] == "mp3")
        self.assertEqual(mp3["mix_cover"], "speech")
        self.assertTrue(mp3["publicly_allowed"])
        self.assertFalse(mp3["school_mix_ok"])
        self.assertFalse(mp3["actually_confirmed"])
        self.assertFalse(mp3["can_use_in_claim"])

        with self.assertRaises(ValidationFailed):
            self.svc.confirm_temporary_mode(
                "r02",
                {
                    "chapter": "u1",
                    "requested_mode": "epub",
                    "temporary_mode": "mp3",
                    "confirmed_by": "s02",
                },
            )

    def test_revision_uses_current_content_and_keeps_old_real_output(self):
        self.svc.confirm_edition("r2", application_ids=["r01", "r02"])
        self.verify_seed_outputs("pack-01", "pack-02", "pack-03", "pack-04")

        old_u2 = self.svc.get_output("pack-01")
        new_u2 = self.svc.get_output("pack-02")
        unchanged_u3 = self.svc.get_output("pack-04")
        self.assertEqual(old_u2["matched_versions"], ["r1"])
        self.assertEqual(new_u2["matched_versions"], ["r2"])
        self.assertEqual(unchanged_u3["matched_versions"], ["r1", "r2"])

        plan = self.svc.delivery_plan("r01", "epub")
        epub_plan = plan["plans"][0]
        selected = {i["chapter"]: i for i in epub_plan["items"]}
        self.assertIsNone(selected["u1"]["selected_output_id"])
        self.assertEqual(selected["u2"]["selected_output_id"], "pack-02")
        self.assertEqual(selected["u3"]["selected_output_id"], "pack-04")

        with self.assertRaises(Conflict) as ctx:
            self.svc.claim_delivery(
                "r01",
                {"requested_mode": "epub", "selections": {"u2": "pack-01"}},
            )
        self.assertIn("当期确认内容", str(ctx.exception))
        # 旧成果仍是已核验的真实产出，只是不能进入 r2 新组。
        self.assertTrue(self.svc.get_output("pack-01")["qualified"])

    def test_temporary_claim_supplement_and_original_trace(self):
        self.svc.confirm_edition("r2", application_ids=["r01"])
        self.verify_seed_outputs("pack-02", "pack-03", "pack-04")

        with self.assertRaises(Conflict):
            self.svc.claim_delivery("r01", {"requested_mode": "epub"})

        self.svc.confirm_temporary_mode(
            "r01",
            {
                "chapter": "u1",
                "requested_mode": "epub",
                "temporary_mode": "mp3",
                "confirmed_by": "s01-teacher",
            },
        )
        delivery = self.svc.claim_delivery("r01", {"requested_mode": "epub"})
        self.assertEqual(delivery["kind"], "temporary_group")
        self.assertFalse(delivery["formal_complete"])
        self.assertEqual(
            [(i["chapter"], i["delivered_mode"], i["output_id"]) for i in delivery["items"]],
            [("u1", "mp3", "pack-03"), ("u2", "epub", "pack-02"), ("u3", "epub", "pack-04")],
        )

        board_app = self.svc.school_board("s01")["applications"][0]
        self.assertEqual(board_app["progress"]["temporary_only"], 1)
        self.assertEqual(board_app["progress"]["formal_delivered"], 2)

        with self.assertRaises(Conflict):
            self.svc.supplement_temporary_delivery(delivery["id"], {})

        self.svc.record_output(
            {
                "id": "u1-epub-current",
                "vendor": "vendor-c",
                "chapter": "u1",
                "mode": "epub",
                "material_digests": ["diagram-b", "text-u1"],
                "manifest": "nav-v2",
                "locator": "artifact://vendor-c/u1",
            }
        )
        self.verify_seed_outputs("u1-epub-current")
        supplement = self.svc.supplement_temporary_delivery(delivery["id"], {})
        self.assertEqual(
            [i["output_id"] for i in supplement["supplement"]["items"]],
            ["u1-epub-current"],
        )
        self.assertTrue(supplement["formal_complete_for_original_group"])

        board_app = self.svc.school_board("s01")["applications"][0]
        self.assertEqual(board_app["progress"]["formal_delivered"], 3)
        self.assertEqual(board_app["progress"]["temporary_only"], 0)
        trace = board_app["original_sets_traceable"]
        self.assertEqual(trace[0]["output_ids"], ["pack-03", "pack-02", "pack-04"])
        self.assertTrue(any(t["kind"] == "supplement" for t in trace))

    def test_vendor_capacity_and_vendor_view_has_no_school_identity(self):
        self.svc.create_commission({"id": "brf-u2", "application_id": "r03", "chapter": "u2", "mode": "brf"})
        self.svc.create_commission({"id": "brf-u3", "application_id": "r03", "chapter": "u3", "mode": "brf"})
        self.svc.create_commission({"id": "brf-u1", "chapter": "u1", "version": "r2", "mode": "brf"})

        self.svc.claim_commission("brf-u2", "vendor-a")
        self.svc.claim_commission("brf-u3", "vendor-a")
        cap = self.svc.vendor_capacity("vendor-a")
        self.assertEqual(cap["active"], 2)
        self.assertEqual(cap["remaining"], 0)

        with self.assertRaises(Conflict):
            self.svc.claim_commission("brf-u1", "vendor-a")
        materials = self.svc.claim_commission("brf-u1", "vendor-b")
        self.assertNotIn("school", materials)
        self.assertNotIn("application_id", materials)

        # 回执到达并连接到制作中的委托后，容量用于剩余接单；提交待核验单列。
        output = self.svc.record_output(
            {
                "id": "brf-u2-receipt",
                "commission_id": "brf-u2",
                "vendor": "vendor-a",
                "chapter": "u2",
                "mode": "brf",
                "material_digests": ["diagram-b", "text-u2"],
                "arrived": "2026-12-04",
                "manifest": "brf",
                "locator": "artifact://a/u2",
            }
        )
        self.assertEqual(output["link_status"], "linked")
        cap = self.svc.vendor_capacity("vendor-a")
        self.assertEqual(cap["active"], 1)
        self.assertEqual(cap["awaiting_verification"], 1)
        self.assertEqual(cap["remaining"], 1)

        board = self.svc.vendor_board("vendor-a")
        serialized = json.dumps(board, ensure_ascii=False)
        self.assertNotIn("s03", serialized)
        for item in board["my_unfinished_commissions"]:
            self.assertNotIn("application_id", item)
            self.assertNotIn("school", item)

    def test_late_reassigned_output_is_retained_but_slot_is_unique(self):
        self.svc.create_commission({"id": "ord-u2", "application_id": "r03", "chapter": "u2", "mode": "brf"})
        self.svc.claim_commission("ord-u2", "vendor-a")
        reassigned = self.svc.reassign_commission(
            "ord-u2", {"new_commission_id": "ord-u2-b", "new_vendor_id": "vendor-b", "reason": "到期风险"}
        )
        self.assertEqual(reassigned["old"]["status"], "reassigned")

        late = self.svc.record_output(
            {
                "id": "late-original",
                "commission_id": "ord-u2",
                "vendor": "vendor-a",
                "chapter": "u2",
                "mode": "brf",
                "material_digests": ["diagram-b", "text-u2"],
                "manifest": "brf-v1",
                "locator": "artifact://a/late",
            }
        )
        self.assertEqual(late["link_status"], "late_rejected_for_delivery")

        # 无理由/未记载接管例外时，即使格式内容通过也不能自动占验收位。
        self.svc.submit_verification(
            "late-original",
            {"verifier": "iv", "format_passed": True, "content_passed": True},
        )
        with self.assertRaises(Conflict):
            self.svc.claim_delivery(
                "r03", {"requested_mode": "brf", "selections": {"u2": "late-original"}}
            )

        # 核验员可以有理由地接受适用的原产出。
        self.svc.submit_verification(
            "late-original",
            {
                "verifier": "iv",
                "format_passed": True,
                "content_passed": True,
                "adopt_after_takeover": True,
                "reason": "接替方尚未形成更适用成果，原产出摘要与当期内容一致",
            },
        )

        # 另一接替方也提交一个合格成果。
        self.svc.record_output(
            {
                "id": "successor-output",
                "commission_id": "ord-u2-b",
                "vendor": "vendor-b",
                "chapter": "u2",
                "mode": "brf",
                "material_digests": ["diagram-b", "text-u2"],
                "manifest": "brf-v2",
                "locator": "artifact://b/u2",
            }
        )
        self.verify_seed_outputs("successor-output")
        self.svc.record_output(
            {
                "id": "u3-brf-a",
                "vendor": "vendor-a",
                "chapter": "u3",
                "mode": "brf",
                "material_digests": ["text-u3"],
                "manifest": "brf-v1",
                "locator": "artifact://a/u3",
            }
        )
        self.svc.record_output(
            {
                "id": "u3-brf-b",
                "vendor": "vendor-b",
                "chapter": "u3",
                "mode": "brf",
                "material_digests": ["text-u3"],
                "manifest": "brf-v2",
                "locator": "artifact://b/u3",
            }
        )
        self.verify_seed_outputs("u3-brf-a", "u3-brf-b")

        delivery = self.svc.claim_delivery(
            "r03",
            {"requested_mode": "brf", "selections": {"u2": "late-original", "u3": "u3-brf-a"}},
        )
        self.assertEqual(delivery["items"][0]["output_id"], "late-original")

        with self.assertRaises(Conflict) as ctx:
            self.svc.claim_delivery(
                "r03",
                {
                    "id": "second-brf-set",
                    "requested_mode": "brf",
                    "selections": {"u2": "successor-output", "u3": "u3-brf-b"},
                },
            )
        self.assertEqual(ctx.exception.details["chapter"], "u2")

    def test_correction_is_scoped_to_one_school_and_preserves_other_school(self):
        self.svc.confirm_edition("r2", application_ids=["r01", "r02"])
        self.svc.record_output(
            {
                "id": "shared-u1-epub",
                "vendor": "vendor-c",
                "chapter": "u1",
                "mode": "epub",
                "material_digests": ["diagram-b", "text-u1"],
                "manifest": "nav-v2",
                "locator": "artifact://shared/u1",
            }
        )
        self.verify_seed_outputs("shared-u1-epub", "pack-02", "pack-04")

        d02 = self.svc.claim_delivery("r02", {"requested_mode": "epub"})
        d01 = self.svc.claim_delivery("r01", {"requested_mode": "epub"})
        self.assertEqual([i["output_id"] for i in d02["items"]], ["shared-u1-epub", "pack-02"])
        self.assertEqual([i["output_id"] for i in d01["items"]], ["shared-u1-epub", "pack-02", "pack-04"])

        correction = self.svc.create_correction(
            d01["id"],
            {
                "editor": "editor-li",
                "defect_code": "screen-reader-navigation",
                "reason": "实际交付的 nav-v1/相关导航有遗漏",
                "targets": [{"chapter": "u2", "mode": "epub"}],
            },
        )
        board01 = self.svc.school_board("s01")["applications"][0]
        usable_view = next(v for v in board01["usable_delivery_views"] if v["delivery"]["id"] == d01["id"])
        self.assertEqual(len(usable_view["usable_items"]), 2)
        self.assertEqual(len(usable_view["unavailable_items"]), 1)

        self.svc.record_output(
            {
                "id": "u2-navigation-fixed",
                "vendor": "vendor-c",
                "chapter": "u2",
                "mode": "epub",
                "material_digests": ["diagram-b", "text-u2"],
                "manifest": "nav-v3",
                "locator": "artifact://c/u2-fixed",
            }
        )
        self.verify_seed_outputs("u2-navigation-fixed")
        result = self.svc.resolve_correction(
            correction["id"],
            {
                "replacements": [
                    {
                        "correction_item_id": correction["items"][0]["id"],
                        "output_id": "u2-navigation-fixed",
                    }
                ]
            },
        )
        self.assertEqual(result["correction"]["progress"]["resolved"], 1)

        # s01 的原交付快照仍可查出 pack-02，但当前验收位已换成修复成果。
        old_d01 = self.svc.get_delivery(d01["id"])
        self.assertIn("pack-02", [i["output_id"] for i in old_d01["items"]])
        current_s01 = self.svc.school_board("s01")["applications"][0]
        u2_status = next(
            r
            for ch in current_s01["chapters"]
            if ch["chapter"] == "u2"
            for r in ch["requirements"]
            if r["requested_mode"] == "epub"
        )
        self.assertEqual(u2_status["status"], "formal_delivered")
        self.assertEqual(u2_status["formal_slot"]["output_id"], "u2-navigation-fixed")

        # s02 已确认范围不被连带撤销，也没有 s01 的纠正单。
        d02_after = self.svc.get_delivery(d02["id"])
        self.assertEqual(d02_after["items"][1]["output_id"], "pack-02")
        board02 = self.svc.school_board("s02")["applications"][0]
        self.assertEqual(board02["corrections"], [])
        u2_s02 = next(
            r
            for ch in board02["chapters"]
            if ch["chapter"] == "u2"
            for r in ch["requirements"]
        )
        self.assertEqual(u2_s02["formal_slot"]["output_id"], "pack-02")

    def test_dispatch_http_contract_and_live_server(self):
        status, payload = dispatch(self.svc, "GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

        status, payload = dispatch(
            self.svc,
            "POST",
            "/api/applications",
            {
                "id": "school-custom",
                "school": "s99",
                "version": "r2",
                "chapters": ["u3"],
                "modes": ["brf"],
                "mix_ok": False,
                "need_by": "2026-12-10",
            },
        )
        self.assertEqual(status, 201)
        self.assertEqual(payload["id"], "school-custom")

        server = create_server(":memory:", host="127.0.0.1", port=0, data_dir=DATA)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["ok"])
        finally:
            server.shutdown()
            server.server_close()
            server.service.close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
