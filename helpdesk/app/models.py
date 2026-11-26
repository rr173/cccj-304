"""Pydantic 请求模型。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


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
