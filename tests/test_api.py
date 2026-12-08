"""API 端到端测试（SQLite 临时库 + FastAPI TestClient）。"""

from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("RESERVOIR_DB", str(db_file))
    # 延迟导入，确保环境变量生效
    from app.main import app
    with TestClient(app) as c:
        yield c


def import_basic(client):
    payload = {
        "points": [
            {"level": 100, "measured": 1000, "weight": 1, "approved": True},
            {"level": 200, "measured": 1300, "weight": 2, "approved": False},
            {"level": 300, "measured": 2000, "weight": 1, "approved": False},
            {"level": 400, "measured": 2600, "weight": 1, "approved": True},
            {"level": 500, "measured": 4000, "weight": 1, "approved": False},
        ]
    }
    r = client.post("/points/import", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def test_health_before_import(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["active_version"] is None


def test_import_validation_errors(client):
    # 少于两点
    r = client.post("/points/import", json={"points": [
        {"level": 1, "measured": 0, "weight": 1},
    ]})
    assert r.status_code == 422

    # 负库容 / 零权重 / 错误类型
    r = client.post("/points/import", json={"points": [
        {"level": 1, "measured": -1, "weight": 1},
        {"level": 2, "measured": 1, "weight": 1},
    ]})
    assert r.status_code == 422
    r = client.post("/points/import", json={"points": [
        {"level": 1, "measured": 1, "weight": 0},
        {"level": 2, "measured": 1, "weight": 1},
    ]})
    assert r.status_code == 422
    r = client.post("/points/import", json={"points": [
        {"level": 1.5, "measured": 1, "weight": 1},
        {"level": 2, "measured": 1, "weight": 1},
    ]})
    assert r.status_code == 422
    r = client.post("/points/import", json={"points": [
        {"level": 1, "measured": 1, "weight": 1, "approved": "yes"},
        {"level": 2, "measured": 1, "weight": 1},
    ]})
    assert r.status_code == 422

    # 重复水位
    r = client.post("/points/import", json={"points": [
        {"level": 2, "measured": 1, "weight": 1},
        {"level": 2, "measured": 2, "weight": 1},
    ]})
    assert r.status_code == 422
    assert "重复" in r.json()["detail"]


def test_import_and_anchor_values(client):
    info = import_basic(client)
    assert info["version"] == 1
    curve = client.get("/curves/active").json()
    by_level = {p["level"]: p["fitted"] for p in curve["points"]}
    # 核定点严格取实测值
    assert by_level[100] == 1000.0
    assert by_level[400] == 2600.0
    vals = [p["fitted"] for p in curve["points"]]
    assert all(vals[i] <= vals[i + 1] for i in range(len(vals) - 1))


def test_duplicate_import_rejected(client):
    import_basic(client)
    r = client.post("/points/import", json={"points": [
        {"level": 1, "measured": 1, "weight": 1},
        {"level": 2, "measured": 2, "weight": 1},
    ]})
    assert r.status_code == 409


def test_capacity_interpolation_and_version(client):
    import_basic(client)
    r = client.get("/capacity", params={"level": 250})
    assert r.status_code == 200
    data = r.json()
    assert data["version"] == 1
    # 相邻点为 level 200 与 300，线性插值
    curve = client.get("/curves/active").json()
    f = {p["level"]: p["fitted"] for p in curve["points"]}
    expected = f[200] + 0.5 * (f[300] - f[200])
    assert data["capacity"] == expected
    assert data["interpolation"]["level_from"] == 200
    assert data["interpolation"]["level_to"] == 300

    # 恰在测点上
    r = client.get("/capacity", params={"level": 200})
    assert r.json()["capacity"] == f[200]

    # 超范围不外推
    r = client.get("/capacity", params={"level": 99})
    assert r.status_code == 422
    assert "不外推" in r.json()["detail"]
    r = client.get("/capacity", params={"level": 501})
    assert r.status_code == 422


def test_correction_receipt_and_new_version(client):
    import_basic(client)
    before = client.get("/curves/active").json()
    r = client.post("/points/corrections", json={"corrections": [
        {"level": 300, "measured": 900, "weight": 1, "approved": False},
    ]})
    assert r.status_code == 200, r.text
    receipt = r.json()
    assert receipt["old_version"] == 1
    assert receipt["new_version"] == 2
    assert receipt["applied_levels"] == [300]
    assert receipt["segment_count"] == len(receipt["changed_segments"])
    # 段只包含与变化点相邻的区间
    touched_levels = set()
    for s in receipt["changed_segments"]:
        touched_levels.add(s["level_from"])
        touched_levels.add(s["level_to"])
    assert 300 in touched_levels
    # 远离变化点的段 [100,200] 不应出现（若 200 未变）
    after = client.get("/curves/active").json()
    assert after["version"] == 2
    # 查算立即返回新版号
    assert client.get("/capacity", params={"level": 250}).json()["version"] == 2
    # 旧版本仍可查询
    assert client.get("/curves/1").json()["version"] == 1
    assert before["points"] != after["points"]


def test_correction_no_change_gives_empty_receipt(client):
    import_basic(client)
    # 用完全相同的属性再勘误一次：拟合结果位级不变 -> 空变更段，版本仍递增
    r = client.post("/points/corrections", json={"corrections": [
        {"level": 300, "measured": 2000, "weight": 1, "approved": False},
    ]})
    assert r.status_code == 200
    receipt = r.json()
    assert receipt["changed_segments"] == []
    assert receipt["segment_count"] == 0
    assert receipt["new_version"] == 2


def test_anchor_conflict_rolls_back(client):
    import_basic(client)
    curve_before = client.get("/curves/active").json()
    points_before = client.get("/points").json()

    # 把 level 500 改成核定点且值 1，与已核定 level 400=2600 矛盾
    r = client.post("/points/corrections", json={"corrections": [
        {"level": 500, "measured": 1, "weight": 1, "approved": True},
    ]})
    assert r.status_code == 409
    assert "核定" in r.json()["detail"]

    # 原曲线、原测点属性照用，版本不变
    assert client.get("/curves/active").json() == curve_before
    assert client.get("/points").json() == points_before
    assert client.get("/health").json()["active_version"] == 1

    # 同批次中混合合法与非法修改也整体退回
    r = client.post("/points/corrections", json={"corrections": [
        {"level": 200, "measured": 1500, "weight": 3, "approved": False},
        {"level": 500, "measured": 1, "weight": 1, "approved": True},
    ]})
    assert r.status_code == 409
    assert client.get("/points").json() == points_before


def test_unknown_level_and_duplicate_in_batch(client):
    import_basic(client)
    r = client.post("/points/corrections", json={"corrections": [
        {"level": 999, "measured": 1, "weight": 1, "approved": False},
    ]})
    assert r.status_code == 422
    r = client.post("/points/corrections", json={"corrections": [
        {"level": 200, "measured": 1, "weight": 1, "approved": False},
        {"level": 200, "measured": 2, "weight": 1, "approved": False},
    ]})
    assert r.status_code == 422


def test_query_before_import_404(client):
    assert client.get("/capacity", params={"level": 100}).status_code == 404
    assert client.get("/curves/active").status_code == 404


def test_approved_flag_toggle_then_unset(client):
    import_basic(client)
    # 把 300 升为核定点（值 2000，介于 1000 与 2600 之间，合法）
    r = client.post("/points/corrections", json={"corrections": [
        {"level": 300, "measured": 2000, "weight": 1, "approved": True},
    ]})
    assert r.status_code == 200
    curve = client.get("/curves/active").json()
    f = {p["level"]: p["fitted"] for p in curve["points"]}
    assert f[300] == 2000.0
    # 取消核定
    r = client.post("/points/corrections", json={"corrections": [
        {"level": 300, "measured": 2000, "weight": 1, "approved": False},
    ]})
    assert r.status_code == 200
