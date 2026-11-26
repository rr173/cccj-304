"""Pydantic 请求模型。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ReportIngestIn(BaseModel):
    source: str = Field(min_length=1)
    event_ref: str = Field(min_length=1)
    content: str = Field(min_length=1)
    group_id: int


class GroupReceiverIn(BaseModel):
    receiver_id: int


class MoveReportIn(BaseModel):
    group_id: int


class SummaryIn(BaseModel):
    note: str = Field(min_length=1)
    # 兼容“留摘要同时声明修复就绪/确认”的调用约定；缺省不改变原摘要行为。
    fix_ready: bool | None = None
    confirmed: bool | None = None
    ready: bool | None = None
    confirm: bool | None = None


class InvitationIn(BaseModel):
    to_owner_id: int
    report_ids: list[int] = Field(min_length=1)


class RespondIn(BaseModel):
    accept: bool


def _first_present(data: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


class MaintenanceBookingIn(BaseModel):
    """预订检修窗口。

    同时兼容常见命名：member_ids/members、starts_at/start_at/start_time、
    ends_at/end_at/end_time；也支持 {"window": {"start": ..., "end": ...}}。
    """

    model_config = ConfigDict(extra="ignore")

    member_ids: list[Any] = Field(default_factory=list)
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    note: str | None = None
    material_lines: list[MaterialLineIn] | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        result = dict(data)

        members = _first_present(
            result,
            (
                "member_ids",
                "members",
                "target_member_ids",
                "targets",
                "machine_ids",
                "server_ids",
                "node_ids",
            ),
        )
        if members is None:
            members = _first_present(
                result,
                ("member_id", "member", "machine_id", "server_id", "node_id"),
            )
        if members is not None and not isinstance(members, (list, tuple)):
            members = [members]
        if members is not None:
            result["member_ids"] = members

        window = result.get("window")
        if isinstance(window, dict):
            result.setdefault("starts_at", _first_present(window, ("start", "starts_at", "start_at", "from")))
            result.setdefault("ends_at", _first_present(window, ("end", "ends_at", "end_at", "to")))

        start = _first_present(
            result,
            ("starts_at", "start_at", "start_time", "begin_at", "begin", "start", "from"),
        )
        end = _first_present(
            result,
            ("ends_at", "end_at", "end_time", "finish_at", "finish", "end", "to"),
        )
        if start is not None:
            result["starts_at"] = start
        if end is not None:
            result["ends_at"] = end

        if result.get("material_lines") is None:
            materials = _first_present(
                result,
                (
                    "materials",
                    "spares",
                    "spare_parts",
                    "parts_list",
                    "material_list",
                    "items",
                ),
            )
            if isinstance(materials, list):
                result["material_lines"] = materials
        return result


class CancelMaintenanceIn(BaseModel):
    reason: str | None = None


class StartMaintenanceIn(BaseModel):
    note: str | None = None


class ConfirmMemberIn(BaseModel):
    # 路径中已带 member_id；放在 body 中是为了兼容 /maintenances/{id}/confirm
    member_id: Any | None = None
    note: str | None = None


class FaultBasisIn(BaseModel):
    report_id: int | None = None
    member_id: Any | None = None
    note: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        result = dict(data)
        if result.get("report_id") is None:
            report_id = _first_present(
                result, ("report", "report_pk", "fault_report_id", "id")
            )
            if isinstance(report_id, dict):
                report_id = report_id.get("id")
            if report_id is not None:
                result["report_id"] = report_id
        if result.get("member_id") is None:
            member_id = _first_present(
                result,
                (
                    "member",
                    "machine_id",
                    "server_id",
                    "node_id",
                    "target_id",
                    "member_code",
                ),
            )
            if isinstance(member_id, dict):
                member_id = member_id.get("id") or member_id.get("member_id")
            if member_id is not None:
                result["member_id"] = member_id
        return result


# --------------------------------------------------------------------------- #
# 检修备料请求模型
# --------------------------------------------------------------------------- #
def _positive_int(value: Any) -> int:
    # bool 是 int 的子类，备件数量不接受 true/false。
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("必须是不小于 1 的整数")
    return value


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("必须是不小于 0 的整数")
    return value


class MaterialLineIn(BaseModel):
    """备料清单一行：需要 qty 件，可接受 accepted_part_nos 中的任意料号。"""

    model_config = ConfigDict(extra="ignore")

    qty: int
    accepted_part_nos: list[str] = Field(default_factory=list)

    @field_validator("qty")
    @classmethod
    def _check_qty(cls, value: int) -> int:
        return _positive_int(value)

    @field_validator("accepted_part_nos")
    @classmethod
    def _check_parts(cls, value: list[str]) -> list[str]:
        cleaned = [str(item).strip() for item in value if str(item).strip()]
        if not cleaned:
            raise ValueError("至少提供一个可接受的料号")
        # 去重保序
        return list(dict.fromkeys(cleaned))

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        result = dict(data)
        if result.get("qty") is None:
            qty = _first_present(result, ("quantity", "needed_qty", "need", "count", "amount"))
            if qty is not None:
                result["qty"] = qty
        if not result.get("accepted_part_nos"):
            parts = _first_present(
                result,
                (
                    "part_nos",
                    "parts",
                    "acceptable_part_nos",
                    "accepted_parts",
                    "part_numbers",
                    "part_no",
                ),
            )
            if parts is not None:
                if isinstance(parts, str):
                    parts = [p.strip() for p in parts.split(",") if p.strip()]
                elif not isinstance(parts, (list, tuple)):
                    parts = [parts]
                result["accepted_part_nos"] = list(parts)
        return result


class SpareBatchIn(BaseModel):
    """登记备件批次：料号、预计数量、UTC 预计到货时间与失效时间。"""

    model_config = ConfigDict(extra="ignore")

    part_no: str = Field(min_length=1)
    batch_ref: str = Field(min_length=1)
    expected_qty: int
    eta: datetime | None = None
    expires_at: datetime

    @field_validator("expected_qty")
    @classmethod
    def _check_expected(cls, value: int) -> int:
        return _positive_int(value)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        result = dict(data)
        if result.get("part_no") is None:
            part_no = _first_present(result, ("part", "part_number", "material_no", "sku"))
            if part_no is not None:
                result["part_no"] = part_no
        if result.get("batch_ref") is None:
            batch_ref = _first_present(
                result, ("batch", "batch_no", "lot", "lot_no", "batch_id")
            )
            if batch_ref is not None:
                result["batch_ref"] = str(batch_ref)
        if result.get("expected_qty") is None:
            qty = _first_present(
                result, ("expected_quantity", "quantity", "qty", "planned_qty", "total_qty")
            )
            if qty is not None:
                result["expected_qty"] = qty
        if result.get("eta") is None:
            eta = _first_present(
                result, ("expected_arrival", "arrival_at", "eta_at", "expected_at")
            )
            if eta is not None:
                result["eta"] = eta
        if result.get("expires_at") is None:
            expires = _first_present(
                result, ("expiry", "expire_at", "expiration", "valid_until", "expires")
            )
            if expires is not None:
                result["expires_at"] = expires
        return result


class SpareReceiveIn(BaseModel):
    """登记部分或全部实收。"""

    model_config = ConfigDict(extra="ignore")

    received_qty: int
    note: str | None = None

    @field_validator("received_qty")
    @classmethod
    def _check_received(cls, value: int) -> int:
        return _positive_int(value)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        result = dict(data)
        if result.get("received_qty") is None:
            qty = _first_present(
                result, ("receive_qty", "received", "qty", "quantity", "actual_qty")
            )
            if qty is not None:
                result["received_qty"] = qty
        return result


class SpareAdjustIn(BaseModel):
    """调整尚未收到部分：只能改预计数量与预计到货时间，不能动已实收事实。"""

    model_config = ConfigDict(extra="ignore")

    expected_qty: int
    eta: datetime | None = None
    note: str | None = None

    @field_validator("expected_qty")
    @classmethod
    def _check_expected(cls, value: int) -> int:
        return _non_negative_int(value)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        result = dict(data)
        if result.get("expected_qty") is None:
            qty = _first_present(
                result, ("expected_quantity", "qty", "quantity", "new_expected_qty")
            )
            if qty is not None:
                result["expected_qty"] = qty
        if result.get("eta") is None:
            eta = _first_present(
                result, ("expected_arrival", "arrival_at", "eta_at", "new_eta")
            )
            if eta is not None:
                result["eta"] = eta
        return result


class MaterialListIn(BaseModel):
    """整体替换某检修单的备料清单（空列表表示清空）。"""

    model_config = ConfigDict(extra="ignore")

    lines: list[MaterialLineIn] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _wrap_lines(cls, data: Any) -> Any:
        if isinstance(data, dict) and "lines" not in data:
            if isinstance(data.get("material_lines"), list):
                return {"lines": data["material_lines"]}
            if isinstance(data.get("items"), list):
                return {"lines": data["items"]}
        return data
