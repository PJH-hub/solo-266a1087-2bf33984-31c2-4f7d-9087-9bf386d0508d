"""测深成果分片交付质检 —— 核心数据与核算逻辑。

瓦片：64×64 水深格网，按 (行, 列) 坐标管理，先录入“应交”清单，再按坐标交图/换交。
缺测格：CSV 中的空单元格。
缺测片：上下左右相连（可跨瓦片）的缺测格集合。

缺测片状态：
  待核   —— 缺测片沿边碰到“应交未交”的瓦片，需等邻片交付后再定；
  待补测 —— 缺测片四周没有应交未交瓦片，可安排补测。

核算原则：
  * 每次交图只扫描本次上传的格网：受影响的是“在本瓦片内有缺测格”或
    “沿边与本瓦片相邻”的缺测片，其余缺测片不动；
  * 受影响缺测片随之合并、拆分或改变状态；
  * 交图状态与缺测片清单在同一事务中更新，失败一起回滚、保留原状；
  * 核算（读取）与写入分离，配合 SQLite WAL，核算期间其他请求仍可读旧清单。
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import datetime

TILE_SIZE = 64

STATUS_EXPECTED = "expected"    # 应交未交
STATUS_DELIVERED = "delivered"  # 已交

GAP_PENDING_CHECK = "pending_check"        # 待核
GAP_PENDING_RESURVEY = "pending_resurvey"  # 待补测

GAP_STATUS_LABELS = {
    GAP_PENDING_CHECK: "待核",
    GAP_PENDING_RESURVEY: "待补测",
}

TILE_STATUS_LABELS = {
    STATUS_EXPECTED: "应交未交",
    STATUS_DELIVERED: "已交",
}

NEIGHBORS = ((-1, 0), (1, 0), (0, -1), (0, 1))

SCHEMA = """
CREATE TABLE IF NOT EXISTS tiles (
    tile_row      INTEGER NOT NULL,
    tile_col      INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'expected',
    missing_count INTEGER NOT NULL DEFAULT 0,
    delivered_at  TEXT,
    PRIMARY KEY (tile_row, tile_col)
);

CREATE TABLE IF NOT EXISTS gaps (
    gap_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    status           TEXT NOT NULL,
    cell_count       INTEGER NOT NULL,
    min_row          INTEGER NOT NULL,
    max_row          INTEGER NOT NULL,
    min_col          INTEGER NOT NULL,
    max_col          INTEGER NOT NULL,
    adjacent_missing TEXT NOT NULL DEFAULT '[]',
    updated_at       TEXT NOT NULL
);

-- 每个缺测格属于且只属于一个缺测片；以全局格网坐标为主键。
CREATE TABLE IF NOT EXISTS gap_cells (
    gap_id     INTEGER NOT NULL REFERENCES gaps(gap_id) ON DELETE CASCADE,
    tile_row   INTEGER NOT NULL,
    tile_col   INTEGER NOT NULL,
    cell_row   INTEGER NOT NULL,
    cell_col   INTEGER NOT NULL,
    global_row INTEGER NOT NULL,
    global_col INTEGER NOT NULL,
    PRIMARY KEY (global_row, global_col)
);

CREATE INDEX IF NOT EXISTS idx_gap_cells_gap ON gap_cells(gap_id);
CREATE INDEX IF NOT EXISTS idx_gap_cells_tile ON gap_cells(tile_row, tile_col);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # 写入期间读请求仍可见旧快照
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- CSV 解析

def parse_depth_csv(data: bytes) -> set[tuple[int, int]]:
    """解析 64×64 水深 CSV，返回缺测格集合 {(cell_row, cell_col)}。

    空单元格表示缺测；非空单元格必须是可解析的数值。
    任何格式错误都抛出 ValueError，调用方据此保留原状、不写库。
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"文件不是有效的 UTF-8 编码：{exc}") from exc
    rows = [row for row in csv.reader(io.StringIO(text)) if row]  # 跳过空行
    if len(rows) != TILE_SIZE:
        raise ValueError(f"应为 {TILE_SIZE} 行，实际 {len(rows)} 行")
    missing: set[tuple[int, int]] = set()
    for i, row in enumerate(rows):
        if len(row) != TILE_SIZE:
            raise ValueError(f"第 {i + 1} 行应为 {TILE_SIZE} 列，实际 {len(row)} 列")
        for j, raw in enumerate(row):
            value = raw.strip()
            if not value:
                missing.add((i, j))
                continue
            try:
                float(value)
            except ValueError as exc:
                raise ValueError(
                    f"第 {i + 1} 行第 {j + 1} 列不是有效水深数值：{value!r}"
                ) from exc
    return missing


# ---------------------------------------------------------------- 缺测片核算

def _ring_gap_ids(conn: sqlite3.Connection, tr: int, tc: int) -> set[int]:
    """与瓦片 (tr, tc) 沿边相邻（四连通）的既有缺测片编号。"""
    r0, r1 = tr * TILE_SIZE, tr * TILE_SIZE + TILE_SIZE - 1
    c0, c1 = tc * TILE_SIZE, tc * TILE_SIZE + TILE_SIZE - 1
    rows = conn.execute(
        """
        SELECT DISTINCT gap_id FROM gap_cells
        WHERE global_row BETWEEN ? AND ? AND global_col BETWEEN ? AND ?
          AND NOT (global_row BETWEEN ? AND ? AND global_col BETWEEN ? AND ?)
          AND (global_row BETWEEN ? AND ? OR global_col BETWEEN ? AND ?)
        """,
        (r0 - 1, r1 + 1, c0 - 1, c1 + 1, r0, r1, c0, c1, r0, r1, c0, c1),
    )
    return {row[0] for row in rows}


def _undelivered_tiles(conn: sqlite3.Connection) -> set[tuple[int, int]]:
    return {(row[0], row[1]) for row in conn.execute(
        "SELECT tile_row, tile_col FROM tiles WHERE status = ?", (STATUS_EXPECTED,))}


def _connected_components(cells: set[tuple[int, int]]) -> list[list[tuple[int, int]]]:
    """全局格网坐标集合的四连通分量。"""
    comps: list[list[tuple[int, int]]] = []
    while cells:
        seed = cells.pop()
        comp = [seed]
        stack = [seed]
        while stack:
            gr, gc = stack.pop()
            for dr, dc in NEIGHBORS:
                nb = (gr + dr, gc + dc)
                if nb in cells:
                    cells.discard(nb)
                    comp.append(nb)
                    stack.append(nb)
        comps.append(comp)
    return comps


def _gap_stats(comp: list[tuple[int, int]],
               undelivered: set[tuple[int, int]]) -> dict:
    """由一片缺测格（全局坐标）计算清单条目：范围、格数、相邻未交瓦片、状态。"""
    adj: set[tuple[int, int]] = set()
    for gr, gc in comp:
        for dr, dc in NEIGHBORS:
            tile = ((gr + dr) // TILE_SIZE, (gc + dc) // TILE_SIZE)
            if tile in undelivered:
                adj.add(tile)
    rows = [c[0] for c in comp]
    cols = [c[1] for c in comp]
    return {
        "cells": comp,
        "cell_count": len(comp),
        "min_row": min(rows),
        "max_row": max(rows),
        "min_col": min(cols),
        "max_col": max(cols),
        "adjacent": sorted(adj),
        "status": GAP_PENDING_CHECK if adj else GAP_PENDING_RESURVEY,
    }


def recompute_tile(conn: sqlite3.Connection, tr: int, tc: int,
                   new_missing: set[tuple[int, int]]) -> None:
    """瓦片 (tr, tc) 交图/换交后的局部重算。

    new_missing 为本瓦片新的缺测格集合（瓦片内坐标）。
    只扫描本次上传的格网：受影响的是“在本瓦片内有缺测格”或“沿边与本瓦片
    相邻”的缺测片；这些片连同本瓦片新缺测格一起重新划分连通分量，
    从而实现跨瓦片的合并、拆分与状态变更，其余缺测片保持不动。

    调用方负责事务：本函数先读后写，全部写入与瓦片状态更新落在同一事务，
    任一步失败回滚即保留原状。
    """
    # 1) 受影响的既有缺测片：本瓦片内的 + 沿边相邻的
    affected = {row[0] for row in conn.execute(
        "SELECT DISTINCT gap_id FROM gap_cells WHERE tile_row = ? AND tile_col = ?",
        (tr, tc))}
    affected |= _ring_gap_ids(conn, tr, tc)

    # 2) 受影响片的全部格网单元（全局坐标）：剔除本瓦片旧格，并入新缺测格
    cells: set[tuple[int, int]] = set()
    if affected:
        marks = ",".join("?" * len(affected))
        for gr, gc in conn.execute(
                f"SELECT global_row, global_col FROM gap_cells WHERE gap_id IN ({marks})",
                tuple(affected)):
            if (gr // TILE_SIZE, gc // TILE_SIZE) == (tr, tc):
                continue  # 本瓦片旧缺测格作废，以新格网为准
            cells.add((gr, gc))
    base_r, base_c = tr * TILE_SIZE, tc * TILE_SIZE
    for cr, cc in new_missing:
        cells.add((base_r + cr, base_c + cc))

    # 3) 重新划分连通分量并计算清单条目（本瓦片本次即视为已交）
    undelivered = _undelivered_tiles(conn)
    undelivered.discard((tr, tc))
    new_gaps = [_gap_stats(comp, undelivered)
                for comp in _connected_components(cells)]

    # 4) 写入：先删旧片，再插新片，最后更新瓦片状态（同事务）
    if affected:
        marks = ",".join("?" * len(affected))
        conn.execute(f"DELETE FROM gap_cells WHERE gap_id IN ({marks})", tuple(affected))
        conn.execute(f"DELETE FROM gaps WHERE gap_id IN ({marks})", tuple(affected))
    ts = now_str()
    for g in new_gaps:
        cur = conn.execute(
            """INSERT INTO gaps
               (status, cell_count, min_row, max_row, min_col, max_col,
                adjacent_missing, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (g["status"], g["cell_count"], g["min_row"], g["max_row"],
             g["min_col"], g["max_col"], json.dumps(g["adjacent"]), ts))
        gap_id = cur.lastrowid
        conn.executemany(
            """INSERT INTO gap_cells
               (gap_id, tile_row, tile_col, cell_row, cell_col, global_row, global_col)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [(gap_id, gr // TILE_SIZE, gc // TILE_SIZE,
              gr % TILE_SIZE, gc % TILE_SIZE, gr, gc) for gr, gc in g["cells"]])
    conn.execute(
        """UPDATE tiles SET status = ?, missing_count = ?, delivered_at = ?
           WHERE tile_row = ? AND tile_col = ?""",
        (STATUS_DELIVERED, len(new_missing), ts, tr, tc))


def register_tile(conn: sqlite3.Connection, tr: int, tc: int) -> None:
    """录入应交瓦片；沿边碰到它的既有缺测片改标为“待核”。"""
    if conn.execute("SELECT 1 FROM tiles WHERE tile_row = ? AND tile_col = ?",
                    (tr, tc)).fetchone():
        raise ValueError(f"瓦片 ({tr}, {tc}) 已在应交清单中")
    conn.execute("INSERT INTO tiles (tile_row, tile_col, status) VALUES (?, ?, ?)",
                 (tr, tc, STATUS_EXPECTED))
    undelivered = _undelivered_tiles(conn)
    for gap_id in _ring_gap_ids(conn, tr, tc):
        _refresh_gap_status(conn, gap_id, undelivered)


def _refresh_gap_status(conn: sqlite3.Connection, gap_id: int,
                        undelivered: set[tuple[int, int]]) -> None:
    """按当前应交未交瓦片集合，重算某缺测片的相邻未交瓦片与状态。"""
    adj: set[tuple[int, int]] = set()
    for gr, gc in conn.execute(
            "SELECT global_row, global_col FROM gap_cells WHERE gap_id = ?", (gap_id,)):
        for dr, dc in NEIGHBORS:
            tile = ((gr + dr) // TILE_SIZE, (gc + dc) // TILE_SIZE)
            if tile in undelivered:
                adj.add(tile)
    status = GAP_PENDING_CHECK if adj else GAP_PENDING_RESURVEY
    conn.execute(
        "UPDATE gaps SET status = ?, adjacent_missing = ?, updated_at = ? WHERE gap_id = ?",
        (status, json.dumps(sorted(adj)), now_str(), gap_id))
