"""M8 耗用回传闭环、凭证裁决、版本化历史召回与批次同版钉选单元测试。"""

from __future__ import annotations

import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from surgical_kit_recall.consumption_feedback import (
    EVENT_CORRECTION,
    SOURCE_ADD_ON_REQUISITION,
    SOURCE_ORIGINAL_PACK,
    STATUS_ADMITTED,
    STATUS_HELD,
    STATUS_VOIDED,
    ConsumptionEvent,
    ConsumptionFeedbackService,
    OrderConsumptionConfirmedError,
    RecommendationSnapshotMissingError,
    StaleRevisionConflict,
    UnknownConsumptionLineError,
    adjudicate_recall_eligibility,
)
from surgical_kit_recall.kit_rank_fuser import (
    FusedKitPlan,
    KitRecommendationItem,
)
from surgical_kit_recall.license_ban_enforcer import LicenseBanEnforcer
from surgical_kit_recall.surgery_order_intake import SurgeryOrderIntakeService
from surgical_kit_recall.vault_storage import SterileVault

BASELINE_CASES = [
    {
        "case_id": "CASE-B1",
        "anatomy": "distal_femur",
        "approach": "lateral",
        "requested_skus": ["008412"],
        "dispatched_skus": ["008412", "008415"],
        "display_ranks": {"008412": 1, "008415": 2},
        "used_in_or": ["008412", "008415"],
    }
]


def _make_order(order_id: str = "004301"):
    service = SurgeryOrderIntakeService()
    batch = service.intake_records(
        [
            {
                "order_id": order_id,
                "surgery_date": "2026-12-05",
                "hospital_code": "00105",
                "anatomy": "distal_femur",
                "approach": "lateral",
                "requested_sku": "008412",
                "requested_license": "000931",
                "target_diameter_mm": "4.5",
                "target_length_mm": "216.0",
                "quantity": "1",
                "clinical_note": "股骨远端锁定板跟台",
            }
        ]
    )
    assert not batch.rejected
    return batch.accepted[0]


def _make_plan(order, ban_hash: str, skus: tuple[str, ...]) -> FusedKitPlan:
    items = tuple(
        KitRecommendationItem(
            rank=index + 1,
            sku_code=sku,
            license_no="000931",
            name=f"mock-{sku}",
            tray_group="TRAY-FEMUR-LCP",
            fused_score=0.9 - index * 0.1,
            calibrated_confidence=0.8,
            source_channels=("history",),
            channel_ranks={"history": index + 1},
            warning_note="",
        )
        for index, sku in enumerate(skus)
    )
    return FusedKitPlan(
        order_id=order.order_id,
        hospital_code=order.hospital_code,
        surgery_date=order.surgery_date,
        status="READY_FOR_PACKING",
        ban_snapshot_hash=ban_hash,
        ban_policy_version="test-ban-1",
        fusion_config_digest="fuse_test_1",
        ood_rejected=False,
        ood_reason="",
        ood_energy=-1.0,
        approved_items=items,
        blocked_items=(),
    )


class TestAdjudicationRules(unittest.TestCase):
    """直接验证凭证/展示状态到召回准入的裁定矩阵。"""

    def test_aligned_pack_always_admitted(self) -> None:
        self.assertEqual(
            adjudicate_recall_eligibility(SOURCE_ORIGINAL_PACK, True, True)[0],
            STATUS_ADMITTED,
        )
        self.assertEqual(
            adjudicate_recall_eligibility(SOURCE_ORIGINAL_PACK, True, False)[0],
            STATUS_ADMITTED,
        )

    def test_add_on_unaligned_displayed_provisionally_admitted_but_non_displayed_held(self) -> None:
        status, reason = adjudicate_recall_eligibility(
            SOURCE_ADD_ON_REQUISITION, False, True
        )
        self.assertEqual(status, STATUS_ADMITTED)
        self.assertEqual(reason, "ADD_ON_DISPLAYED_PROVISIONAL")

        status, reason = adjudicate_recall_eligibility(
            SOURCE_ADD_ON_REQUISITION, False, False
        )
        self.assertEqual(status, STATUS_HELD)
        self.assertEqual(reason, "ADD_ON_VOUCHER_PENDING_NEVER_DISPLAYED")

    def test_original_pack_unaligned_waits_for_voucher(self) -> None:
        status, reason = adjudicate_recall_eligibility(
            SOURCE_ORIGINAL_PACK, False, True
        )
        self.assertEqual(status, STATUS_HELD)
        self.assertEqual(reason, "ORIGINAL_PACK_VOUCHER_PENDING")


class TestConsumptionFeedbackService(unittest.TestCase):
    """覆盖推荐顺位固化、耗用裁决、更正保护、版本演进与批次钉选。"""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.vault = SterileVault(Path(self._tmp.name) / "feedback.sqlite3")
        self.enforcer = LicenseBanEnforcer(self.vault)
        self.ban_snapshot = self.enforcer.publish_ban_snapshot([])
        self.service = ConsumptionFeedbackService(
            self.vault, baseline_cases=BASELINE_CASES, ips_gamma=0.85
        )
        self.order = _make_order()
        self.plan = _make_plan(self.order, self.ban_snapshot.snapshot_hash, ("008412", "008415", "008420"))
        self.snapshot = self.service.record_recommendation_snapshot(
            self.order, self.plan, batch_id="BATCH-T1"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _report(
        self,
        sku: str,
        event_id: str,
        *,
        source: str = SOURCE_ORIGINAL_PACK,
        aligned: bool = True,
        used: bool = True,
        expected_revision: int | None = None,
        event_type: str = "REPORT",
        confirm: bool = True,
    ):
        return self.service.report_consumption(
            ConsumptionEvent(
                event_id=event_id,
                order_id=self.order.order_id,
                sku_code=sku,
                event_type=event_type,
                source_type=source,
                voucher_aligned=aligned,
                used=used,
                expected_revision=expected_revision,
            ),
            confirm_order=confirm,
        )

    def test_seed_version_contains_baseline_and_engine_rebuilds_from_it(self) -> None:
        version = self.service.latest_version()
        self.assertEqual(version.version_no, 0)
        self.assertEqual(version.case_count, 1)
        engine = self.service.build_recall_engine(0)
        self.assertEqual(tuple(item.case_id for item in engine.cases), ("CASE-B1",))

    def test_recommendation_snapshot_is_immutable_and_records_ranking(self) -> None:
        self.assertEqual(self.snapshot.displayed_skus, ("008412", "008415", "008420"))
        self.assertEqual(self.snapshot.display_ranks, {"008412": 1, "008415": 2, "008420": 3})
        # 同一申请单重复进入只回放原快照，不覆盖
        again = self.service.record_recommendation_snapshot(
            self.order, self.plan, batch_id="BATCH-OTHER"
        )
        self.assertEqual(again.batch_id, "BATCH-T1")

    def test_report_without_recommendation_snapshot_rejected(self) -> None:
        with self.assertRaises(RecommendationSnapshotMissingError):
            self.service.report_consumption(
                ConsumptionEvent(
                    event_id="X1",
                    order_id="004999",
                    sku_code="008412",
                    voucher_aligned=True,
                )
            )

    def test_aligned_original_pack_admitted_and_creates_history_version(self) -> None:
        before = self.service.latest_version().version_no
        result = self._report("008412", "EVT-1")
        self.assertEqual(result.decision, STATUS_ADMITTED)
        self.assertTrue(result.is_recommendation_hit)
        self.assertEqual(result.history_version_after, before + 1)

        version = self.service.get_version(result.history_version_after)
        self.assertEqual(version.case_count, 2)
        feedback_case = next(case for case in version.cases if case["case_id"] == "FB-004301")
        self.assertEqual(feedback_case["used_in_or"], ["008412"])
        self.assertEqual(feedback_case["display_ranks"]["008412"], 1)

    def test_add_on_unaligned_displayed_admitted_provisionally_and_counts_as_hit(self) -> None:
        result = self._report(
            "008415", "EVT-2", source=SOURCE_ADD_ON_REQUISITION, aligned=False
        )
        self.assertEqual(result.decision, STATUS_ADMITTED)
        self.assertEqual(result.decision_reason, "ADD_ON_DISPLAYED_PROVISIONAL")
        self.assertTrue(result.is_recommendation_hit)
        self.assertTrue(result.was_displayed)

    def test_add_on_unaligned_never_displayed_is_held_and_not_in_history(self) -> None:
        result = self._report(
            "009999", "EVT-3", source=SOURCE_ADD_ON_REQUISITION, aligned=False
        )
        self.assertEqual(result.decision, STATUS_HELD)
        self.assertFalse(result.is_recommendation_hit)
        # 挂起不产生新版本
        self.assertEqual(result.history_version_after, 0)
        version = self.service.get_version(0)
        self.assertEqual(version.case_count, 1)

        line = next(
            item
            for item in self.service.list_consumption_lines(self.order.order_id)
            if item.sku_code == "009999"
        )
        self.assertEqual(line.recall_status, STATUS_HELD)
        self.assertFalse(line.was_displayed)

    def test_voucher_alignment_admits_held_line_without_recommendation_hit(self) -> None:
        held = self._report(
            "009999", "EVT-4", source=SOURCE_ADD_ON_REQUISITION, aligned=False
        )
        self.assertEqual(held.decision, STATUS_HELD)
        aligned = self.service.align_vouchers(self.order.order_id, ["009999"])
        self.assertEqual(len(aligned), 1)
        result = aligned[0]
        self.assertEqual(result.decision, STATUS_ADMITTED)
        self.assertFalse(result.was_displayed)
        self.assertFalse(result.is_recommendation_hit)
        self.assertGreater(result.history_version_after, 0)

        version = self.service.get_version(result.history_version_after)
        feedback_case = next(case for case in version.cases if case["case_id"] == "FB-004301")
        self.assertIn("009999", feedback_case["used_in_or"])
        # 未展示耗材使用合成位次，且永远不计推荐命中
        self.assertEqual(feedback_case["display_ranks"]["009999"], 12)
        metrics = self.service.feedback_metrics()
        self.assertEqual(metrics.admitted_non_displayed_lines, 1)
        self.assertEqual(metrics.recommendation_hits, 0)

    def test_original_pack_unaligned_held_until_voucher_aligned(self) -> None:
        held = self._report("008420", "EVT-5", aligned=False)
        self.assertEqual(held.decision, STATUS_HELD)
        self.assertEqual(held.decision_reason, "ORIGINAL_PACK_VOUCHER_PENDING")
        aligned = self.service.align_vouchers(self.order.order_id, ["008420"])[0]
        self.assertEqual(aligned.decision, STATUS_ADMITTED)
        self.assertTrue(aligned.is_recommendation_hit)

    def test_confirmed_order_blocks_late_report_on_existing_line_but_allows_new_line(self) -> None:
        first = self._report("008412", "EVT-6")
        self.assertEqual(first.new_revision, 1)
        # 迟到的旧耗用上报不能覆盖已确认记录
        with self.assertRaises(OrderConsumptionConfirmedError):
            self._report("008412", "EVT-7-LATE")
        # 全新耗材行（加领补报）仍可进入
        new_line = self._report(
            "008420", "EVT-8-NEW", source=SOURCE_ADD_ON_REQUISITION, aligned=True
        )
        self.assertEqual(new_line.decision, STATUS_ADMITTED)
        self.assertEqual(new_line.new_revision, 1)

    def test_correction_requires_expected_revision_and_rewrites_history(self) -> None:
        self._report("008412", "EVT-9", aligned=True)
        corrected = self._report(
            "008412",
            "EVT-10",
            event_type=EVENT_CORRECTION,
            aligned=True,
            expected_revision=1,
        )
        self.assertEqual(corrected.new_revision, 2)
        self.assertEqual(corrected.decision, STATUS_ADMITTED)

        # 旧修订仍保留审计
        revisions = self.service.list_consumption_lines(
            self.order.order_id, latest_only=False
        )
        sku_revs = [line.revision for line in revisions if line.sku_code == "008412"]
        self.assertEqual(sku_revs, [1, 2])

        with self.assertRaises(StaleRevisionConflict):
            self._report(
                "008412",
                "EVT-11-STALE",
                event_type=EVENT_CORRECTION,
                aligned=True,
                expected_revision=1,
            )
        with self.assertRaises(StaleRevisionConflict):
            self._report(
                "008412",
                "EVT-12-NO-REV",
                event_type=EVENT_CORRECTION,
                aligned=True,
            )

    def test_correction_to_unused_voids_line_and_removes_it_from_new_version(self) -> None:
        admitted = self._report("008415", "EVT-13", aligned=True)
        self.assertEqual(admitted.decision, STATUS_ADMITTED)
        version_with_use = self.service.get_version(admitted.history_version_after)
        self.assertIn(
            "008415",
            next(case for case in version_with_use.cases if case["case_id"] == "FB-004301")["used_in_or"],
        )
        voided = self._report(
            "008415",
            "EVT-14",
            event_type=EVENT_CORRECTION,
            aligned=True,
            used=False,
            expected_revision=1,
        )
        self.assertEqual(voided.decision, STATUS_VOIDED)
        version_after = self.service.get_version(voided.history_version_after)
        feedback_cases = [case for case in version_after.cases if case["case_id"] == "FB-004301"]
        self.assertEqual(feedback_cases, [])
        self.assertEqual(self.service.feedback_metrics().voided_lines, 1)

    def test_idempotent_event_replay_returns_first_decision_without_new_revision(self) -> None:
        first = self._report("008412", "EVT-DUP")
        replay = self._report("008412", "EVT-DUP")
        self.assertTrue(replay.idempotent_replay)
        self.assertEqual(replay.new_revision, first.new_revision)
        self.assertEqual(replay.decision, first.decision)
        self.assertEqual(replay.history_version_after, first.history_version_after)

    def test_alignment_on_unknown_line_raises(self) -> None:
        with self.assertRaises(UnknownConsumptionLineError):
            self.service.align_vouchers(self.order.order_id, ["007777"])

    def test_repeated_alignment_is_noop_without_new_revision_or_version(self) -> None:
        held = self._report("008420", "EVT-NA1", aligned=False)
        self.assertEqual(held.decision, STATUS_HELD)
        first_align = self.service.align_vouchers(self.order.order_id, ["008420"])[0]
        version_after_first = first_align.history_version_after
        second_align = self.service.align_vouchers(self.order.order_id, ["008420"])[0]
        self.assertTrue(second_align.idempotent_replay)
        self.assertEqual(second_align.new_revision, first_align.new_revision)
        self.assertEqual(second_align.history_version_after, version_after_first)
        # 无操作不产生事件流水
        self.assertEqual(
            len(self.service.list_event_journal(self.order.order_id)),
            2,  # 初次 REPORT + 一次有效 ALIGNMENT
        )

    def test_alignment_does_not_readmit_a_voided_unused_line(self) -> None:
        # 未对齐挂起 -> 更正为未使用作废 -> 凭证补齐仍保持作废
        held = self._report("008420", "EVT-VU1", aligned=False)
        self.assertEqual(held.decision, STATUS_HELD)
        voided = self._report(
            "008420",
            "EVT-VU2",
            event_type=EVENT_CORRECTION,
            aligned=False,
            used=False,
            expected_revision=1,
        )
        self.assertEqual(voided.decision, STATUS_VOIDED)
        aligned = self.service.align_vouchers(self.order.order_id, ["008420"])[0]
        self.assertEqual(aligned.decision, STATUS_VOIDED)
        self.assertFalse(aligned.is_recommendation_hit)
        # 作废行不会因对齐触发新版本
        self.assertEqual(aligned.history_version_after, 0)
        latest = next(
            line
            for line in self.service.list_consumption_lines(self.order.order_id)
            if line.sku_code == "008420"
        )
        self.assertEqual(latest.recall_status, STATUS_VOIDED)
        self.assertTrue(latest.voucher_aligned)

    def test_versions_are_immutable_and_old_engine_still_rebuildable(self) -> None:
        r1 = self._report("008412", "EVT-V1")
        r2 = self._report("008415", "EVT-V2", aligned=True)
        v1 = self.service.get_version(r1.history_version_after)
        v2 = self.service.get_version(r2.history_version_after)
        self.assertEqual(v1.case_count, 2)
        self.assertEqual(v2.case_count, 2)
        # 旧版本内容不随后续写入改变
        self.assertEqual(
            v1.version_hash,
            self.service.get_version(r1.history_version_after).version_hash,
        )
        engine_v1 = self.service.build_recall_engine(r1.history_version_after)
        engine_latest = self.service.build_recall_engine()
        v1_feedback = next(
            case
            for case in self.service.get_version(r1.history_version_after).cases
            if case["case_id"] == "FB-004301"
        )
        latest_feedback = next(
            case
            for case in self.service.get_version(
                self.service.latest_version().version_no
            ).cases
            if case["case_id"] == "FB-004301"
        )
        # 旧版本只含首次准入的耗材，新版本追加了第二次准入，旧版本内容不被就地改写
        self.assertEqual(v1_feedback["used_in_or"], ["008412"])
        self.assertEqual(latest_feedback["used_in_or"], ["008412", "008415"])
        self.assertEqual(
            self.service.get_version(r1.history_version_after).version_hash,
            self.service.get_version(r1.history_version_after).version_hash,
        )
        self.assertEqual(engine_v1.cases[0].case_id, "CASE-B1")
        self.assertEqual(engine_latest.cases[0].case_id, "CASE-B1")

    def test_batch_pin_keeps_one_history_version_even_when_consumption_arrives_mid_batch(self) -> None:
        order_b = _make_order(order_id="004302")
        plan_b = _make_plan(order_b, self.ban_snapshot.snapshot_hash, ("008412", "008415"))

        pin = self.service.pin_batch("BATCH-CONCURRENT", order_ids=["004301", "004302"])
        self.assertEqual(pin.pinned_version_no, 0)

        # 批次进行中，另一路术后补报产生新版本
        self._report("008412", "EVT-MID", aligned=True)
        self.assertGreater(self.service.latest_version().version_no, 0)

        # 批次内后续单据仍钉在旧版本
        snap_b = self.service.record_recommendation_snapshot(
            order_b, plan_b, batch_id="BATCH-CONCURRENT"
        )
        self.assertEqual(snap_b.history_version_no, 0)
        pin_again = self.service.pin_batch("BATCH-CONCURRENT", order_ids=["004301", "004302"])
        self.assertEqual(pin_again.pinned_version_no, 0)

        # 下一批次自动看到新版本
        next_pin = self.service.pin_batch("BATCH-NEXT", order_ids=["004302"])
        self.assertGreater(next_pin.pinned_version_no, 0)

    def test_concurrent_reports_are_serialized_and_all_versions_persist(self) -> None:
        errors: list[Exception] = []

        def worker(sku: str, event_id: str) -> None:
            try:
                self._report(sku, event_id, aligned=True)
            except Exception as exc:  # pragma: no cover - 仅用于并发失败暴露
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(sku, f"EVT-CONC-{index}"))
            for index, sku in enumerate(("008412", "008415", "008420"))
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        metrics = self.service.feedback_metrics()
        self.assertEqual(metrics.admitted_lines, 3)
        # 三条准入对应三个新版本，版本链连续无缺口
        versions = self.service.list_versions()
        self.assertEqual([item.version_no for item in versions], [0, 1, 2, 3])

    def test_metrics_separate_hits_from_non_displayed_admissions(self) -> None:
        self._report("008412", "EVT-M1", aligned=True)  # 展示 + 命中
        self._report(
            "009999", "EVT-M2", source=SOURCE_ADD_ON_REQUISITION, aligned=False
        )  # 挂起
        self.service.align_vouchers(self.order.order_id, ["009999"])  # 准入但非命中
        metrics = self.service.feedback_metrics().to_dict()
        self.assertEqual(metrics["admitted_lines"], 2)
        self.assertEqual(metrics["held_lines"], 0)
        self.assertEqual(metrics["recommendation_hits"], 1)
        self.assertEqual(metrics["admitted_displayed_lines"], 1)
        self.assertEqual(metrics["admitted_non_displayed_lines"], 1)
        # 命中率分母只含“展示过且已准入”的行；未展示准入行不进入命中口径
        self.assertEqual(metrics["recommendation_hit_rate"], 1.0)
        self.assertEqual(metrics["confirmed_orders"], 1)


if __name__ == "__main__":
    unittest.main()
