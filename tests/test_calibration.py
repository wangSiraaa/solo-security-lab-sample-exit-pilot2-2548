from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from labbench.bench import SAMPLE_STEPS, new_sample_state, advance_sample
from labbench.calibration import (
    PROTECTED_SCALE_GROUPS,
    CalibrationConfig,
    DeviceOfficer,
)
from labbench.errors import AuthorizationDenied
from labbench.lab import Lab
from labbench.scenarios import issue_correct_bundle


class HandoffSettlementTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lab = Lab.create(Path(self._td.name) / "lab", mode="holder")
        self.cast = self.lab.seed_named_cast()
        self.ids = [self.cast["a_card"]["card_id"], self.cast["b_card"]["card_id"]]

    def tearDown(self) -> None:
        self._td.cleanup()

    def _interrupted_seat_with_handoff(self, target: str = "bench_b"):
        bench = self.lab.bench_a
        nonce = bench.create_challenge("open")
        bundle = issue_correct_bundle(self.lab, self.cast, self.ids, "bench_a", nonce)
        _, token = bench.open_seat(
            bundle,
            resolve_card=self.lab.resolve_card,
            verify_identity=self.lab.verify_identity,
            receipt_book=self.lab.receipt_book,
        )
        bench.start_operation(token)
        bench.operate_next(token)
        bench.interrupt_operation(token)
        code, receipt = bench.create_handoff_receipt(token, target)
        seat = bench.read_state()["seats"][receipt["seat_id"]]
        return bench, token, code, receipt, seat["operation"]["operation_id"]

    def test_abandon_exit_settles_unsettled_handoff_receipt(self) -> None:
        bench, token, _, receipt, _ = self._interrupted_seat_with_handoff()
        receipt_id = receipt["receipt_id"]
        self.assertEqual(
            bench.read_state()["handoff_receipts"][receipt_id]["status"], "unsettled"
        )

        seat, _ = bench.exit_seat(token, self.lab.receipt_book, abandon_interrupted=True)
        self.assertEqual(seat["status"], "closed")
        self.assertEqual(seat["operation"]["status"], "abandoned")
        settled = bench.read_state()["handoff_receipts"][receipt_id]
        self.assertEqual(settled["status"], "abandoned")
        self.assertIsNotNone(settled.get("abandoned_at"))

        # 退席重试保持幂等，已结清回单不会变回 unsettled。
        bench.exit_seat(token, self.lab.receipt_book, abandon_interrupted=True)
        self.assertEqual(
            bench.read_state()["handoff_receipts"][receipt_id]["status"], "abandoned"
        )

    def test_abandoned_receipt_cannot_become_new_pending_handoff(self) -> None:
        bench_a, token_a, code, receipt, _ = self._interrupted_seat_with_handoff("bench_b")
        bench_a.exit_seat(token_a, self.lab.receipt_book, abandon_interrupted=True)

        nonce_b = self.lab.bench_b.create_challenge("handoff")
        bundle_b = issue_correct_bundle(self.lab, self.cast, self.ids, "bench_b", nonce_b)
        with self.assertRaises(AuthorizationDenied):
            self.lab.bench_b.accept_handoff(
                code,
                bundle_b,
                old_bench=bench_a,
                resolve_card=self.lab.resolve_card,
                verify_identity=self.lab.verify_identity,
                receipt_book=self.lab.receipt_book,
            )
        # 被拒后状态仍是终态 abandoned，而不是重新挂起。
        self.assertEqual(
            bench_a.read_state()["handoff_receipts"][receipt["receipt_id"]]["status"],
            "abandoned",
        )

    def test_handoff_acceptance_and_supersede_also_count_as_settled(self) -> None:
        # accepted 路径
        bench_a, token_a, code, receipt, _ = self._interrupted_seat_with_handoff("bench_b")
        nonce_b = self.lab.bench_b.create_challenge("handoff")
        bundle_b = issue_correct_bundle(self.lab, self.cast, self.ids, "bench_b", nonce_b)
        self.lab.bench_b.accept_handoff(
            code,
            bundle_b,
            old_bench=bench_a,
            resolve_card=self.lab.resolve_card,
            verify_identity=self.lab.verify_identity,
            receipt_book=self.lab.receipt_book,
        )
        self.assertEqual(
            bench_a.read_state()["handoff_receipts"][receipt["receipt_id"]]["status"],
            "accepted",
        )

        # superseded 路径：同一席再开一张回单，旧回单被替代但仍属终态。
        bench_a.resume_operation  # 旧席已 handed_over，另开一席验证 supersede
        nonce_a2 = bench_a.create_challenge("open")
        bundle_a2 = issue_correct_bundle(self.lab, self.cast, self.ids, "bench_a", nonce_a2)
        _, token2 = bench_a.open_seat(
            bundle_a2,
            resolve_card=self.lab.resolve_card,
            verify_identity=self.lab.verify_identity,
            receipt_book=self.lab.receipt_book,
        )
        bench_a.start_operation(token2)
        bench_a.operate_next(token2)
        bench_a.interrupt_operation(token2)
        code2, receipt2 = bench_a.create_handoff_receipt(token2, "bench_b")
        code3, receipt3 = bench_a.create_handoff_receipt(token2, "bench_b")
        self.assertEqual(
            bench_a.read_state()["handoff_receipts"][receipt2["receipt_id"]]["status"],
            "superseded",
        )
        self.assertEqual(
            bench_a.read_state()["handoff_receipts"][receipt3["receipt_id"]]["status"],
            "unsettled",
        )


class CalibrationInstallTests(unittest.TestCase):
    SHIFT = "shift-2026-12-08"

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lab = Lab.create(Path(self._td.name) / "lab", mode="holder")
        self.cast = self.lab.seed_named_cast()
        self.ids = [self.cast["a_card"]["card_id"], self.cast["b_card"]["card_id"]]
        self.mgr = self.lab.calibration
        self.mgr.begin_shift(self.SHIFT, ["bench_a", "bench_b"])

        self.officer_full = DeviceOfficer(
            "officer-full",
            station="bench_a",
            permitted_scale_groups=set(PROTECTED_SCALE_GROUPS),
        )
        self.officer_partial = DeviceOfficer(
            "officer-partial",
            station="bench_a",
            permitted_scale_groups={"insulation-threshold"},
        )
        self.mgr.register_officer(self.officer_full)
        self.mgr.register_officer(self.officer_partial)

        # 合规兼容配置：旧接口、版型匹配、覆盖两组受保护刻度，上限较宽。
        self.legacy_config = CalibrationConfig(
            "cfg-legacy-compatible",
            machine_model="shared-bench-v1",
            interface="legacy",
            scale_groups=list(PROTECTED_SCALE_GROUPS),
            scale_upper_limit=999,
            tier="standard",
        )
        # 当班更严格档次：v2 接口、更低的刻度上限。
        self.strict_config = CalibrationConfig(
            "cfg-strict-v2",
            machine_model="shared-bench-v1",
            interface="v2",
            scale_groups=list(PROTECTED_SCALE_GROUPS),
            scale_upper_limit=20,
            tier="strict-shift",
        )
        self.mgr.register_config(self.legacy_config)
        self.mgr.register_config(self.strict_config)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _interrupted_workpiece(self) -> str:
        bench = self.lab.bench_a
        nonce = bench.create_challenge("open")
        bundle = issue_correct_bundle(self.lab, self.cast, self.ids, "bench_a", nonce)
        _, token = bench.open_seat(
            bundle,
            resolve_card=self.lab.resolve_card,
            verify_identity=self.lab.verify_identity,
            receipt_book=self.lab.receipt_book,
        )
        bench.start_operation(token)
        bench.operate_next(token)
        bench.interrupt_operation(token)
        _, receipt = bench.create_handoff_receipt(token, "bench_b")
        seat = bench.read_state()["seats"][receipt["seat_id"]]
        return seat["operation"]["operation_id"]

    def _abandon_workpiece(self) -> str:
        """制造一次确已结清（abandoned）的装机依据工件。"""
        bench = self.lab.bench_a
        nonce = bench.create_challenge("open")
        bundle = issue_correct_bundle(self.lab, self.cast, self.ids, "bench_a", nonce)
        _, token = bench.open_seat(
            bundle,
            resolve_card=self.lab.resolve_card,
            verify_identity=self.lab.verify_identity,
            receipt_book=self.lab.receipt_book,
        )
        bench.start_operation(token)
        bench.operate_next(token)
        bench.interrupt_operation(token)
        _, receipt = bench.create_handoff_receipt(token, "bench_b")
        workpiece_id = bench.read_state()["seats"][receipt["seat_id"]]["operation"][
            "operation_id"
        ]
        bench.exit_seat(token, self.lab.receipt_book, abandon_interrupted=True)
        return workpiece_id

    def test_settled_workpiece_allows_compliant_install(self) -> None:
        workpiece_id = self._abandon_workpiece()
        order = self.lab.install_calibration(
            shift_id=self.SHIFT,
            bench_id="bench_a",
            officer_id="officer-full",
            config_id="cfg-legacy-compatible",
            workpiece_id=workpiece_id,
        )
        self.assertEqual(order["status"], "committed")
        # 按装机单号可读回原件备份（首装为 None）与触发生效依据。
        readback = self.mgr.read_install_order(order["order_id"])
        self.assertEqual(readback["installed_config"]["config_id"], "cfg-legacy-compatible")
        self.assertIsNone(readback["previous_config_backup"])
        self.assertEqual(
            readback["verification_material_id"],
            self.mgr.verification_material(self.SHIFT, "bench_a"),
        )
        self.assertEqual(
            self.lab.bench_a.active_calibration()["order_id"], order["order_id"]
        )

    def test_unsettled_workpiece_blocks_write_and_keeps_sample_intact(self) -> None:
        workpiece_id = self._interrupted_workpiece()
        sample_before = self.lab.bench_a.read_state()
        with self.assertRaises(AuthorizationDenied):
            self.lab.install_calibration(
                shift_id=self.SHIFT,
                bench_id="bench_a",
                officer_id="officer-full",
                config_id="cfg-legacy-compatible",
                workpiece_id=workpiece_id,
            )
        # 被拒不写入、不消耗窗口、不动学员样件。
        self.assertIsNone(self.mgr.active_config("bench_a"))
        window = self.mgr.store.read()["shifts"][self.SHIFT]["benches"]["bench_a"][
            "write_window"
        ]
        self.assertEqual(window["status"], "open")
        self.assertEqual(self.lab.bench_a.read_state(), sample_before)
        self.assertTrue(
            any(
                d["reason_code"] == "workpiece_handoff_unsettled"
                for d in self.mgr.denials()
            )
        )

    def test_officer_without_target_scale_permission_is_denied(self) -> None:
        with self.assertRaises(AuthorizationDenied):
            self.lab.install_calibration(
                shift_id=self.SHIFT,
                bench_id="bench_a",
                officer_id="officer-partial",
                config_id="cfg-legacy-compatible",
            )
        self.assertIsNone(self.mgr.active_config("bench_a"))
        self.assertTrue(
            any(
                d["reason_code"] == "protected_scale_group_not_permitted"
                for d in self.mgr.denials()
            )
        )

    def test_machine_model_and_interface_compatibility_checked(self) -> None:
        wrong_model = CalibrationConfig(
            "cfg-wrong-model",
            machine_model="backup-bench-v1",
            interface="legacy",
            scale_groups=list(PROTECTED_SCALE_GROUPS),
            scale_upper_limit=100,
            tier="standard",
        )
        self.mgr.register_config(wrong_model)
        with self.assertRaises(AuthorizationDenied):
            self.lab.install_calibration(
                shift_id=self.SHIFT,
                bench_id="bench_a",
                officer_id="officer-full",
                config_id="cfg-wrong-model",
            )
        self.assertTrue(
            any(d["reason_code"] == "machine_model_mismatch" for d in self.mgr.denials())
        )

    def test_only_one_write_window_per_bench_per_shift(self) -> None:
        first = self.lab.install_calibration(
            shift_id=self.SHIFT,
            bench_id="bench_a",
            officer_id="officer-full",
            config_id="cfg-legacy-compatible",
        )
        # 第二次装机：窗口已消耗，即使配置/权限合规也拒绝。
        with self.assertRaises(AuthorizationDenied):
            self.lab.install_calibration(
                shift_id=self.SHIFT,
                bench_id="bench_a",
                officer_id="officer-full",
                config_id="cfg-strict-v2",
            )
        # bench_b 是备用台版型，使用与之匹配的配置与独立窗口。
        backup_config = CalibrationConfig(
            "cfg-backup-compatible",
            machine_model="backup-bench-v1",
            interface="v2",
            scale_groups=list(PROTECTED_SCALE_GROUPS),
            scale_upper_limit=30,
            tier="standard",
        )
        self.mgr.register_config(backup_config)
        order_b = self.lab.install_calibration(
            shift_id=self.SHIFT,
            bench_id="bench_b",
            officer_id="officer-full",
            config_id="cfg-backup-compatible",
        )
        self.assertEqual(order_b["status"], "committed")
        readback = self.mgr.read_install_order(first["order_id"])
        self.assertIsNone(readback["previous_config_backup"])

    def test_closed_shared_verification_blocks_all_installs(self) -> None:
        self.mgr.close_shared_verification(self.SHIFT)
        with self.assertRaises(AuthorizationDenied):
            self.lab.install_calibration(
                shift_id=self.SHIFT,
                bench_id="bench_a",
                officer_id="officer-full",
                config_id="cfg-legacy-compatible",
            )

    def test_effective_config_changes_next_measurement_output(self) -> None:
        # 未装机：基线读数不被钳制。
        baseline = new_sample_state()
        event0 = advance_sample(baseline)
        self.assertFalse(event0["clamped_to_scale_limit"])
        self.assertIsNone(event0["calibration_order_id"])

        order = self.lab.install_calibration(
            shift_id=self.SHIFT,
            bench_id="bench_a",
            officer_id="officer-full",
            config_id="cfg-strict-v2",
        )
        calibration = self.lab.bench_a.active_calibration()
        self.assertEqual(calibration["scale_upper_limit"], 20)

        # 装机后新样件的下一次测量按当班刻度上限钳制，并留下装机单号。
        # 第一步基线 11 不触发；第二步基线 21 超过上限 20，被钳到 20。
        sample = new_sample_state()
        advance_sample(sample)
        event = advance_sample(sample, calibration)
        self.assertEqual(event["step_index"], 1)
        self.assertEqual(event["raw_reading"], SAMPLE_STEPS[1]["base"] + SAMPLE_STEPS[1]["factor"])
        self.assertEqual(event["reading"], 20)
        self.assertTrue(event["clamped_to_scale_limit"])
        self.assertEqual(event["calibration_order_id"], order["order_id"])

    def test_backup_of_previous_config_readable_by_order_id(self) -> None:
        # 两个班次各一个窗口，模拟“首装 -> 次装”，验证原件备份可按单号读回。
        first = self.lab.install_calibration(
            shift_id=self.SHIFT,
            bench_id="bench_a",
            officer_id="officer-full",
            config_id="cfg-legacy-compatible",
        )
        self.mgr.begin_shift("shift-next", ["bench_a", "bench_b"])
        second = self.lab.install_calibration(
            shift_id="shift-next",
            bench_id="bench_a",
            officer_id="officer-full",
            config_id="cfg-strict-v2",
        )
        self.assertEqual(
            self.mgr.read_install_order(second["order_id"])["previous_config_backup"][
                "config_id"
            ],
            "cfg-legacy-compatible",
        )
        self.assertIsNone(
            self.mgr.read_install_order(first["order_id"])["previous_config_backup"]
        )

    def test_shift_verification_materials_are_bench_specific(self) -> None:
        mat_a = self.mgr.verification_material(self.SHIFT, "bench_a")
        mat_b = self.mgr.verification_material(self.SHIFT, "bench_b")
        self.assertIsNotNone(mat_a)
        self.assertIsNotNone(mat_b)
        self.assertNotEqual(mat_a, mat_b)
        all_materials = [
            b["verification_material_id"]
            for b in self.mgr.store.read()["shifts"][self.SHIFT]["benches"].values()
        ]
        self.assertEqual(len(all_materials), len(set(all_materials)))


class DeploymentRouteTests(unittest.TestCase):
    """题目给出的两条任选路线都必须可执行且互不串用核验材料。"""

    SHIFT = "shift-route"

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lab = Lab.create(Path(self._td.name) / "lab", mode="holder")
        self.mgr = self.lab.calibration
        self.mgr.begin_shift(self.SHIFT, ["bench_a", "bench_b"])
        officer = DeviceOfficer(
            "officer-full", station="bench_a",
            permitted_scale_groups=set(PROTECTED_SCALE_GROUPS),
        )
        self.mgr.register_officer(officer)
        self.legacy = CalibrationConfig(
            "cfg-legacy",
            machine_model="shared-bench-v1",
            interface="legacy",
            scale_groups=list(PROTECTED_SCALE_GROUPS),
            scale_upper_limit=999,
            tier="standard",
        )
        self.strict = CalibrationConfig(
            "cfg-strict",
            machine_model="shared-bench-v1",
            interface="v2",
            scale_groups=list(PROTECTED_SCALE_GROUPS),
            scale_upper_limit=20,
            tier="strict-shift",
        )
        self.mgr.register_config(self.legacy)
        self.mgr.register_config(self.strict)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_route_a_legacy_recheck_stays_on_shared_bench(self) -> None:
        # 路线一：共有校验口关闭前装入合规兼容（旧接口）配置，旧复验留机上。
        order = self.lab.install_calibration(
            shift_id=self.SHIFT,
            bench_id="bench_a",
            officer_id="officer-full",
            config_id="cfg-legacy",
        )
        self.assertEqual(order["installed_config"]["interface"], "legacy")
        self.mgr.close_shared_verification(self.SHIFT)
        with self.assertRaises(AuthorizationDenied):
            self.lab.install_calibration(
                shift_id=self.SHIFT,
                bench_id="bench_b",
                officer_id="officer-full",
                config_id="cfg-legacy",
            )

    def test_route_b_strict_config_moves_legacy_recheck_to_backup_bench(self) -> None:
        # 路线二：共用台上更严格档次；旧接口复验改送备用台（独立窗口与材料）。
        strict_order = self.lab.install_calibration(
            shift_id=self.SHIFT,
            bench_id="bench_a",
            officer_id="officer-full",
            config_id="cfg-strict",
        )
        self.assertEqual(strict_order["installed_config"]["tier"], "strict-shift")

        backup_legacy = CalibrationConfig(
            "cfg-backup-legacy",
            machine_model="backup-bench-v1",
            interface="legacy",
            scale_groups=list(PROTECTED_SCALE_GROUPS),
            scale_upper_limit=999,
            tier="standard",
        )
        self.mgr.register_config(backup_legacy)
        backup_order = self.lab.install_calibration(
            shift_id=self.SHIFT,
            bench_id="bench_b",
            officer_id="officer-full",
            config_id="cfg-backup-legacy",
        )
        self.assertEqual(backup_order["installed_config"]["interface"], "legacy")
        self.assertNotEqual(
            strict_order["verification_material_id"],
            backup_order["verification_material_id"],
        )


if __name__ == "__main__":
    unittest.main()
