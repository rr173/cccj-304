"""移交邀请接口。"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter

from .. import service
from ..deps import Db, StaffId
from ..models import InvitationIn, RespondIn

router = APIRouter(prefix="/invitations", tags=["invitations"])


@router.post("")
def create_invitation(
    body: InvitationIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict:
    return service.create_invitation(conn, staff_id, body)


@router.get("/sent")
def sent_invitations(staff_id: int = StaffId, conn: sqlite3.Connection = Db) -> list[dict]:
    return service.list_invitations(conn, staff_id, "sent")


@router.get("/received")
def received_invitations(staff_id: int = StaffId, conn: sqlite3.Connection = Db) -> list[dict]:
    return service.list_invitations(conn, staff_id, "received")


@router.get("/{invitation_id}")
def get_invitation(
    invitation_id: int,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict:
    return service.get_invitation(conn, staff_id, invitation_id)


@router.post("/{invitation_id}/respond")
def respond_invitation(
    invitation_id: int,
    body: RespondIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict:
    return service.respond_invitation(conn, staff_id, invitation_id, body.accept)
