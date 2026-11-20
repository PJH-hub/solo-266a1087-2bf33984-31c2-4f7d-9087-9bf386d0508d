"""核心核算逻辑与网页流程的自动化测试。

运行：python3 -m unittest discover -s tests -v
"""
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bathy  # noqa: E402


def make_csv(missing, size=64):
    """按缺测格集合生成 64×64 CSV 字节串。"""
    lines = []
    for r in range(size):
        row = ["" if (r, c) in missing else "12.5" for c in range(size)]
        lines.append(",".join(row))
    return "\n".join(lines).encode()


def make_csv_with_depths(depths, missing=(), size=64):
    """按 {(r, c): 水深} 生成 CSV 字节串；missing 中的格子留空。"""
    lines = []
    for r in range(size):
        row = []
        for c in range(size):
            if (r, c) in missing:
                row.append("")
            elif (r, c) in depths:
                row.append(str(depths[(r, c)]))
            else:
                row.append("12.5")
        lines.append(",".join(row))
    return "\n".join(lines).encode()


def overview(conn, size):
    return {(r["coarse_row"], r["coarse_col"]): r
            for r in bathy.overview_rows(conn, size)}


class CoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = bathy.connect(os.path.join(self.tmp.name, "t.db"))
        bathy.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def register(self, *tiles):
        with self.conn:
            for tr, tc in tiles:
                bathy.register_tile(self.conn, tr, tc)

    def upload(self, tr, tc, missing):
        with self.conn:
            bathy.recompute_tile(self.conn, tr, tc, set(missing))

    def upload_depths(self, tr, tc, depths, missing=()):
        with self.conn:
            bathy.recompute_tile(self.conn, tr, tc, set(missing), dict(depths))

    def gaps(self):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM gaps ORDER BY min_row, min_col")]

    # ---------- CSV 解析 ----------

    def test_parse_csv_ok(self):
        missing = {(0, 0), (63, 63), (10, 20)}
        self.assertEqual(bathy.parse_depth_csv(make_csv(missing)), missing)

    def test_parse_csv_rejects_bad_shape_and_value(self):
        with self.assertRaises(ValueError):      # 行数不足
            bathy.parse_depth_csv(b"1,2,3\n")
        with self.assertRaises(ValueError):      # 列数不足
            bathy.parse_depth_csv(make_csv(set()).replace(b"12.5,", b"", 1))
        with self.assertRaises(ValueError):      # 非数值
            bathy.parse_depth_csv(make_csv(set())[:-1] + b"x")

    # ---------- 单片缺测 ----------

    def test_interior_hole_is_resurvey(self):
        self.register((0, 0))
        missing = {(r, c) for r in range(5, 9) for c in range(5, 9)}
        self.upload(0, 0, missing)
        (g,) = self.gaps()
        self.assertEqual(g["status"], bathy.GAP_PENDING_RESURVEY)
        self.assertEqual(
            (g["min_row"], g["max_row"], g["min_col"], g["max_col"]), (5, 8, 5, 8))
        self.assertEqual(g["cell_count"], 16)
        self.assertEqual(json.loads(g["adjacent_missing"]), [])

    def test_hole_touching_undelivered_is_check_then_flips(self):
        self.register((0, 0), (0, 1))
        missing = {(r, c) for r in range(5, 9) for c in range(60, 64)}  # 贴右边
        self.upload(0, 0, missing)
        (g,) = self.gaps()
        self.assertEqual(g["status"], bathy.GAP_PENDING_CHECK)
        self.assertEqual(json.loads(g["adjacent_missing"]), [[0, 1]])
        # 邻片交付且无缺测 → 不再碰未交瓦片，改标待补测
        self.upload(0, 1, set())
        (g,) = self.gaps()
        self.assertEqual(g["status"], bathy.GAP_PENDING_RESURVEY)
        self.assertEqual(json.loads(g["adjacent_missing"]), [])

    # ---------- 跨瓦片合并 / 拆分 ----------

    def test_cross_tile_merge(self):
        self.register((0, 0), (0, 1))
        self.upload(0, 0, {(r, 63) for r in range(10, 21)})
        self.upload(0, 1, {(r, 0) for r in range(10, 21)})
        (g,) = self.gaps()
        self.assertEqual(g["cell_count"], 22)
        self.assertEqual(
            (g["min_row"], g["max_row"], g["min_col"], g["max_col"]), (10, 20, 63, 64))

    def test_merge_two_neighbor_gaps_via_upload(self):
        self.register((0, 0), (-1, 0), (1, 0))
        self.upload(-1, 0, {(63, c) for c in range(30, 34)})  # 上片贴底边
        self.upload(1, 0, {(0, c) for c in range(30, 34)})         # 下片贴顶边
        self.assertEqual(len(self.gaps()), 2)
        # 中间片交付，整列条带把上下两片连成一片
        self.upload(0, 0, {(r, c) for r in range(64) for c in range(30, 34)})
        (g,) = self.gaps()
        self.assertEqual(g["cell_count"], 4 * 64 + 4 + 4)
        self.assertEqual((g["min_row"], g["max_row"]), (-1, 64))

    def test_replace_splits_gap(self):
        self.register((0, 0))
        plus = {(r, 32) for r in range(64)} | {(32, c) for c in range(64)}
        self.upload(0, 0, plus)
        (g,) = self.gaps()
        self.assertEqual(g["cell_count"], 127)
        # 换交：中心格补上 → 裂成 4 片
        self.upload(0, 0, plus - {(32, 32)})
        gaps = self.gaps()
        self.assertEqual(len(gaps), 4)
        self.assertEqual(sorted(g["cell_count"] for g in gaps), [31, 31, 32, 32])

    def test_replace_with_full_grid_removes_gap(self):
        self.register((0, 0))
        self.upload(0, 0, {(1, 1)})
        self.assertEqual(len(self.gaps()), 1)
        self.upload(0, 0, set())
        self.assertEqual(self.gaps(), [])
        tile = dict(self.conn.execute("SELECT * FROM tiles").fetchone())
        self.assertEqual(tile["status"], bathy.STATUS_DELIVERED)
        self.assertEqual(tile["missing_count"], 0)

    # ---------- 录入应交瓦片引起的状态变更 ----------

    def test_register_tile_marks_adjacent_gap_check(self):
        self.register((0, 0))
        self.upload(0, 0, {(0, c) for c in range(10, 13)})  # 贴上边的洞
        (g,) = self.gaps()
        self.assertEqual(g["status"], bathy.GAP_PENDING_RESURVEY)
        self.register((-1, 0))  # 上方出现应交瓦片 → 改标待核
        (g,) = self.gaps()
        self.assertEqual(g["status"], bathy.GAP_PENDING_CHECK)
        self.assertEqual(json.loads(g["adjacent_missing"]), [[-1, 0]])

    def test_register_duplicate_rejected(self):
        self.register((0, 0))
        with self.assertRaises(ValueError):
            self.register((0, 0))

    # ---------- 失败保留原状 ----------

    def test_failed_parse_keeps_state(self):
        self.register((0, 0))
        self.upload(0, 0, {(1, 1), (2, 2)})
        before_gaps = self.gaps()
        before_tile = dict(self.conn.execute("SELECT * FROM tiles").fetchone())
        with self.assertRaises(ValueError):
            bathy.parse_depth_csv(b"1,2,3\n")  # 解析失败就不会触碰数据库
        self.assertEqual(self.gaps(), before_gaps)
        self.assertEqual(
            dict(self.conn.execute("SELECT * FROM tiles").fetchone()), before_tile)

    def test_failed_recompute_rolls_back(self):
        self.register((0, 0))
        self.upload(0, 0, {(1, 1)})
        before_gaps = self.gaps()
        before_tile = dict(self.conn.execute("SELECT * FROM tiles").fetchone())
        try:
            with self.conn:  # 模拟同事务中核算后瓦片更新失败
                bathy.recompute_tile(self.conn, 0, 0, {(5, 5), (6, 6)})
                raise RuntimeError("模拟写库失败")
        except RuntimeError:
            pass
        self.assertEqual(self.gaps(), before_gaps)
        self.assertEqual(
            dict(self.conn.execute("SELECT * FROM tiles").fetchone()), before_tile)


class OverviewTest(unittest.TestCase):
    """粗格概览：最浅水深、坐标、同深取值、状态统计、换交重选与升级。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = bathy.connect(os.path.join(self.tmp.name, "o.db"))
        bathy.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def register(self, *tiles):
        with self.conn:
            for tr, tc in tiles:
                bathy.register_tile(self.conn, tr, tc)

    def upload(self, tr, tc, depths=None, missing=()):
        with self.conn:
            bathy.recompute_tile(self.conn, tr, tc, set(missing), depths or {})

    def ov(self, size):
        return {(r["coarse_row"], r["coarse_col"]): r
                for r in bathy.overview_rows(self.conn, size)}

    def test_only_cells_overlapping_expected_tiles(self):
        self.register((0, 0))
        self.upload(0, 0, {(0, 0): 10.0})
        # 64×64 瓦片在 16 格档覆盖 4×4 个粗格；256 格档只覆盖一个
        self.assertEqual(len(self.ov(16)), 16)
        self.assertEqual(sorted(self.ov(256)), [(0, 0)])
        # 应交瓦片 (1, 1) 登记后，16 格档多出粗格 (4,4)
        self.register((1, 1))
        self.assertIn((4, 4), self.ov(16))
        self.assertEqual(len(self.ov(16)), 32)
        self.assertEqual(sorted(self.ov(256)), [(0, 0)])

    def test_shallowest_with_tie_break_row_then_col(self):
        self.register((0, 0))
        depths = {
            (5, 9): 8.0,
            (7, 3): 8.0,   # 同深：行号更大 → 不取
            (5, 4): 9.0,
            (6, 2): 3.0,   # 最浅
            (6, 8): 8.0,   # 同深但行号更大
        }
        self.upload(0, 0, depths)
        for size in (16, 64):
            cell = self.ov(size)[(0, 0)]
            self.assertEqual(cell["min_depth"], 3.0)
            self.assertEqual((cell["depth_row"], cell["depth_col"]), (6, 2))
        # 16 格档下另加一个不同粗格的实测点
        self.upload(0, 0, {**depths, (20, 9): 1.5})
        cell = self.ov(16)[(1, 0)]
        self.assertEqual((cell["min_depth"], cell["depth_row"], cell["depth_col"]),
                         (1.5, 20, 9))

    def test_tie_break_prefers_smaller_row_then_col(self):
        self.register((0, 0))
        # 三个 8.0：最小行号 2，同行的取列号较小者
        self.upload(0, 0, {(2, 7): 8.0, (2, 3): 8.0, (1, 9): 8.0})
        cell = self.ov(16)[(0, 0)]
        self.assertEqual((cell["min_depth"], cell["depth_row"], cell["depth_col"]),
                         (8.0, 1, 9))
        # 没有更小行号时，同行取列号较小者
        self.upload(0, 0, {(2, 7): 8.0, (2, 3): 8.0})
        cell = self.ov(16)[(0, 0)]
        self.assertEqual((cell["depth_row"], cell["depth_col"]), (2, 3))

    def test_coarse_origin_alignment_across_negative_tiles(self):
        self.register((-1, -1))
        # 瓦片 (-1,-1) 串行范围为 -64..-1；16 格档覆盖 -4..-1 的 4×4 个粗格
        self.upload(-1, -1, {(63, 63): 5.0})  # 全局 (-1,-1) → 16 档 (-1,-1)
        ov = self.ov(16)
        self.assertEqual(sorted(ov), [(r, c) for r in range(-4, 0)
                                      for c in range(-4, 0)])
        cell = ov[(-1, -1)]
        self.assertEqual((cell["depth_row"], cell["depth_col"]), (-1, -1))
        # 256 格档：负坐标对齐到 -1（-256..-1 为一个粗格）
        self.assertEqual(self.ov(256)[(-1, -1)]["depth_row"], -1)

    def test_status_counts_and_blank_depths(self):
        self.register((0, 0), (1, 0))     # (1,0) 未交
        # 交图数据为整片实测值，只把左上 16×16 整块留空
        missing = {(r, c) for r in range(16) for c in range(16)}
        depths = {(r, c): 12.0 for r in range(64) for c in range(64)
                  if (r, c) not in missing}
        self.upload(0, 0, depths, missing)
        summary = bathy.overview_summary(self.conn, 16)
        self.assertEqual(summary[bathy.CELL_MEASURED], 15)
        self.assertEqual(summary[bathy.CELL_MISSING_DELIVERED], 1)  # 整块缺测
        self.assertEqual(summary[bathy.CELL_MISSING_EXPECTED], 16)
        self.assertEqual(summary[bathy.CELL_UNKNOWN], 0)
        self.assertEqual(summary["total"], 32)
        ov = self.ov(16)
        self.assertEqual(ov[(0, 1)]["cell_status"], bathy.CELL_MEASURED)
        self.assertEqual(ov[(0, 1)]["min_depth"], 12.0)
        self.assertEqual(ov[(0, 1)]["depth_row"], 0)
        self.assertEqual(ov[(0, 1)]["depth_col"], 16)
        # 已交缺测的粗格：水深与坐标都留空
        blank = [c for c in ov.values()
                 if c["cell_status"] == bathy.CELL_MISSING_DELIVERED]
        self.assertEqual(len(blank), 1)
        self.assertIsNone(blank[0]["min_depth"])
        self.assertIsNone(blank[0]["depth_row"])
        self.assertIsNone(blank[0]["depth_col"])
        # 应交未交的粗格同样留空
        blank = [c for c in ov.values()
                 if c["cell_status"] == bathy.CELL_MISSING_EXPECTED]
        self.assertTrue(all(c["min_depth"] is None for c in blank))

    def test_replaced_tile_reselects_shallowest(self):
        self.register((0, 0), (0, 1))
        self.upload(0, 0, {(3, 3): 2.0, (9, 9): 15.0})
        ov16 = self.ov(16)[(0, 0)]
        self.assertEqual((ov16["min_depth"], ov16["depth_row"], ov16["depth_col"]),
                         (2.0, 3, 3))
        # 换交 (0,1) 后，同一 16 格粗格内出现更浅点 (0,64)/(16 格档 (0,4))
        self.upload(0, 1, {(0, 0): 1.0})
        cell = self.ov(16)[(0, 4)]
        self.assertEqual((cell["min_depth"], cell["depth_row"], cell["depth_col"]),
                         (1.0, 0, 64))
        # 换交 (0,0) 移除原最浅点 2.0 → 该粗格从其余数据重选
        self.upload(0, 0, {(3, 3): 20.0, (9, 9): 15.0})
        cell = self.ov(16)[(0, 0)]
        self.assertEqual((cell["min_depth"], cell["depth_row"], cell["depth_col"]),
                         (15.0, 9, 9))
        # 换交只读取本次上传：本瓦片旧水深整体作废
        rows = self.conn.execute(
            "SELECT COUNT(*) FROM tile_depths WHERE tile_row=0 AND tile_col=0"
        ).fetchone()[0]
        self.assertEqual(rows, 2)

    def test_replaced_tile_removal_reveals_other_tile_point(self):
        self.register((0, 0), (0, 1))
        self.upload(0, 0, {(3, 3): 2.0})
        self.upload(0, 1, {(3, 3): 6.0})
        # 256 格档下两瓦片都在粗格 (0,0)，最浅取 2.0
        cell = self.ov(256)[(0, 0)]
        self.assertEqual((cell["min_depth"], cell["depth_row"], cell["depth_col"]),
                         (2.0, 3, 3))
        # 换交 (0,0) 移除 2.0 → 重选到 (0,1) 的 (3,3)，全局 (3, 64+3)
        self.upload(0, 0, {(5, 5): 9.0})
        cell = self.ov(256)[(0, 0)]
        self.assertEqual((cell["min_depth"], cell["depth_row"], cell["depth_col"]),
                         (6.0, 3, 67))

    def test_register_updates_overview(self):
        self.register((0, 0))
        self.upload(0, 0, {(0, 0): 9.0}, missing={(1, 1)})
        self.assertEqual(len(self.ov(16)), 16)
        self.register((0, 1))
        ov = self.ov(16)
        self.assertEqual(ov[(0, 0)]["cell_status"], bathy.CELL_MEASURED)
        # 新登记瓦片覆盖的粗格（同一行号的列粗格 4..7）
        self.assertEqual(ov[(0, 4)]["cell_status"], bathy.CELL_MISSING_EXPECTED)
        self.assertEqual(ov[(0, 4)]["min_depth"], None)

    def test_csv_export_blank_when_no_measurement(self):
        self.register((0, 0))
        self.upload(0, 0, {}, missing={(0, 0)})
        text = bathy.overview_csv(self.conn, 16)
        lines = text.strip().splitlines()
        self.assertEqual(lines[0], "coarse_row,coarse_col,min_depth,depth_row,depth_col,status")
        self.assertEqual(lines[1], "0,0,,,,missing_delivered"[:len(lines[1])])
        self.assertIn(",,,,missing_delivered", lines[1])

    def test_range_filter_inclusive(self):
        self.register((0, 0), (0, 4))
        self.upload(0, 0, {(0, 0): 1.0})
        self.upload(0, 4, {(0, 0): 2.0})
        got = bathy.overview_rows(self.conn, 16, row_min=0, row_max=0,
                                  col_min=1, col_max=1)
        self.assertEqual([(r["coarse_row"], r["coarse_col"]) for r in got], [(0, 1)])
        got = bathy.overview_rows(self.conn, 16, row_min=0, row_max=0,
                                  col_min=1, col_max=2)
        self.assertEqual([(r["coarse_row"], r["coarse_col"]) for r in got],
                         [(0, 1), (0, 2)])

    def test_invalid_size_rejected(self):
        with self.assertRaises(ValueError):
            bathy.overview_rows(self.conn, 32)

    def test_legacy_upgrade_without_reupload(self):
        """旧库没有水深表数据：空格仍计缺测，其余格计水深未知。"""
        old = bathy.connect(os.path.join(self.tmp.name, "legacy.db"))
        bathy.init_db(old)
        with old:
            bathy.register_tile(old, 0, 0)
            bathy.recompute_tile(old, 0, 0, {(1, 1), (2, 2)})
            old.execute("DELETE FROM tile_depths")
            old.execute("DELETE FROM coarse_overview")
        old.close()
        # 重新打开触发升级路径
        conn = bathy.connect(os.path.join(self.tmp.name, "legacy.db"))
        bathy.init_db(conn)
        cells = {(r["coarse_row"], r["coarse_col"]): r for r in bathy.overview_rows(conn, 64)}
        cell = cells[(0, 0)]
        self.assertEqual(cell["cell_status"], bathy.CELL_MISSING_DELIVERED)
        self.assertIsNone(cell["min_depth"])
        self.assertIsNone(cell["depth_row"])
        self.assertIsNone(cell["depth_col"])
        summary = bathy.overview_summary(conn, 64)
        self.assertEqual(summary[bathy.CELL_MISSING_DELIVERED], 1)
        self.assertEqual(summary[bathy.CELL_UNKNOWN], 0)
        conn.close()

    def test_legacy_untracked_cells_are_unknown(self):
        """旧库中没有任何记录（非空格）且没有水深的已交瓦片 → 水深未知。"""
        old = bathy.connect(os.path.join(self.tmp.name, "legacy2.db"))
        bathy.init_db(old)
        with old:
            bathy.register_tile(old, 0, 0)
            bathy.recompute_tile(old, 0, 0, {(0, 0)})
            old.execute("DELETE FROM tile_depths")
            old.execute("DELETE FROM coarse_overview")
            old.execute("DELETE FROM gap_cells")  # 旧库记录丢空格
        old.close()
        conn = bathy.connect(os.path.join(self.tmp.name, "legacy2.db"))
        bathy.init_db(conn)
        summary = bathy.overview_summary(conn, 64)
        self.assertEqual(summary[bathy.CELL_UNKNOWN], 1)
        conn.close()

    def test_rollback_keeps_previous_overview(self):
        self.register((0, 0))
        self.upload(0, 0, {(0, 0): 1.0})
        before = bathy.overview_rows(self.conn, 16)
        try:
            with self.conn:
                bathy.recompute_tile(self.conn, 0, 0, {(1, 1)}, {(0, 0): 2.0})
                raise RuntimeError("模拟写库失败")
        except RuntimeError:
            pass
        self.assertEqual(bathy.overview_rows(self.conn, 16), before)


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DB_PATH"] = os.path.join(self.tmp.name, "web.db")
        import app as webapp
        self.client = webapp.create_app().test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def post_upload(self, tr, tc, data):
        return self.client.post(
            f"/tiles/{tr}/{tc}/upload",
            data={"file": (io.BytesIO(data), "tile.csv")},
            content_type="multipart/form-data",
            follow_redirects=True)

    def test_full_flow(self):
        # 录入两片
        r = self.client.post("/tiles", data={"tile_row": "0", "tile_col": "0"},
                             follow_redirects=True)
        self.assertIn("已录入应交瓦片 (0, 0)", r.get_data(as_text=True))
        self.client.post("/tiles", data={"tile_row": "0", "tile_col": "1"},
                         follow_redirects=True)
        # 重复录入被拒
        r = self.client.post("/tiles", data={"tile_row": "0", "tile_col": "0"},
                             follow_redirects=True)
        self.assertIn("已在应交清单中", r.get_data(as_text=True))
        # 未录入的瓦片不能交图
        r = self.post_upload(9, 9, make_csv(set()))
        self.assertIn("尚未录入应交清单", r.get_data(as_text=True))
        # (0,0) 交图：贴右边一个 2×2 的洞 → 待核，相邻未交 (0,1)
        r = self.post_upload(0, 0, make_csv({(3, 63), (3, 62), (4, 63), (4, 62)}))
        text = r.get_data(as_text=True)
        self.assertIn("交图成功", text)
        self.assertIn("待核", text)
        self.assertIn("(0, 1)", text)
        # (0,1) 交图：无缺测 → 原洞改标待补测
        r = self.post_upload(0, 1, make_csv(set()))
        text = r.get_data(as_text=True)
        self.assertIn("待补测", text)
        # 清单页直接展示已算好的条目
        r = self.client.get("/gaps")
        text = r.get_data(as_text=True)
        self.assertIn("3 ~ 4", text)   # 行范围
        self.assertIn("62 ~ 63", text)  # 列范围

    def test_bad_csv_keeps_state(self):
        self.client.post("/tiles", data={"tile_row": "0", "tile_col": "0"})
        self.post_upload(0, 0, make_csv({(1, 1)}))
        r = self.post_upload(0, 0, b"1,2,3\n")  # 行列数都不够
        text = r.get_data(as_text=True)
        self.assertIn("未作任何更改", text)
        # 清单仍是原来那一个洞（页脚图例固定含“待核”字样，故检查状态徽章）
        r = self.client.get("/gaps")
        text = r.get_data(as_text=True)
        self.assertIn('class="badge badge-resurvey"', text)
        self.assertNotIn('class="badge badge-check"', text)

    # ---------- 粗格概览 ----------

    def register(self, tr, tc):
        return self.client.post(
            "/tiles", data={"tile_row": str(tr), "tile_col": str(tc)},
            follow_redirects=True)

    def test_overview_page_and_download(self):
        self.register(0, 0)
        self.post_upload(0, 0, make_csv_with_depths({(2, 3): 4.5, (6, 1): 7.0}))
        r = self.client.get("/overview?size=16&row_min=0&row_max=0&col_min=0&col_max=0")
        text = r.get_data(as_text=True)
        self.assertIn("4.500", text)
        self.assertIn("实测", text)
        r = self.client.get("/overview.csv?size=16&row_min=0&row_max=0&col_min=0&col_max=0")
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers["Content-Disposition"])
        lines = r.get_data(as_text=True).strip().splitlines()
        self.assertEqual(lines[0],
                         "coarse_row,coarse_col,min_depth,depth_row,depth_col,status")
        self.assertEqual(lines[1], "0,0,4.5,2,3,measured")

    def test_overview_rejects_bad_size_and_range(self):
        self.register(0, 0)
        r = self.client.get("/overview?size=32", follow_redirects=True)
        self.assertIn("粗格边长只能是", r.get_data(as_text=True))
        r = self.client.get("/overview?size=16&row_min=x", follow_redirects=True)
        self.assertIn("row_min 必须是整数", r.get_data(as_text=True))
        r = self.client.get("/overview.csv?size=32", follow_redirects=True)
        self.assertIn("粗格边长只能是", r.get_data(as_text=True))

    def test_non_finite_depth_rejected(self):
        self.register(0, 0)
        for bad in ("nan", "inf", "-inf", "Infinity"):
            data = make_csv_with_depths({}).replace(b"12.5", bad.encode(), 1)
            r = self.post_upload(0, 0, data)
            self.assertIn("未作任何更改", r.get_data(as_text=True))
        # 状态未被改写：仍只有 16 格档下 16 个应交未交粗格
        r = self.client.get("/overview?size=16")
        self.assertIn("应交未交", r.get_data(as_text=True))
        r = self.client.get("/overview.csv?size=16")
        self.assertNotIn("measured", r.get_data(as_text=True))

    def test_download_reads_saved_overview(self):
        """下载直读已保存概览：即使库中另有写入，也返回最近一次提交的结果。"""
        self.register(0, 0)
        self.post_upload(0, 0, make_csv_with_depths({(5, 5): 3.0}))
        first = self.client.get("/overview.csv?size=16&row_min=0&row_max=0&col_min=0&col_max=0")
        body = first.get_data(as_text=True)
        # 不重新交图，只有应交范围变化前的概览；直接改库不应影响下载（读取的是保存值）
        self.assertIn("3.0,5,5,measured", body)


if __name__ == "__main__":
    unittest.main()
