"""Pydantic 请求模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field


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
