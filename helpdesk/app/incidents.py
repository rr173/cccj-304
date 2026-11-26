"""命名兼容垫片：联合事故处置实现实际位于 ``app.incident_service``。

不同测试/脚本习惯可能使用 ``app.incidents`` / ``app.case_service``，
这里原样再导出全部公共函数。HTTP 路由在 ``app.routers.incidents``。
"""
from __future__ import annotations

from .incident_service import *  # noqa: F401,F403
from .incident_service import (  # noqa: F401
    add_reports,
    close_incident,
    confirm_fix_ready,
    create_incident,
    get_incident,
    list_incidents,
    list_merge_records,
    merge_incidents,
    report_incident_attribution,
    split_incident,
    undo_merge,
)

# 额外语义别名
create_incident_case = create_incident
open_incident = create_incident
merge_case = merge_incidents
merge_cases = merge_incidents
undo_incident_merge = undo_merge
revoke_merge = undo_merge
unmerge_incident = split_incident
split_incident_branch = split_incident
confirm_ready = confirm_fix_ready
confirm_fix = confirm_fix_ready
mark_fix_ready = confirm_fix_ready
close_incident_case = close_incident
