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
import math
import sqlite3
from datetime import datetime

TILE_SIZE = 64

# 小比例尺水深图粗格档位（见方格数）
COARSE_SIZES = (16, 64, 256)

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

-- 交图时保存的实测水深（全局格网坐标），换交时整体替换该瓦片。
-- 旧库升级后此表对既有瓦片为空，那些非空格即“水深未知”。
CREATE TABLE IF NOT EXISTS tile_depths (
    tile_row INTEGER NOT NULL,
    tile_col INTEGER NOT NULL,
    global_row INTEGER NOT NULL,
    global_col INTEGER NOT NULL,
    depth    REAL NOT NULL,
    PRIMARY KEY (tile_row, tile_col, global_row, global_col)
);

CREATE INDEX IF NOT EXISTS idx_tile_depths_global ON tile_depths(global_row, global_col);

-- 按粗格算好的概览：只保存与应交瓦片重叠的粗格。
-- 每格给出最浅实测水深及其全局格网坐标；无实测时两者为 NULL。
CREATE TABLE IF NOT EXISTS coarse_overview (
    coarse_size INTEGER NOT NULL,
    coarse_row  INTEGER NOT NULL,
    coarse_col  INTEGER NOT NULL,
    min_depth   REAL,
    depth_row   INTEGER,
    depth_col   INTEGER,
    cell_status TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (coarse_size, coarse_row, coarse_col)
);
"""

# 粗格状态
CELL_MEASURED = "measured"                # 实测
CELL_MISSING_DELIVERED = "missing_delivered"   # 已交缺测
CELL_MISSING_EXPECTED = "missing_expected"     # 应交未交
CELL_UNKNOWN = "unknown"                  # 水深未知

CELL_STATUS_LABELS = {
    CELL_MEASURED: "实测",
    CELL_MISSING_DELIVERED: "已交缺测",
    CELL_MISSING_EXPECTED: "应交未交",
    CELL_UNKNOWN: "水深未知",
}


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # 写入期间读请求仍可见旧快照
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # 旧库升级：已交瓦片没有保存的水深格网，无需重传。按既有 gap_cells 生成
    # 各档概览（原先记录的空格计“已交缺测”，其余格计“水深未知”）。
    has_tiles = conn.execute("SELECT 1 FROM tiles LIMIT 1").fetchone() is not None
    has_overview = conn.execute(
        "SELECT 1 FROM coarse_overview LIMIT 1").fetchone() is not None
    if has_tiles and not has_overview:
        rebuild_overview(conn)
    conn.commit()


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- CSV 解析

def parse_depth_values(data: bytes) -> dict[tuple[int, int], float]:
    """解析 64×64 水深 CSV，返回实测水深 {(cell_row, cell_col): depth}。

    空单元格表示缺测，不计入返回值；非空单元格必须是有限数值。
    任何格式错误都抛出 ValueError，调用方据此保留原状、不写库。
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"文件不是有效的 UTF-8 编码：{exc}") from exc
    rows = [row for row in csv.reader(io.StringIO(text)) if row]  # 跳过空行
    if len(rows) != TILE_SIZE:
        raise ValueError(f"应为 {TILE_SIZE} 行，实际 {len(rows)} 行")
    measured: dict[tuple[int, int], float] = {}
    for i, row in enumerate(rows):
        if len(row) != TILE_SIZE:
            raise ValueError(f"第 {i + 1} 行应为 {TILE_SIZE} 列，实际 {len(row)} 列")
        for j, raw in enumerate(row):
            value = raw.strip()
            if not value:
                continue
            try:
                depth = float(value)
            except ValueError as exc:
                raise ValueError(
                    f"第 {i + 1} 行第 {j + 1} 列不是有效水深数值：{value!r}"
                ) from exc
            if not math.isfinite(depth):
                raise ValueError(
                    f"第 {i + 1} 行第 {j + 1} 列不是有限水深数值：{value!r}")
            measured[(i, j)] = depth
    return measured


def missing_cells(measured: dict[tuple[int, int], float]) -> set[tuple[int, int]]:
    """由实测格集合推出缺测格集合（瓦片内坐标）。"""
    return {(r, c) for r in range(TILE_SIZE) for c in range(TILE_SIZE)
            if (r, c) not in measured}


def parse_depth_csv(data: bytes) -> set[tuple[int, int]]:
    """解析 64×64 水深 CSV，返回缺测格集合 {(cell_row, cell_col)}。

    空单元格表示缺测；非空单元格必须是有限数值。
    任何格式错误都抛出 ValueError，调用方据此保留原状、不写库。
    """
    return missing_cells(parse_depth_values(data))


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
                   new_missing: set[tuple[int, int]],
                   measured: dict[tuple[int, int], float] | None = None) -> None:
    """瓦片 (tr, tc) 交图/换交后的局部重算。

    new_missing 为本瓦片新的缺测格集合（瓦片内坐标）。
    measured 为本次上传的实测水深（瓦片内坐标）；换交时整体替换该瓦片的旧水深，
    因此若原最浅点被移除，概览会从其余瓦片中重新选取。
    只扫描本次上传的格网：受影响的是“在本瓦片内有缺测格”或“沿边与本瓦片
    相邻”的缺测片；这些片连同本瓦片新缺测格一起重新划分连通分量，
    从而实现跨瓦片的合并、拆分与状态变更，其余缺测片保持不动。

    交图状态、缺测清单与各档概览一起写入；调用方负责事务，任一步失败回滚
    即全部保留原状。
    """
    # 0) 本次上传即该瓦片的全量数据：旧水深整体作废
    conn.execute("DELETE FROM tile_depths WHERE tile_row = ? AND tile_col = ?", (tr, tc))
    base_r, base_c = tr * TILE_SIZE, tc * TILE_SIZE
    if measured:
        conn.executemany(
            """INSERT INTO tile_depths
               (tile_row, tile_col, global_row, global_col, depth)
               VALUES (?, ?, ?, ?, ?)""",
            [(tr, tc, base_r + cr, base_c + cc, depth)
             for (cr, cc), depth in measured.items()])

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
    for cr, cc in new_missing:
        cells.add((base_r + cr, base_c + cc))

    # 3) 重新划分连通分量并计算清单条目（本瓦片本次即视为已交）
    undelivered = _undelivered_tiles(conn)
    undelivered.discard((tr, tc))
    new_gaps = [_gap_stats(comp, undelivered)
                for comp in _connected_components(cells)]

    # 4) 写入：先删旧片，再插新片，随后更新瓦片状态与各档概览（同事务）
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
    rebuild_overview(conn)


def register_tile(conn: sqlite3.Connection, tr: int, tc: int) -> None:
    """录入应交瓦片；沿边碰到它的既有缺测片改标为“待核”，各档概览随之更新。"""
    if conn.execute("SELECT 1 FROM tiles WHERE tile_row = ? AND tile_col = ?",
                    (tr, tc)).fetchone():
        raise ValueError(f"瓦片 ({tr}, {tc}) 已在应交清单中")
    conn.execute("INSERT INTO tiles (tile_row, tile_col, status) VALUES (?, ?, ?)",
                 (tr, tc, STATUS_EXPECTED))
    undelivered = _undelivered_tiles(conn)
    for gap_id in _ring_gap_ids(conn, tr, tc):
        _refresh_gap_status(conn, gap_id, undelivered)
    rebuild_overview(conn)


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


# ---------------------------------------------------------------- 粗格概览

def _tile_coarse_span(tile_index: int, size: int) -> tuple[int, int]:
    """瓦片在某一粗格档位上覆盖的粗格下标范围（含两端）。

    粗格以全局原点对齐：粗格下标 = 全局格网坐标 // 粗格边长。
    """
    start = tile_index * TILE_SIZE
    end = start + TILE_SIZE - 1
    return start // size, end // size


def _overview_cells(tiles: list[tuple[int, int, str]],
                    size: int) -> set[tuple[int, int]]:
    """与任一应交瓦片（含已交）重叠的粗格集合。"""
    cells: set[tuple[int, int]] = set()
    for tr, tc, _status in tiles:
        r0, r1 = _tile_coarse_span(tr, size)
        c0, c1 = _tile_coarse_span(tc, size)
        for cr in range(r0, r1 + 1):
            for cc in range(c0, c1 + 1):
                cells.add((cr, cc))
    return cells


def _compute_overview(conn: sqlite3.Connection, size: int,
                      tiles: list[tuple[int, int, str]], ts: str) -> list[tuple]:
    """算出某一档的全部概览行（不写库）。

    每个粗格的状态按以下优先级取一：
      实测 > 应交未交 > 已交缺测 > 水深未知。
    即：有实测即“实测”；否则只要该粗格有部分落在应交未交的瓦片上，
    整格都还不能定，记“应交未交”；全部覆盖瓦片均已交付时，有记录的空格
    记“已交缺测”，没有记录（旧库升级、未保存水深）的格记“水深未知”。
    最浅水深只在“实测”格上给出；同深先取全局行号较小者，再比列号。
    """
    cells = _overview_cells(tiles, size)
    if not cells:
        return []

    best: dict[tuple[int, int], tuple[float, int, int]] = {}
    missing_delivered: set[tuple[int, int]] = set()
    expected: set[tuple[int, int]] = set()

    # 实测点：按 (水深, 全局行, 全局列) 取最小，天然满足同深先比行再比列
    for gr, gc, depth in conn.execute(
            "SELECT global_row, global_col, depth FROM tile_depths"):
        key = (gr // size, gc // size)
        if key not in cells:
            continue
        cand = (depth, gr, gc)
        current = best.get(key)
        if current is None or cand < current:
            best[key] = cand

    # 已交缺测：交图时记录下来的空格
    for gr, gc in conn.execute(
            "SELECT global_row, global_col FROM gap_cells"):
        key = (gr // size, gc // size)
        if key in cells:
            missing_delivered.add(key)

    # 应交未交：尚未交付的瓦片覆盖到的粗格
    for tr, tc, status in tiles:
        if status != STATUS_EXPECTED:
            continue
        r0, r1 = _tile_coarse_span(tr, size)
        c0, c1 = _tile_coarse_span(tc, size)
        for cr in range(r0, r1 + 1):
            for cc in range(c0, c1 + 1):
                if (cr, cc) in cells:
                    expected.add((cr, cc))

    rows: list[tuple] = []
    for cr, cc in sorted(cells):
        hit = best.get((cr, cc))
        if hit is not None:
            depth, gr, gc = hit
            status = CELL_MEASURED
            rows.append((size, cr, cc, depth, gr, gc, status, ts))
        elif (cr, cc) in expected:
            rows.append((size, cr, cc, None, None, None,
                         CELL_MISSING_EXPECTED, ts))
        elif (cr, cc) in missing_delivered:
            rows.append((size, cr, cc, None, None, None,
                         CELL_MISSING_DELIVERED, ts))
        else:
            rows.append((size, cr, cc, None, None, None, CELL_UNKNOWN, ts))
    return rows


def rebuild_overview(conn: sqlite3.Connection) -> None:
    """按当前交图状态、缺测清单与已保存水深重算全部档位的概览。

    调用方负责事务：三档概览与交图状态、缺测清单同事务提交；
    任一步失败回滚，三档概览都保留原状。旧库升级后在 init_db 中调用一次
    即可按既有 gap_cells 生成概览，无需重新上传瓦片。
    """
    tiles = [(row[0], row[1], row[2]) for row in conn.execute(
        "SELECT tile_row, tile_col, status FROM tiles ORDER BY tile_row, tile_col")]
    ts = now_str()
    all_rows: list[tuple] = []
    for size in COARSE_SIZES:
        all_rows.extend(_compute_overview(conn, size, tiles, ts))

    conn.execute("DELETE FROM coarse_overview")
    if all_rows:
        conn.executemany(
            """INSERT INTO coarse_overview
               (coarse_size, coarse_row, coarse_col, min_depth, depth_row,
                depth_col, cell_status, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            all_rows)


def validate_coarse_size(size: int) -> int:
    if size not in COARSE_SIZES:
        raise ValueError(f"粗格边长只能是 {'、'.join(map(str, COARSE_SIZES))} 格")
    return size


def overview_rows(conn: sqlite3.Connection, size: int,
                  row_min: int | None = None, row_max: int | None = None,
                  col_min: int | None = None, col_max: int | None = None
                  ) -> list[dict]:
    """直读已保存的概览，按粗格行列范围（含两端）筛选。"""
    validate_coarse_size(size)
    sql = ["SELECT coarse_row, coarse_col, min_depth, depth_row, depth_col,",
           "       cell_status, updated_at FROM coarse_overview WHERE coarse_size = ?"]
    params: list = [size]
    for column, value, op in (("coarse_row", row_min, ">="),
                              ("coarse_row", row_max, "<="),
                              ("coarse_col", col_min, ">="),
                              ("coarse_col", col_max, "<=")):
        if value is not None:
            sql.append(f" AND {column} {op} ?")
            params.append(value)
    sql.append(" ORDER BY coarse_row, coarse_col")
    return [dict(row) for row in conn.execute("".join(sql), tuple(params))]


def overview_summary(conn: sqlite3.Connection, size: int) -> dict:
    """按状态统计某一档已保存概览的粗格格数。"""
    validate_coarse_size(size)
    counts = {status: 0 for status in CELL_STATUS_LABELS}
    for status, n in conn.execute(
            "SELECT cell_status, COUNT(*) FROM coarse_overview"
            " WHERE coarse_size = ? GROUP BY cell_status", (size,)):
        if status in counts:
            counts[status] = n
    counts["total"] = sum(counts.values())
    return counts


OVERVIEW_CSV_HEADER = (
    "coarse_row", "coarse_col", "min_depth", "depth_row", "depth_col", "status")


def overview_csv(conn: sqlite3.Connection, size: int,
                 row_min: int | None = None, row_max: int | None = None,
                 col_min: int | None = None, col_max: int | None = None) -> str:
    """把已保存的概览导出为 CSV 文本（含表头）。

    没有实测的粗格，水深与全局坐标三列均为空。
    """
    rows = overview_rows(conn, size, row_min, row_max, col_min, col_max)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(OVERVIEW_CSV_HEADER)
    for row in rows:
        writer.writerow([
            row["coarse_row"],
            row["coarse_col"],
            "" if row["min_depth"] is None else str(row["min_depth"]),
            "" if row["depth_row"] is None else row["depth_row"],
            "" if row["depth_col"] is None else row["depth_col"],
            row["cell_status"],
        ])
    return buf.getvalue()
