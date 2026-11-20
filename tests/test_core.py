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


if __name__ == "__main__":
    unittest.main()
