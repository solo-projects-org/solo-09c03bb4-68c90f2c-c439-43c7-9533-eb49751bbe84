"""单座水库水位-库容查算 API。

端点
----
GET  /health              健康检查
POST /points/import       首次导入固定水位测点集，发布版本 1
POST /points/corrections  批量勘误（库容/权重/核定标记），发布新版本并回执变更段
GET  /points              查看当前测点属性
GET  /curves/active       当前已发布曲线
GET  /curves/{version}    指定版本曲线
GET  /capacity            按水位查库容（相邻点线性插值，带版号，不外推）
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from . import db
from .fitting import LevelPoint


def _db_path() -> str:
    # 运行时读取，便于测试通过环境变量切换临时库
    return os.environ.get("RESERVOIR_DB", "/data/reservoir.db")


class PointIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: StrictInt = Field(..., description="水位，整数厘米")
    measured: StrictInt = Field(..., ge=0, description="实测库容，非负整数立方米")
    weight: StrictInt = Field(..., ge=1, description="正整数权重")
    approved: StrictBool = Field(False, description="核定标记")


class ImportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    points: list[PointIn] = Field(..., min_length=2)


class CorrectionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: StrictInt
    measured: StrictInt = Field(..., ge=0)
    weight: StrictInt = Field(..., ge=1)
    approved: StrictBool


class CorrectionBatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    corrections: list[CorrectionIn] = Field(..., min_length=1)


def _validate_points(raw: list[PointIn]) -> list[LevelPoint]:
    seen: set[int] = set()
    dupes: set[int] = set()
    for p in raw:
        if p.level in seen:
            dupes.add(p.level)
        seen.add(p.level)
    if dupes:
        raise HTTPException(
            status_code=422,
            detail=f"水位必须互异，重复水位(厘米): {sorted(dupes)}",
        )
    points = [
        LevelPoint(
            level=p.level,
            measured=p.measured,
            weight=p.weight,
            approved=p.approved,
        )
        for p in raw
    ]
    points.sort(key=lambda x: x.level)
    return points


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.conn = db.connect(_db_path())
    db.init_db(app.state.conn)
    yield
    app.state.conn.close()


app = FastAPI(
    title="水库库容曲线查算 API",
    version="1.0.0",
    description="按库容曲线将日水位换算为库容；支持加权保序拟合、核定锚点、批量勘误与版本化查算。",
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict:
    try:
        version = db.active_version(app.state.conn)
        return {"status": "ok", "active_version": version}
    except db.NoDataError:
        return {"status": "ok", "active_version": None}


@app.post("/points/import", status_code=201)
def import_points(payload: ImportIn) -> dict:
    points = _validate_points(payload.points)
    try:
        version = db.import_points(app.state.conn, points)
    except db.BatchRejected as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "status": "imported",
        "version": version,
        "point_count": len(points),
        "levels": [p.level for p in points],
    }


@app.get("/points")
def list_points() -> dict:
    try:
        points = db._load_points(app.state.conn)  # noqa: SLF001 - 同包只读查询
    except db.NoDataError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "point_count": len(points),
        "points": [
            {
                "level": p.level,
                "measured": p.measured,
                "weight": p.weight,
                "approved": p.approved,
            }
            for p in points
        ],
    }


@app.post("/points/corrections")
def correct_points(payload: CorrectionBatchIn) -> dict:
    corrections: dict[int, dict] = {}
    dupes: list[int] = []
    for c in payload.corrections:
        if c.level in corrections:
            dupes.append(c.level)
        corrections[c.level] = {
            "measured": c.measured,
            "weight": c.weight,
            "approved": c.approved,
        }
    if dupes:
        raise HTTPException(
            status_code=422,
            detail=f"同一批勘误中水位重复: {sorted(set(dupes))}",
        )
    try:
        receipt = db.apply_corrections(app.state.conn, corrections)
    except db.UnknownLevelsError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except db.BatchRejected as exc:
        # 含核定点矛盾：整批退回，原曲线照用。
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except db.NoDataError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    receipt["status"] = "applied"
    return receipt


@app.get("/curves/active")
def active_curve() -> dict:
    try:
        return db.get_curve(app.state.conn)
    except db.NoDataError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/curves/{version}")
def curve_by_version(version: int) -> dict:
    try:
        return db.get_curve(app.state.conn, version)
    except db.NoDataError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/capacity")
def capacity(
    level: int = Query(..., description="待查水位，整数厘米"),
) -> dict:
    try:
        return db.lookup_capacity(app.state.conn, level)
    except db.OutOfRangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except db.NoDataError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
