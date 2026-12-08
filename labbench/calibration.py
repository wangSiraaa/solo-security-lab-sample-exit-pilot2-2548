from __future__ import annotations

from copy import deepcopy
from typing import Any

from .errors import AuthorizationDenied, InvalidStateError
from .store import JsonStore, canonical_digest, new_id, utc_now

# 受保护的刻度组：设备员申请里若未显式列出某组，就不具备该组的写入权限。
PROTECTED_SCALE_GROUPS: tuple[str, ...] = ("rotary-current", "insulation-threshold")

# 机器版型 -> 该版型允许的接口代际。旧版型只能装 legacy 接口配置。
MACHINE_INTERFACE_MATRIX: dict[str, frozenset[str]] = {
    "shared-bench-v1": frozenset({"legacy", "v2"}),
    "backup-bench-v1": frozenset({"legacy", "v2"}),
    "legacy-bench-v0": frozenset({"legacy"}),
}


class DeviceOfficer:
    """设备员档案：岗位权限按受保护刻度组逐项授予，姓名不参与授权。"""

    def __init__(
        self,
        officer_id: str,
        *,
        station: str,
        permitted_scale_groups: set[str] | frozenset[str],
        active: bool = True,
    ):
        self.officer_id = officer_id
        self.station = station
        self.permitted_scale_groups = frozenset(permitted_scale_groups)
        self.active = active

    def can_write_scales(self, scale_groups: Any) -> bool:
        if not self.active:
            return False
        if not isinstance(scale_groups, (list, tuple, set, frozenset)) or not scale_groups:
            return False
        return frozenset(scale_groups) <= self.permitted_scale_groups

    def as_record(self) -> dict[str, Any]:
        return {
            "officer_id": self.officer_id,
            "station": self.station,
            "permitted_scale_groups": sorted(self.permitted_scale_groups),
            "active": self.active,
        }


class CalibrationConfig:
    """一份校准配置及其合规约束。"""

    def __init__(
        self,
        config_id: str,
        *,
        machine_model: str,
        interface: str,
        scale_groups: list[str],
        scale_upper_limit: float,
        tier: str,
        approved: bool = True,
    ):
        if machine_model not in MACHINE_INTERFACE_MATRIX:
            raise InvalidStateError(f"未知机器版型：{machine_model}")
        if interface not in MACHINE_INTERFACE_MATRIX[machine_model]:
            raise InvalidStateError(
                f"接口 {interface} 与机器版型 {machine_model} 不兼容"
            )
        unknown_groups = sorted(set(scale_groups) - set(PROTECTED_SCALE_GROUPS))
        if unknown_groups:
            raise InvalidStateError(f"未知受保护刻度组：{unknown_groups}")
        if not scale_groups:
            raise InvalidStateError("校准配置必须至少覆盖一个受保护刻度组")
        self.config_id = config_id
        self.machine_model = machine_model
        self.interface = interface
        self.scale_groups = sorted(scale_groups)
        self.scale_upper_limit = float(scale_upper_limit)
        self.tier = tier
        self.approved = approved

    def compatible_with(self, machine_model: str) -> bool:
        if self.machine_model != machine_model:
            return False
        return self.interface in MACHINE_INTERFACE_MATRIX.get(machine_model, frozenset())

    def as_record(self) -> dict[str, Any]:
        return {
            "config_id": self.config_id,
            "machine_model": self.machine_model,
            "interface": self.interface,
            "scale_groups": list(self.scale_groups),
            "scale_upper_limit": self.scale_upper_limit,
            "tier": self.tier,
            "approved": self.approved,
            "digest": canonical_digest(
                {
                    "machine_model": self.machine_model,
                    "interface": self.interface,
                    "scale_groups": self.scale_groups,
                    "scale_upper_limit": self.scale_upper_limit,
                    "tier": self.tier,
                }
            ),
        }


class CalibrationManager:
    """设备员侧的校准配置装机状态机，独立于学员样件存储。"""

    def __init__(self, path: str | Path):
        self.store = JsonStore(
            path,
            {
                "officers": {},
                "configs": {},
                "shifts": {},
                "install_orders": {},
                "denials": [],
            },
        )

    # ---------- 档案 ----------

    def register_officer(self, officer: DeviceOfficer) -> dict[str, Any]:
        def op(data: dict[str, Any]) -> dict[str, Any]:
            data["officers"][officer.officer_id] = officer.as_record()
            return deepcopy(data["officers"][officer.officer_id])

        return self.store.update(op)

    def register_config(self, config: CalibrationConfig) -> dict[str, Any]:
        def op(data: dict[str, Any]) -> dict[str, Any]:
            data["configs"][config.config_id] = config.as_record()
            return deepcopy(data["configs"][config.config_id])

        return self.store.update(op)

    # ---------- 当班窗口与核验材料 ----------

    def begin_shift(self, shift_id: str, bench_ids: list[str]) -> dict[str, Any]:
        """开班：每台实验台各发一套互不相同的值班核验材料，且只留一个写入窗口。"""
        if not bench_ids or len(set(bench_ids)) != len(bench_ids):
            raise InvalidStateError("开班必须指定互不重复的实验台列表")

        def op(data: dict[str, Any]) -> dict[str, Any]:
            existing = data["shifts"].get(shift_id)
            if existing:
                raise InvalidStateError("当班班次已开班，不能重复发证")
            materials = {
                bench_id: {
                    "verification_material_id": new_id("shiftmat"),
                    "write_window": {
                        "status": "open",
                        "opened_at": utc_now(),
                        "consumed_by_order": None,
                        "closed_at": None,
                    },
                }
                for bench_id in bench_ids
            }
            material_ids = [m["verification_material_id"] for m in materials.values()]
            if len(set(material_ids)) != len(material_ids):
                raise InvalidStateError("值班核验材料不得跨台共用")
            shift = {
                "shift_id": shift_id,
                "started_at": utc_now(),
                "active": True,
                "benches": materials,
            }
            data["shifts"][shift_id] = shift
            return deepcopy(shift)

        return self.store.update(op)

    def close_shared_verification(self, shift_id: str) -> None:
        """关闭共有校验口：关闭后该班次任何台都不能再装机。"""

        def op(data: dict[str, Any]) -> None:
            shift = data["shifts"].get(shift_id)
            if not shift:
                raise InvalidStateError("班次不存在")
            for bench in shift["benches"].values():
                if bench["write_window"]["status"] == "open":
                    bench["write_window"]["status"] = "closed"
                    bench["write_window"]["closed_at"] = utc_now()
            shift["active"] = False

        self.store.update(op)

    def verification_material(self, shift_id: str, bench_id: str) -> str | None:
        shift = self.store.read()["shifts"].get(shift_id)
        if not shift:
            return None
        bench = shift["benches"].get(bench_id)
        return bench["verification_material_id"] if bench else None

    # ---------- 工件交接状态 ----------

    @staticmethod
    def _workpiece_receipt(bench_state: dict[str, Any], workpiece_id: str) -> dict[str, Any] | None:
        for receipt in bench_state.get("handoff_receipts", {}).values():
            if receipt.get("operation_id") == workpiece_id:
                return receipt
        return None

    def workpiece_settled(
        self, bench_state: dict[str, Any], workpiece_id: str | None
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        """工件交接是否确实结清。

        结清口径：回单到达 accepted / superseded / abandoned 等终态；
        unsettled 表示仍在实际交接，禁止据此装机。
        """
        if not workpiece_id:
            return True, None, None
        receipt = self._workpiece_receipt(bench_state, workpiece_id)
        if receipt is None:
            # 没有对应交席记录视为没有待交工件；调用方负责保证工件号真实。
            return True, None, None
        if receipt.get("status") == "unsettled":
            return False, "工件仍在实际交接，未结交席回单未结清", receipt
        return True, None, receipt

    # ---------- 装机 ----------

    def _record_denial(
        self, *, shift_id: str, bench_id: str, officer_id: str,
        config_id: str | None, reason_code: str,
    ) -> None:
        # 独立事务写拒绝记录：校验失败的装机事务会整体回滚，拒绝留痕必须单独提交，
        # 且不改变窗口、配置和学员样件。
        record = {
            "at": utc_now(),
            "shift_id": shift_id,
            "bench_id": bench_id,
            "officer_id": officer_id,
            "config_id": config_id,
            "reason_code": reason_code,
        }

        def op(data: dict[str, Any]) -> None:
            data["denials"].append(record)

        self.store.update(op)

    def install_calibration(
        self,
        *,
        shift_id: str,
        bench_id: str,
        machine_model: str,
        officer_id: str,
        config_id: str,
        bench_state: dict[str, Any],
        workpiece_id: str | None = None,
    ) -> dict[str, Any]:
        """合规才实际写入；任一校验不通过只留拒绝记录，不消耗写入窗口。"""
        order_id = new_id("install")

        def txn(data: dict[str, Any]) -> tuple[str, Any]:
            officer = data["officers"].get(officer_id)
            config = data["configs"].get(config_id)
            shift = data["shifts"].get(shift_id)
            bench = shift["benches"].get(bench_id) if shift else None

            reason: str | None = None
            settle_message: str | None = None
            if not shift or not shift.get("active"):
                reason = "shift_not_active"
            elif not bench:
                reason = "bench_not_in_shift"
            elif bench["write_window"]["status"] != "open":
                reason = "write_window_unavailable"
            elif not officer or not officer.get("active"):
                reason = "officer_not_on_duty"
            elif not config or not config.get("approved"):
                reason = "config_not_approved"
            elif config["machine_model"] != machine_model:
                reason = "machine_model_mismatch"
            elif config["interface"] not in MACHINE_INTERFACE_MATRIX.get(machine_model, frozenset()):
                reason = "interface_incompatible"
            elif not frozenset(config["scale_groups"]) <= frozenset(
                officer["permitted_scale_groups"]
            ):
                reason = "protected_scale_group_not_permitted"
            else:
                settled, settle_reason, _ = self.workpiece_settled(bench_state, workpiece_id)
                if not settled:
                    reason = "workpiece_handoff_unsettled"
                    settle_message = settle_reason

            if reason is not None:
                return ("denied", (reason, settle_message))

            # 全部合规：先备份原件，再写入新配置，并消耗本台当班唯一写入窗口。
            # 原件备份以该台历史装机单为准（班次窗口记录会随开班重建）。
            prior_orders = [
                old
                for old in data["install_orders"].values()
                if old["bench_id"] == bench_id and old["status"] == "committed"
            ]
            previous_config = None
            if prior_orders:
                latest_prior = max(prior_orders, key=lambda old: old["installed_at"])
                previous_config = deepcopy(latest_prior["installed_config"])

            order = {
                "order_id": order_id,
                "shift_id": shift_id,
                "bench_id": bench_id,
                "machine_model": machine_model,
                "officer_id": officer_id,
                "config_id": config_id,
                "workpiece_id": workpiece_id,
                "verification_material_id": bench["verification_material_id"],
                "installed_config": deepcopy(config),
                "previous_config_backup": previous_config,
                "installed_at": utc_now(),
                "status": "committed",
            }
            data["install_orders"][order_id] = order
            bench["write_window"]["status"] = "consumed"
            bench["write_window"]["consumed_by_order"] = order_id
            bench["write_window"]["closed_at"] = utc_now()
            return ("committed", deepcopy(order))

        outcome, payload = self.store.update(txn)
        if outcome == "denied":
            reason_code, settle_message = payload
            self._record_denial(
                shift_id=shift_id,
                bench_id=bench_id,
                officer_id=officer_id,
                config_id=config_id,
                reason_code=reason_code,
            )
            raise AuthorizationDenied(
                settle_message or f"校准装机被拒绝：{reason_code}"
            )
        return payload

    # ---------- 读回 ----------

    def read_install_order(self, order_id: str) -> dict[str, Any]:
        """原件备份与触发生效的依据都必须能按装机单号读回。"""
        order = self.store.read()["install_orders"].get(order_id)
        if not order:
            raise InvalidStateError(f"装机单号不存在：{order_id}")
        return deepcopy(order)

    def active_config(self, bench_id: str) -> dict[str, Any] | None:
        """返回该台最近一次成功装机的配置；从未装机则为 None（走基线读数）。"""
        orders = [
            order
            for order in self.store.read()["install_orders"].values()
            if order["bench_id"] == bench_id and order["status"] == "committed"
        ]
        if not orders:
            return None
        latest = max(orders, key=lambda order: order["installed_at"])
        return deepcopy(latest["installed_config"])

    def active_order_id(self, bench_id: str) -> str | None:
        orders = [
            order
            for order in self.store.read()["install_orders"].values()
            if order["bench_id"] == bench_id and order["status"] == "committed"
        ]
        if not orders:
            return None
        return max(orders, key=lambda order: order["installed_at"])["order_id"]

    def denials(self) -> list[dict[str, Any]]:
        return deepcopy(self.store.read()["denials"])
