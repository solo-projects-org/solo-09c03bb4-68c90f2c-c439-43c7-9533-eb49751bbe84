"""SQLite 持久化与版本管理。

表结构
------
``meta``           单行，记录当前已发布曲线版本号。
``points``         固定水位集合上的最新测点属性（实测库容/权重/核定标记）。
``curves``         每次成功拟合产生一个不可变版本。
``curve_points``   各版本每个水位的拟合值（未舍入 float，REAL 存储）。

并发模型
--------
SQLite 开启 WAL，读不阻塞写、写不阻塞读。导入与勘误都在单条写事务内
完成（``BEGIN IMMEDIATE`` 串行化写者）：先改 ``points``，再重算并整体
写入新版本，最后切换 ``meta.active_version``。事务提交前所有查询仍读到
旧版本曲线，因此重算期间查算照常、且始终基于同一条已发布曲线。
核定矛盾或任何校验失败时回滚，原曲线保持不变。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .fitting import AnchorConflict, FitPoint, LevelPoint, changed_segments, fit_curve

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    active_version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS points (
    level    INTEGER PRIMARY KEY,
    measured INTEGER NOT NULL CHECK (measured >= 0),
    weight   INTEGER NOT NULL CHECK (weight > 0),
    approved INTEGER NOT NULL CHECK (approved IN (0, 1))
);

CREATE TABLE IF NOT EXISTS curves (
    version      INTEGER PRIMARY KEY,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    point_count  INTEGER NOT NULL,
    note         TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS curve_points (
    version INTEGER NOT NULL,
    level   INTEGER NOT NULL,
    fitted  REAL NOT NULL,
    PRIMARY KEY (version, level)
);

CREATE INDEX IF NOT EXISTS idx_curve_points_version
    ON curve_points(version, level);
"""


class NoDataError(RuntimeError):
    """尚未导入任何测点。"""


class BatchRejected(ValueError):
    """勘误整批退回（含核定矛盾的情形）。"""


class UnknownLevelsError(BatchRejected):
    """勘误引用了导入集合之外的水位。"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


@contextmanager
def _write_tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


def _load_points(conn: sqlite3.Connection) -> list[LevelPoint]:
    rows = conn.execute(
        "SELECT level, measured, weight, approved FROM points ORDER BY level"
    ).fetchall()
    return [
        LevelPoint(
            level=r["level"],
            measured=r["measured"],
            weight=r["weight"],
            approved=bool(r["approved"]),
        )
        for r in rows
    ]


def _load_fitted(conn: sqlite3.Connection, version: int) -> list[FitPoint]:
    rows = conn.execute(
        """
        SELECT p.level, p.measured, p.weight, p.approved, cp.fitted
        FROM points p
        JOIN curve_points cp ON cp.level = p.level AND cp.version = ?
        ORDER BY p.level
        """,
        (version,),
    ).fetchall()
    return [
        FitPoint(
            level=r["level"],
            measured=r["measured"],
            weight=r["weight"],
            approved=bool(r["approved"]),
            fitted=r["fitted"],
        )
        for r in rows
    ]


def _next_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(version), 0) + 1 AS v FROM curves").fetchone()
    return int(row["v"])


def _publish(conn: sqlite3.Connection, points: list[LevelPoint], note: str) -> int:
    """调用方已在写事务中；拟合、落版本并切换 active_version。"""
    try:
        fitted = fit_curve(points)
    except AnchorConflict as exc:
        raise BatchRejected(str(exc)) from exc

    version = _next_version(conn)
    conn.execute(
        "INSERT INTO curves(version, point_count, note) VALUES (?, ?, ?)",
        (version, len(fitted), note),
    )
    conn.executemany(
        "INSERT INTO curve_points(version, level, fitted) VALUES (?, ?, ?)",
        [(version, fp.level, fp.fitted) for fp in fitted],
    )
    conn.execute(
        "INSERT INTO meta(id, active_version) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET active_version=excluded.active_version",
        (version,),
    )
    return version


def import_points(conn: sqlite3.Connection, points: list[LevelPoint],
                  note: str = "initial import") -> int:
    """首次导入固定水位集合，拟合并发布版本 1。"""
    existing = conn.execute("SELECT COUNT(*) AS c FROM points").fetchone()["c"]
    if existing:
        raise BatchRejected("测点已导入；水位集合固定，请使用勘误接口更正属性")

    with _write_tx(conn):
        conn.executemany(
            "INSERT INTO points(level, measured, weight, approved) VALUES (?, ?, ?, ?)",
            [(p.level, p.measured, p.weight, 1 if p.approved else 0) for p in points],
        )
        return _publish(conn, points, note)


def apply_corrections(conn: sqlite3.Connection,
                      corrections: dict[int, dict]) -> dict:
    """按批更正测点属性并发布新版本，返回回执。

    任何错误（未知水位、核定矛盾等）都抛 :class:`BatchRejected`，
    事务回滚，当前已发布曲线不受影响。
    """
    with _write_tx(conn):
        active = conn.execute("SELECT active_version FROM meta WHERE id = 1").fetchone()
        if active is None:
            raise NoDataError("尚未导入测点")
        old_version = int(active["active_version"])
        old_fit = _load_fitted(conn, old_version)

        known = {
            r["level"]: r
            for r in conn.execute("SELECT level FROM points").fetchall()
        }
        unknown = sorted(lv for lv in corrections if lv not in known)
        if unknown:
            raise UnknownLevelsError(
                f"以下水位不在导入的固定集合中，整批退回: {unknown}"
            )

        for level, c in corrections.items():
            conn.execute(
                "UPDATE points SET measured = ?, weight = ?, approved = ? "
                "WHERE level = ?",
                (c["measured"], c["weight"], 1 if c["approved"] else 0, level),
            )

        new_points = _load_points(conn)
        try:
            new_version = _publish(conn, new_points, "correction batch")
        except BatchRejected:
            raise
        new_fit = _load_fitted(conn, new_version)

    segments = changed_segments(old_fit, new_fit)
    changed_levels = [
        fp.level for fp, nfp in zip(old_fit, new_fit)
        if fp.fitted != nfp.fitted
    ]
    return {
        "old_version": old_version,
        "new_version": new_version,
        "applied_levels": sorted(corrections),
        "changed_levels": changed_levels,
        "changed_segments": segments,
        "segment_count": len(segments),
    }


def active_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT active_version FROM meta WHERE id = 1").fetchone()
    if row is None:
        raise NoDataError("尚未导入测点")
    return int(row["active_version"])


def lookup_capacity(conn: sqlite3.Connection, level: int) -> dict:
    """按当前已发布曲线做相邻点线性插值查算，超范围不外推。"""
    version = active_version(conn)
    bounds = conn.execute(
        "SELECT MIN(level) AS lo, MAX(level) AS hi "
        "FROM curve_points WHERE version = ?",
        (version,),
    ).fetchone()
    if bounds is None or bounds["lo"] is None:
        raise NoDataError("当前版本没有曲线数据")

    lo_level, hi_level = bounds["lo"], bounds["hi"]
    if level < lo_level or level > hi_level:
        raise OutOfRangeError(
            f"水位 {level}cm 超出已发布曲线范围 [{lo_level}, {hi_level}]cm，"
            "按规定不外推"
        )

    # 仅取相邻两个测点（水位为主键，索引命中），避免万级点全表加载。
    exact = conn.execute(
        "SELECT level, fitted FROM curve_points WHERE version = ? AND level = ?",
        (version, level),
    ).fetchone()
    if exact is not None:
        left = right = exact
        capacity = exact["fitted"]
    else:
        left = conn.execute(
            "SELECT level, fitted FROM curve_points "
            "WHERE version = ? AND level < ? ORDER BY level DESC LIMIT 1",
            (version, level),
        ).fetchone()
        right = conn.execute(
            "SELECT level, fitted FROM curve_points "
            "WHERE version = ? AND level > ? ORDER BY level ASC LIMIT 1",
            (version, level),
        ).fetchone()
        span = right["level"] - left["level"]
        t = (level - left["level"]) / span
        capacity = left["fitted"] + t * (right["fitted"] - left["fitted"])

    return {
        "level": level,
        "capacity": capacity,
        "version": version,
        "interpolation": {
            "level_from": left["level"],
            "level_to": right["level"],
            "fitted_from": left["fitted"],
            "fitted_to": right["fitted"],
        },
    }


class OutOfRangeError(LookupError):
    """查算水位超出曲线范围，拒绝外推。"""


def get_curve(conn: sqlite3.Connection, version: int | None = None) -> dict:
    if version is None:
        version = active_version(conn)
    row = conn.execute(
        "SELECT version, created_at, point_count, note FROM curves WHERE version = ?",
        (version,),
    ).fetchone()
    if row is None:
        raise NoDataError(f"版本 {version} 不存在")
    points = conn.execute(
        "SELECT level, fitted FROM curve_points WHERE version = ? ORDER BY level",
        (version,),
    ).fetchall()
    return {
        "version": row["version"],
        "created_at": row["created_at"],
        "note": row["note"],
        "point_count": row["point_count"],
        "points": [{"level": r["level"], "fitted": r["fitted"]} for r in points],
    }
