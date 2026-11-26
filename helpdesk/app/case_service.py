"""命名兼容垫片：“并案”在部分命名习惯里称 case，实现见 app.incident_service。"""
from __future__ import annotations

from .incident_service import *  # noqa: F401,F403
from .incident_service import (  # noqa: F401
    close_incident,
    confirm_fix_ready,
    create_incident,
    get_incident,
    list_incidents,
    merge_incidents,
    split_incident,
    undo_merge,
)

create_case = create_incident
merge_cases = merge_incidents
undo_case_merge = undo_merge
split_case = split_incident
confirm_case_fix = confirm_fix_ready
close_case = close_incident
get_case = get_incident
list_cases = list_incidents
