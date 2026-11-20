"""测深成果分片交付质检 —— Flask 网页层。

页面：
  /tiles                应交瓦片清单 + 录入应交瓦片
  /tiles/<r>/<c>/upload 按坐标交图 / 换交（上传 64×64 水深 CSV）
  /gaps                 缺测片清单（直接读取已算好的清单）

核算期间的并发约定：
  * 写操作（录入、交图）经全局锁串行，且“交图状态 + 缺测片清单”在同一事务提交；
  * 读清单不加锁，SQLite WAL 下读到的始终是最近一次提交成功的清单，
    即核算期间仍可查原清单，失败时两者都保留原状。
"""
import json
import os
import threading

from flask import Flask, flash, g, redirect, render_template, request, url_for

import bathy


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "bathy-dev-secret")
    # 64×64 的 CSV 很小，限制 4MB 足够
    app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024

    db_path = os.environ.get("DB_PATH", "bathy.db")
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = bathy.connect(db_path)
    bathy.init_db(conn)
    conn.close()

    write_lock = threading.Lock()  # 串行化录入/交图引发的核算；读清单不加锁

    def get_db():
        if "db" not in g:
            g.db = bathy.connect(db_path)
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    @app.context_processor
    def inject_labels():
        return {
            "GAP_LABELS": bathy.GAP_STATUS_LABELS,
            "TILE_LABELS": bathy.TILE_STATUS_LABELS,
            "CELL_LABELS": bathy.CELL_STATUS_LABELS,
        }

    @app.route("/")
    def index():
        return redirect(url_for("gaps"))

    # ---------------- 应交瓦片 ----------------

    @app.route("/tiles")
    def tiles():
        rows = get_db().execute(
            "SELECT * FROM tiles ORDER BY tile_row, tile_col").fetchall()
        return render_template("tiles.html", tiles=rows)

    @app.route("/tiles", methods=["POST"])
    def add_tile():
        try:
            tr = int(request.form.get("tile_row", "").strip())
            tc = int(request.form.get("tile_col", "").strip())
        except ValueError:
            flash("瓦片行列坐标必须是整数", "error")
            return redirect(url_for("tiles"))
        conn = get_db()
        with write_lock:
            try:
                with conn:  # 录入与受影响的缺测片状态变更同事务
                    bathy.register_tile(conn, tr, tc)
            except ValueError as exc:
                flash(str(exc), "error")
            else:
                flash(f"已录入应交瓦片 ({tr}, {tc})", "success")
        return redirect(url_for("tiles"))

    # ---------------- 交图 / 换交 ----------------

    @app.route("/tiles/<int:tr>/<int:tc>/upload")
    def upload_form(tr, tc):
        tile = get_db().execute(
            "SELECT * FROM tiles WHERE tile_row = ? AND tile_col = ?",
            (tr, tc)).fetchone()
        if tile is None:
            flash(f"瓦片 ({tr}, {tc}) 尚未录入应交清单，不能交图", "error")
            return redirect(url_for("tiles"))
        return render_template("upload.html", tile=tile)

    @app.route("/tiles/<int:tr>/<int:tc>/upload", methods=["POST"])
    def upload(tr, tc):
        conn = get_db()
        tile = conn.execute(
            "SELECT * FROM tiles WHERE tile_row = ? AND tile_col = ?",
            (tr, tc)).fetchone()
        if tile is None:
            flash(f"瓦片 ({tr}, {tc}) 尚未录入应交清单，不能交图", "error")
            return redirect(url_for("tiles"))
        file = request.files.get("file")
        if file is None or not file.filename:
            flash("请选择要上传的 CSV 文件", "error")
            return redirect(url_for("upload_form", tr=tr, tc=tc))
        try:
            depths = bathy.parse_depth_values(file.read())
        except ValueError as exc:
            # 校验失败：不写库，交图状态、清单与概览都保留原状
            flash(f"CSV 校验失败，未作任何更改：{exc}", "error")
            return redirect(url_for("upload_form", tr=tr, tc=tc))
        missing = bathy.missing_cells(depths)
        replaced = tile["status"] == bathy.STATUS_DELIVERED
        with write_lock:
            try:
                with conn:  # 交图状态、缺测片清单与各档概览同事务，失败一起回滚
                    bathy.recompute_tile(conn, tr, tc, missing, depths)
            except Exception as exc:  # 任何失败都必须保留原状
                flash(f"交图失败，已保留原状：{exc}", "error")
                return redirect(url_for("upload_form", tr=tr, tc=tc))
        flash(
            f"瓦片 ({tr}, {tc}) {'换交' if replaced else '交图'}成功："
            f"缺测 {len(missing)} 格，缺测片清单与概览已更新",
            "success")
        return redirect(url_for("gaps"))

    # ---------------- 缺测片清单 ----------------

    @app.route("/gaps")
    def gaps():
        # 直接读取已算好的清单，不在请求时重算
        rows = get_db().execute(
            """
            SELECT * FROM gaps
            ORDER BY (status = 'pending_check') DESC, min_row, min_col, gap_id
            """).fetchall()
        items = []
        for row in rows:
            items.append({
                "gap_id": row["gap_id"],
                "status": row["status"],
                "min_row": row["min_row"],
                "max_row": row["max_row"],
                "min_col": row["min_col"],
                "max_col": row["max_col"],
                "cell_count": row["cell_count"],
                "adjacent": json.loads(row["adjacent_missing"]),
                "updated_at": row["updated_at"],
            })
        summary = {
            "total": len(items),
            "pending_check": sum(
                1 for it in items if it["status"] == bathy.GAP_PENDING_CHECK),
            "pending_resurvey": sum(
                1 for it in items if it["status"] == bathy.GAP_PENDING_RESURVEY),
        }
        return render_template("gaps.html", gaps=items, summary=summary)

    # ---------------- 粗格概览 ----------------

    def _parse_bound(name):
        """读取可选的粗格行列边界；空串表示不限。"""
        raw = (request.args.get(name) or "").strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"{name} 必须是整数")

    def _overview_args():
        raw = request.args.get("size", str(bathy.COARSE_SIZES[0]))
        try:
            size = int(raw)
        except ValueError:
            raise ValueError("粗格边长必须是整数")
        return bathy.validate_coarse_size(size)

    @app.route("/overview")
    def overview():
        try:
            size = _overview_args()
            row_min = _parse_bound("row_min")
            row_max = _parse_bound("row_max")
            col_min = _parse_bound("col_min")
            col_max = _parse_bound("col_max")
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("overview"))
        # 直读已保存的概览，核算期间仍可看到上次提交成功的结果。
        # 显式开启只读事务，保证列表与统计来自同一个 WAL 快照。
        conn = get_db()
        conn.execute("BEGIN")
        try:
            rows = bathy.overview_rows(
                conn, size, row_min, row_max, col_min, col_max)
            summary = bathy.overview_summary(conn, size)
        finally:
            conn.rollback()  # 只读事务，不写库
        filters = {
            "row_min": row_min, "row_max": row_max,
            "col_min": col_min, "col_max": col_max,
        }
        return render_template(
            "overview.html", size=size, rows=rows, summary=summary,
            filters=filters, sizes=bathy.COARSE_SIZES)

    @app.route("/overview.csv")
    def overview_csv():
        try:
            size = _overview_args()
            row_min = _parse_bound("row_min")
            row_max = _parse_bound("row_max")
            col_min = _parse_bound("col_min")
            col_max = _parse_bound("col_max")
            text = bathy.overview_csv(
                get_db(), size, row_min, row_max, col_min, col_max)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("overview"))
        response = app.response_class(text, mimetype="text/csv")
        response.headers["Content-Disposition"] = (
            f'attachment; filename="overview_{size}.csv"')
        return response

    return app


if __name__ == "__main__":
    create_app().run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        threaded=True,
    )
