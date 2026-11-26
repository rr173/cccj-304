"""pytest 公共夹具：每个测试用独立临时数据库，不碰 runtime/ 下的库。"""
from __future__ import annotations

import pathlib

import pytest
from fastapi.testclient import TestClient

from app import database, seed


@pytest.fixture()
def tmp_db(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    db_path = tmp_path / "test_helpdesk.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    seed.seed(str(db_path), reset=True)
    return db_path


@pytest.fixture()
def client(tmp_db: pathlib.Path) -> TestClient:
    from app.main import app

    with TestClient(app) as c:
        yield c


# 演示目录中的固定 id
SUPERVISOR = 1   # 林岚（主管）
ZHAO = 2         # 赵衡，网络组接收人
QIAN = 3         # 钱雯，系统组接收人
SUN = 4          # 孙澈，系统组值班人
NET_GROUP = 1
SYS_GROUP = 2


def h(staff_id: int) -> dict:
    return {"X-Staff-Id": str(staff_id)}
