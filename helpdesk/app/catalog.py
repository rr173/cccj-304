"""固定服务池目录。

目录不来自外部监控或设备，而是随仓库提供的确定性配置。
每个成员只属于一个服务池（互不重叠），每个池有最低在线数量。

成员同时提供整数 id 与字符串 code；HTTP 调用可以使用任意一种，
系统内部统一规范化为整数 id。
"""
from __future__ import annotations

from typing import Any

from .exceptions import NotFound, ValidationFailed

POOLS: tuple[dict[str, Any], ...] = (
    {
        "id": 1,
        "code": "edge",
        "aliases": ("web", "lb", "edge-pool"),
        "name": "边缘接入服务池",
        "min_online": 2,
        "members": (
            {"id": 1, "code": "edge-1", "name": "边缘节点 1", "aliases": ("web-1", "lb-1", "edge1")},
            {"id": 2, "code": "edge-2", "name": "边缘节点 2", "aliases": ("web-2", "lb-2", "edge2")},
            {"id": 3, "code": "edge-3", "name": "边缘节点 3", "aliases": ("web-3", "lb-3", "edge3")},
        ),
    },
    {
        "id": 2,
        "code": "application",
        "aliases": ("app", "api", "application-pool"),
        "name": "应用服务池",
        "min_online": 2,
        "members": (
            {"id": 4, "code": "app-1", "name": "应用节点 1", "aliases": ("api-1", "app1")},
            {"id": 5, "code": "app-2", "name": "应用节点 2", "aliases": ("api-2", "app2")},
            {"id": 6, "code": "app-3", "name": "应用节点 3", "aliases": ("api-3", "app3")},
            {"id": 7, "code": "app-4", "name": "应用节点 4", "aliases": ("api-4", "app4")},
        ),
    },
    {
        "id": 3,
        "code": "data",
        "aliases": ("db", "database", "data-pool"),
        "name": "数据服务池",
        "min_online": 3,
        "members": (
            {"id": 8, "code": "data-1", "name": "数据节点 1", "aliases": ("db-1", "database-1", "data1")},
            {"id": 9, "code": "data-2", "name": "数据节点 2", "aliases": ("db-2", "database-2", "data2")},
            {"id": 10, "code": "data-3", "name": "数据节点 3", "aliases": ("db-3", "database-3", "data3")},
            {"id": 11, "code": "data-4", "name": "数据节点 4", "aliases": ("db-4", "database-4", "data4")},
            {"id": 12, "code": "data-5", "name": "数据节点 5", "aliases": ("db-5", "database-5", "data5")},
        ),
    },
)

_POOL_BY_ID = {pool["id"]: pool for pool in POOLS}
_POOL_BY_CODE = {str(pool["code"]).lower(): pool for pool in POOLS}
for _pool in POOLS:
    for _alias in _pool.get("aliases", ()):
        _POOL_BY_CODE[str(_alias).lower()] = _pool
_MEMBER_BY_ID: dict[int, dict[str, Any]] = {}
_MEMBER_BY_TOKEN: dict[str, dict[str, Any]] = {}
_MEMBER_POOL: dict[int, dict[str, Any]] = {}

for _pool in POOLS:
    for _member in _pool["members"]:
        mid = int(_member["id"])
        if mid in _MEMBER_BY_ID:
            raise RuntimeError(f"服务成员 id 重复: {mid}")
        _MEMBER_BY_ID[mid] = _member
        _MEMBER_POOL[mid] = _pool
        tokens = [str(mid), str(_member["code"]), str(_member["name"])]
        tokens.extend(str(alias) for alias in _member.get("aliases", ()))
        for token in tokens:
            key = token.lower()
            if key in _MEMBER_BY_TOKEN:
                raise RuntimeError(f"服务成员标识重复: {token}")
            _MEMBER_BY_TOKEN[key] = _member


def pool_ids() -> set[int]:
    return set(_POOL_BY_ID)


def member_ids() -> set[int]:
    return set(_MEMBER_BY_ID)


def get_pool(identifier: Any) -> dict[str, Any]:
    """按 id 或 code 取服务池。"""
    if isinstance(identifier, int) and identifier in _POOL_BY_ID:
        return _POOL_BY_ID[identifier]
    key = str(identifier).strip().lower()
    if key in _POOL_BY_CODE:
        return _POOL_BY_CODE[key]
    raise NotFound(f"服务池 {identifier!r} 不在固定目录中")


def normalize_member_id(identifier: Any) -> int:
    """把整数、数字字符串或成员 code 规范化为内部整数 id。"""
    if isinstance(identifier, bool):
        raise ValidationFailed("成员编号不能是布尔值")
    if isinstance(identifier, int):
        if identifier not in _MEMBER_BY_ID:
            raise NotFound(f"服务成员 {identifier} 不在固定目录中")
        return identifier
    if identifier is None:
        raise ValidationFailed("缺少成员编号")
    key = str(identifier).strip().lower()
    member = _MEMBER_BY_TOKEN.get(key)
    if member is None:
        raise NotFound(f"服务成员 {identifier!r} 不在固定目录中")
    return int(member["id"])


def normalize_member_ids(values: list[Any] | tuple[Any, ...]) -> list[int]:
    if not values:
        raise ValidationFailed("至少需要指定一个成员")
    ids = [normalize_member_id(value) for value in values]
    if len(ids) != len(set(ids)):
        raise ValidationFailed("同一笔排期中不能重复列出同一成员")
    return ids


def pool_of_member(member_id: int) -> dict[str, Any]:
    mid = normalize_member_id(member_id)
    return _MEMBER_POOL[mid]


def member_info(member_id: int) -> dict[str, Any]:
    mid = normalize_member_id(member_id)
    member = _MEMBER_BY_ID[mid]
    pool = _MEMBER_POOL[mid]
    return {
        "id": mid,
        "member_id": mid,
        "code": member["code"],
        "aliases": list(member.get("aliases", ())),
        "name": member["name"],
        "pool_id": pool["id"],
        "pool_code": pool["code"],
        "pool_name": pool["name"],
    }


def pool_info(pool: dict[str, Any] | int | str) -> dict[str, Any]:
    if not isinstance(pool, dict):
        pool = get_pool(pool)
    members = [member_info(int(m["id"])) for m in pool["members"]]
    return {
        "id": pool["id"],
        "pool_id": pool["id"],
        "code": pool["code"],
        "aliases": list(pool.get("aliases", ())),
        "name": pool["name"],
        "min_online": pool["min_online"],
        # 兼容不同命名习惯
        "minimum_online": pool["min_online"],
        "required_online": pool["min_online"],
        "total_members": len(members),
        "members": members,
    }


def all_pool_info() -> list[dict[str, Any]]:
    return [pool_info(pool) for pool in POOLS]
