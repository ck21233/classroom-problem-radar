"""F7 統計：用 matplotlib 畫圖，老師在 /stats 自己選要看哪張。

圖表網址（可放進 LINE 圖文選單）：
    /stats?chart=category   各類問題次數
    /stats?chart=wait       各類平均等待時間
    /stats?chart=timeline   各時段求助數
    /stats?chart=handle     處理時間分布
    /stats?chart=alerts     群體警示次數
    加上 &range=today / 7d / all 選時間範圍（預設 today）
"""

from __future__ import annotations

import io
import json
import time
from collections import Counter, defaultdict
from datetime import datetime

import matplotlib

matplotlib.use("Agg")  # 沒有螢幕也能畫
from matplotlib import font_manager  # noqa: E402
from matplotlib.backends.backend_agg import FigureCanvasAgg  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402

from flask import Blueprint, Response, abort, render_template, request  # noqa: E402

CHARTS = {
    "category": "各類問題次數",
    "wait": "各類平均等待時間",
    "timeline": "各時段求助數",
    "handle": "處理時間分布",
    "alerts": "群體警示次數",
}
RANGES = {"today": "今天", "7d": "最近 7 天", "all": "全部"}
COLOR = "#1a73e8"


def _setup_font() -> str | None:
    """找一個裝在系統上的中文字型，避免圖上的中文變成方框。"""
    wanted = ["Noto Sans CJK TC", "Noto Sans CJK JP", "Noto Sans TC", "Microsoft JhengHei",
              "WenQuanYi Zen Hei", "WenQuanYi Micro Hei", "PingFang TC"]
    installed = {f.name for f in font_manager.fontManager.ttflist}
    for name in wanted:
        if name in installed:
            matplotlib.rcParams["font.sans-serif"] = [name, "DejaVu Sans"]
            matplotlib.rcParams["axes.unicode_minus"] = False
            return name
    return None


FONT = _setup_font()


def _since(rng: str) -> float:
    if rng == "today":
        return datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    if rng == "7d":
        return time.time() - 7 * 86400
    return 0.0


def _wait_sec(r) -> float | None:
    """等待時間＝送出到老師開始處理；沒按「前往處理」就直接結案的，算到結案。"""
    end = r["helping_at"] or (r["closed_at"] if r["status"] == "resolved" else None)
    return end - r["created_at"] if end else None


def _png(fig: Figure) -> Response:
    buf = io.BytesIO()
    FigureCanvasAgg(fig).print_png(buf)
    return Response(buf.getvalue(), mimetype="image/png", headers={"Cache-Control": "no-store"})


def _new_fig(title: str) -> tuple[Figure, object]:
    fig = Figure(figsize=(8, 4.5), dpi=110)
    ax = fig.add_subplot()
    ax.set_title(title, fontsize=15, pad=12)
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(axis="y", alpha=0.3)
    ax.set_axisbelow(True)
    return fig, ax


def _empty(ax, msg="這段期間沒有資料") -> None:
    ax.text(0.5, 0.5, msg, ha="center", va="center", fontsize=14, color="#888", transform=ax.transAxes)
    ax.set_xticks([])
    ax.set_yticks([])


def _bar(ax, labels, values, fmt="{:g}") -> None:
    bars = ax.bar(labels, values, color=COLOR, width=0.6)
    for b, v in zip(bars, values):
        ax.annotate(fmt.format(v), (b.get_x() + b.get_width() / 2, b.get_height()),
                    ha="center", va="bottom", fontsize=11, xytext=(0, 3), textcoords="offset points")
    ax.margins(y=0.15)


def create_blueprint(db, categories: list[str]) -> Blueprint:
    bp = Blueprint("stats", __name__)

    def load(rng: str):
        since = _since(rng)
        with db() as conn:
            reqs = conn.execute(
                "SELECT * FROM requests WHERE created_at>=? AND status!='cancelled' ORDER BY created_at", (since,)
            ).fetchall()
            alerts = conn.execute("SELECT * FROM alerts WHERE created_at>=?", (since,)).fetchall()
        return reqs, alerts

    def order(keys):
        """依 .env 的類別順序排列，不在清單內的放最後。"""
        return sorted(keys, key=lambda k: categories.index(k) if k in categories else len(categories))

    @bp.get("/stats")
    def page():
        chart = request.args.get("chart", "category")
        rng = request.args.get("range", "today")
        if chart not in CHARTS or rng not in RANGES:
            abort(404)
        reqs, alerts = load(rng)
        waits = [w for w in (_wait_sec(r) for r in reqs) if w is not None]
        summary = {
            "total": len(reqs),
            "resolved": sum(r["status"] == "resolved" for r in reqs),
            "avg_wait": f"{sum(waits) / len(waits) / 60:.1f}" if waits else "—",
            "alerts": len(alerts),
        }
        return render_template("stats.html", charts=CHARTS, ranges=RANGES, chart=chart, rng=rng,
                               summary=summary, font_ok=FONT is not None, now=int(time.time()))

    @bp.get("/stats/chart/<name>.png")
    def chart_png(name: str):
        rng = request.args.get("range", "today")
        if name not in CHARTS or rng not in RANGES:
            abort(404)
        reqs, alerts = load(rng)
        fig, ax = _new_fig(f"{CHARTS[name]}（{RANGES[rng]}）")

        if name == "category":
            c = Counter(r["category"] for r in reqs)
            if c:
                keys = order(c)
                _bar(ax, keys, [c[k] for k in keys])
                ax.set_ylabel("次數")
            else:
                _empty(ax)

        elif name == "wait":
            d = defaultdict(list)
            for r in reqs:
                w = _wait_sec(r)
                if w is not None:
                    d[r["category"]].append(w / 60)
            if d:
                keys = order(d)
                _bar(ax, keys, [round(sum(d[k]) / len(d[k]), 1) for k in keys], fmt="{:.1f} 分")
                ax.set_ylabel("平均等待（分鐘）")
            else:
                _empty(ax, "還沒有老師處理過的求助")

        elif name == "timeline":
            if reqs:
                span = reqs[-1]["created_at"] - reqs[0]["created_at"]
                step = 600 if span <= 6 * 3600 else 3600 if span <= 3 * 86400 else 86400
                fmt = "%H:%M" if step < 86400 else "%m/%d"
                c = Counter(int(r["created_at"] // step) * step for r in reqs)
                start, end = min(c), max(c)
                xs = list(range(int(start), int(end) + step, step))
                ax.plot([datetime.fromtimestamp(x).strftime(fmt) for x in xs], [c.get(x, 0) for x in xs],
                        marker="o", color=COLOR, linewidth=2)
                ax.set_ylabel("求助數")
                ax.set_ylim(bottom=0)
                ax.set_xlabel({600: "每 10 分鐘", 3600: "每小時", 86400: "每天"}[step])
                ax.yaxis.get_major_locator().set_params(integer=True)
                if len(xs) > 12:
                    for i, lbl in enumerate(ax.get_xticklabels()):
                        lbl.set_visible(i % (len(xs) // 12 + 1) == 0)
            else:
                _empty(ax)

        elif name == "handle":
            mins = [(r["closed_at"] - r["helping_at"]) / 60 for r in reqs
                    if r["status"] == "resolved" and r["helping_at"] and r["closed_at"]]
            if mins:
                ax.hist(mins, bins=min(10, max(3, len(mins))), color=COLOR, edgecolor="white")
                avg = sum(mins) / len(mins)
                ax.axvline(avg, color="#c5221f", linestyle="--")
                ax.annotate(f"平均 {avg:.1f} 分", (avg, ax.get_ylim()[1] * 0.92), xytext=(6, 0),
                            textcoords="offset points", color="#c5221f")
                ax.set_xlabel("處理時間（分鐘，按「前往處理」到「已解決」）")
                ax.set_ylabel("件數")
                ax.yaxis.get_major_locator().set_params(integer=True)
            else:
                _empty(ax, "還沒有處理完成的求助")

        elif name == "alerts":
            c = Counter(a["category"] for a in alerts)
            if c:
                keys = order(c)
                _bar(ax, keys, [c[k] for k in keys])
                ax.set_ylabel("警示次數")
                ax.yaxis.get_major_locator().set_params(integer=True)
            else:
                _empty(ax, "這段期間沒有群體警示")

        fig.tight_layout()
        return _png(fig)

    return bp
