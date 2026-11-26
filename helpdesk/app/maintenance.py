"""兼容入口：检修领域服务的实现位于 ``app.maintenance_service``。"""
from __future__ import annotations

from .maintenance_service import *  # noqa: F401,F403
from .maintenance_service import (  # noqa: F401
    ACTIVE_BOOKING_STATUSES,
    STATUS_LABELS,
    TERMINAL_STATUSES,
    apply_to_start,
    book_maintenance,
    book_maintenance_window,
    book_window,
    cancel_booking,
    cancel_maintenance,
    cancel_maintenance_order,
    confirm_member,
    confirm_member_completed,
    confirm_member_restored,
    confirm_restored,
    create_maintenance,
    create_maintenance_order,
    get_maintenance,
    list_fault_bases,
    list_maintenances,
    member_availability,
    register_fault,
    register_fault_basis,
    restore_member,
    schedule_maintenance,
    service_pools_with_status,
    start_maintenance,
    start_work,
)
