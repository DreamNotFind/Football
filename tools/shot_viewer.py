"""射门记录浏览器：网页形式查看 shots.jsonl，支持分页、详情与轨迹图。

用法
----
    python tools/shot_viewer.py                 # 打开浏览器，默认 localhost:8765
    python tools/shot_viewer.py --port 9000
    python tools/shot_viewer.py --no-browser    # 只起服务，不自动开浏览器
    python tools/shot_viewer.py --sync          # 启动时先从仿真容器同步一次

设计
----
- **启动时只建索引**：顺序扫一遍 shots.jsonl，只保留每行 `meta` / `result` /
  `pre` 的摘要与字节偏移（offset, length），不把 3 MB 的逐帧数据读进内存。
- **按需读取**：翻页/看详情时，用索引里的 offset 直接 `seek` 到那一行解析，
  所以 21 条还是 2000 条射门，首屏和翻页都是毫秒级。
- **轨迹图**：点「生成轨迹图」时才读那一行的 frames，交给
  ``analyze_shots.build_trajectory_svg()`` 渲染成 SVG 返回给前端内联显示。

接口
----
    GET /                       前端页面
    GET /api/info               数据源信息（路径、总条数、进球数）
    GET /api/shots?page=1&size=10&only=all|goal
    GET /api/shot/<id>          单条详情（不含 frames）
    GET /api/plot/<id>          单条轨迹图 SVG
    GET /api/plots?from=1&to=20&only=goal   批量轨迹图（返回 {id: svg}）
    POST /api/reload            重新扫描文件（比赛进行中 sync 后可用）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import analyze_shots as az  # noqa: E402  复用文件定位、同步与 SVG 渲染


# ----------------------------------------------------------------------
# 索引：只记 offset / length + 摘要，避免把大文件读进内存
# ----------------------------------------------------------------------

class ShotIndex:
    """shots.jsonl 的轻量索引。

    - ``entries``：按文件顺序的摘要列表，每项含 id / offset / length / meta /
      result / 少量 pre 信息，用于列表与详情页。
    - ``by_id``：id -> entry，供详情/轨迹图 O(1) 查找。
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self.entries: list[dict] = []
        self.by_id: dict[int, dict] = {}
        self.goal_ids: list[int] = []
        self._lock = threading.Lock()
        self.reload()

    def reload(self) -> None:
        """重新扫描文件，重建索引。比赛进行中文件在增长时也可安全调用。"""
        entries: list[dict] = []
        by_id: dict[int, dict] = {}
        goals: list[int] = []

        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = 0

        with open(self.path, "rb") as fh:
            offset = 0
            while offset < size:
                line = fh.readline()
                if not line:
                    break
                start = offset
                offset += len(line)
                stripped = line.strip()
                # 末尾半行（文件正在被写入）直接跳过，下次 reload 再取
                if not stripped or not stripped.endswith(b"}"):
                    continue
                try:
                    obj = json.loads(stripped)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if obj.get("type") != "shot":
                    continue
                meta = obj.get("meta") or {}
                sid = meta.get("id")
                if sid is None:
                    continue
                result = obj.get("result") or {}
                pre = obj.get("pre") or {}
                frames = obj.get("frames") or []
                entry = {
                    "id": sid,
                    "offset": start,
                    "length": len(line),
                    "meta": meta,
                    "result": {k: v for k, v in result.items()},
                    "pre": {
                        "kicker": pre.get("kicker"),
                        "action": pre.get("action"),
                        "ball": pre.get("ball"),
                        "pose": pre.get("pose"),
                        "score": pre.get("score"),
                        "phase": pre.get("phase"),
                        "game": pre.get("game"),
                        "ours": pre.get("ours"),
                        "opps": pre.get("opps"),
                    },
                    # 射门瞬间（真正出脚时）的球与球员位置，按球轨迹识别
                    "shot": az.shot_snapshot(frames, meta),
                }
                entries.append(entry)
                by_id[sid] = entry
                if result.get("crossed_goal_line"):
                    goals.append(sid)

        with self._lock:
            self.entries = entries
            self.by_id = by_id
            self.goal_ids = goals

    def page(self, page: int, size: int, only: str) -> dict:
        """取一页摘要。``only`` 为 ``goal`` 时只返回进球的射门。"""
        with self._lock:
            pool = ([e for e in self.entries if e["id"] in set(self.goal_ids)]
                    if only == "goal" else list(self.entries))
            total = len(pool)
            pages = max(1, (total + size - 1) // size)
            page = max(1, min(page, pages))
            start = (page - 1) * size
            chunk = pool[start:start + size]
            items = []
            for e in chunk:
                m, r = e["meta"], e["result"]
                items.append({
                    "id": e["id"],
                    "kicker": m.get("kicker"),
                    "kind": m.get("kind"),
                    "duration": m.get("duration"),
                    "frames": m.get("frames"),
                    "reason": m.get("reason"),
                    "start_t": m.get("start_t"),
                    "max_speed": r.get("max_ball_speed"),
                    "travel": r.get("ball_travel"),
                    "to_goal": r.get("toward_goal"),
                    "closest": r.get("closest_to_goal"),
                    "is_goal": bool(r.get("crossed_goal_line")),
                    "score_delta": r.get("score_delta"),
                })
            return {"page": page, "size": size, "pages": pages,
                    "total": total, "items": items}

    def detail(self, sid: int) -> dict | None:
        with self._lock:
            entry = self.by_id.get(sid)
        if entry is None:
            return None
        return {
            "id": sid,
            "meta": entry["meta"],
            "result": entry["result"],
            "pre": entry["pre"],
            "shot": entry.get("shot"),
        }

    def load_full(self, sid: int) -> dict | None:
        """按 offset 精确读取一行，返回包含 frames 的完整记录。"""
        with self._lock:
            entry = self.by_id.get(sid)
        if entry is None:
            return None
        try:
            with open(self.path, "rb") as fh:
                fh.seek(entry["offset"])
                line = fh.read(entry["length"])
            return json.loads(line)
        except (OSError, json.JSONDecodeError):
            return None


# ----------------------------------------------------------------------
# HTTP 服务
# ----------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    index: ShotIndex = None       # type: ignore[assignment]
    sync_fn = None                # 可选：重新同步函数

    def log_message(self, fmt, *args):     # 静音默认访问日志
        pass

    # -- 工具 ---------------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _text(self, text: str, ctype: str, code: int = 200) -> None:
        self._send(code, text.encode("utf-8"), ctype)

    # -- 路由 ---------------------------------------------------------
    def do_GET(self) -> None:                # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._text(PAGE_HTML.replace("__DETAIL_PAGE__", ""),
                       "text/html; charset=utf-8")
            return

        if path.startswith("/shot/"):
            # 详情独立页面：整页铺满，不再用弹层/侧栏
            try:
                sid = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._json({"error": "bad id"}, 400)
                return
            if self.index.detail(sid) is None:
                self._text(DETAIL_404, "text/html; charset=utf-8", 404)
                return
            self._text(PAGE_HTML.replace("__DETAIL_PAGE__", str(sid)),
                       "text/html; charset=utf-8")
            return

        if path == "/api/info":
            idx = self.index
            self._json({
                "path": idx.path,
                "total": len(idx.entries),
                "goals": len(idx.goal_ids),
                "first_id": idx.entries[0]["id"] if idx.entries else None,
                "last_id": idx.entries[-1]["id"] if idx.entries else None,
            })
            return

        if path == "/api/shots":
            def _int(name, default):
                try:
                    return int(qs.get(name, [default])[0])
                except (TypeError, ValueError):
                    return default
            page = _int("page", 1)
            size = max(1, min(_int("size", 10), 100))
            only = (qs.get("only", ["all"])[0] or "all").lower()
            self._json(self.index.page(page, size, only))
            return

        if path.startswith("/api/shot/"):
            try:
                sid = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._json({"error": "bad id"}, 400)
                return
            data = self.index.detail(sid)
            if data is None:
                self._json({"error": "not found"}, 404)
                return
            self._json(data)
            return

        if path.startswith("/api/plot/"):
            try:
                sid = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._json({"error": "bad id"}, 400)
                return
            rec = self.index.load_full(sid)
            if rec is None:
                self._json({"error": "not found"}, 404)
                return
            svg = az.build_trajectory_svg(rec, theme="light")
            # 预览：只返回 SVG 内联显示，**不落盘**。
            # 只有用户点「下载」或「保存到 shot_plots」时才写文件。
            if qs.get("download", ["0"])[0] == "1":
                body = svg.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="shot_{sid}_trajectory.svg"')
                self.end_headers()
                self.wfile.write(body)
                return
            self._text(svg, "image/svg+xml; charset=utf-8")
            return

        if path == "/api/plots":
            def _int(name, default):
                try:
                    return int(qs.get(name, [default])[0])
                except (TypeError, ValueError):
                    return default
            lo, hi = _int("from", 1), _int("to", 9999)
            lo, hi = min(lo, hi), max(lo, hi)
            only = (qs.get("only", ["goal"])[0] or "goal").lower()
            out = {}
            with self.index._lock:
                pool = list(self.index.entries)
            for e in pool:
                sid = e["id"]
                if not (lo <= sid <= hi):
                    continue
                if only == "goal" and not e["result"].get("crossed_goal_line"):
                    continue
                rec = self.index.load_full(sid)
                if rec:
                    out[sid] = az.build_trajectory_svg(rec, theme="light")
            self._json({"count": len(out), "plots": out})
            return

        self._json({"error": "not found"}, 404)

    def do_POST(self) -> None:               # noqa: N802
        if urlparse(self.path).path.startswith("/api/save/"):
            # 显式保存一张轨迹图到 shot_plots/（用户点按钮才触发）
            try:
                sid = int(urlparse(self.path).path.rsplit("/", 1)[-1])
            except ValueError:
                self._json({"error": "bad id"}, 400)
                return
            rec = self.index.load_full(sid)
            if rec is None:
                self._json({"error": "not found"}, 404)
                return
            try:
                os.makedirs(az.PLOT_DIR, exist_ok=True)
                out = os.path.join(az.PLOT_DIR, f"shot_{sid}_trajectory.svg")
                with open(out, "w", encoding="utf-8") as fh:
                    fh.write(az.build_trajectory_svg(rec, theme="light"))
                self._json({"ok": True, "path": out})
            except OSError as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if urlparse(self.path).path == "/api/reload":
            if self.sync_fn is not None:
                try:
                    self.sync_fn()
                except Exception:
                    pass
            self.index.reload()
            self._json({"ok": True, "total": len(self.index.entries)})
            return
        self._json({"error": "not found"}, 404)


DETAIL_404 = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>射门不存在</title><style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#f1faf3;color:#22322a;font:15px/1.6 system-ui,"Microsoft YaHei",sans-serif}
.box{text-align:center;background:#fff;border:1px solid #dcece1;border-radius:16px;
padding:44px 56px;box-shadow:0 4px 20px rgba(64,145,108,.1)}
h1{margin:0 0 8px;font-size:20px;color:#2d6a4f}p{margin:0 0 20px;color:#5b6f63}
a{display:inline-block;padding:9px 20px;background:#40916c;color:#fff;border-radius:9px;
text-decoration:none;font-weight:600}a:hover{background:#2d6a4f}
</style></head><body><div class="box">
<h1>射门记录不存在</h1><p>这个编号没有对应的射门数据，可能文件已被重新同步。</p>
<a href="/">返回列表</a></div></body></html>"""


PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>射门记录浏览器</title>
<style>
  :root {
    --green-900:#1b4332; --green-800:#2d6a4f; --green-700:#40916c;
    --green-600:#52b788; --green-100:#d8f3dc; --green-50:#f1faf3;
    --ink:#22322a; --ink-2:#5b6f63; --line:#dcece1; --white:#fff;
    --amber:#b7791f; --red:#c53030;
  }
  * { box-sizing: border-box; }
  body {
    margin:0; background:linear-gradient(180deg,#f7fdf9,#eef8f1 40%,#f7fdf9);
    color:var(--ink); font:15px/1.6 system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
    min-height:100vh;
  }
  header {
    background:linear-gradient(135deg,var(--green-800),var(--green-600));
    color:#fff; padding:20px 28px; box-shadow:0 2px 14px rgba(45,106,79,.22);
    display:flex; align-items:center; gap:16px; flex-wrap:wrap;
  }
  header h1 { margin:0; font-size:19px; font-weight:650; letter-spacing:.4px; }
  .badge {
    background:rgba(255,255,255,.18); border:1px solid rgba(255,255,255,.35);
    padding:3px 11px; border-radius:999px; font-size:12.5px;
  }
  .wrap { max-width:1180px; margin:0 auto; padding:22px 20px 60px; }
  .toolbar {
    background:var(--white); border:1px solid var(--line); border-radius:14px;
    padding:14px 16px; display:flex; gap:12px; align-items:center;
    flex-wrap:wrap; box-shadow:0 2px 10px rgba(64,145,108,.07); margin-bottom:16px;
  }
  .seg { display:flex; background:var(--green-50); border-radius:10px; padding:3px; }
  .seg button {
    border:0; background:transparent; padding:7px 16px; border-radius:8px;
    cursor:pointer; font-size:13.5px; color:var(--ink-2); font-weight:550;
  }
  .seg button.on { background:var(--green-700); color:#fff; box-shadow:0 1px 6px rgba(64,145,108,.35); }
  .btn {
    border:1px solid var(--green-600); color:var(--green-800); background:#fff;
    padding:7px 15px; border-radius:9px; cursor:pointer; font-size:13.5px; font-weight:550;
    transition:.16s;
  }
  .btn:hover { background:var(--green-50); border-color:var(--green-700); }
  .btn.primary { background:var(--green-700); color:#fff; border-color:var(--green-700); }
  .btn.primary:hover { background:var(--green-800); }
  .btn:disabled { opacity:.5; cursor:not-allowed; }
  .spacer { flex:1; }
  .muted { color:var(--ink-2); font-size:13px; }

  table { width:100%; border-collapse:separate; border-spacing:0; background:#fff;
          border:1px solid var(--line); border-radius:14px; overflow:hidden;
          box-shadow:0 2px 12px rgba(64,145,108,.07); }
  thead th {
    background:var(--green-50); color:var(--green-900); text-align:left;
    padding:11px 12px; font-size:12.5px; font-weight:650; letter-spacing:.3px;
    border-bottom:1px solid var(--line); white-space:nowrap;
  }
  tbody td { padding:11px 12px; border-bottom:1px solid #edf6f0; font-size:13.5px; }
  tbody tr { cursor:pointer; transition:background .12s; }
  tbody tr:hover { background:var(--green-50); }
  tbody tr:last-child td { border-bottom:0; }
  .num { font-variant-numeric:tabular-nums; }
  .goal-yes { color:var(--green-800); font-weight:700; }
  .goal-no  { color:#9aa8a0; }
  .pill {
    display:inline-block; padding:1px 9px; border-radius:999px; font-size:12px;
    font-weight:600; background:var(--green-100); color:var(--green-800);
  }
  .pill.dim { background:#f0f2f1; color:#7b8a81; }

  .pager { display:flex; gap:8px; align-items:center; justify-content:center; margin-top:18px; }
  .pager .btn { min-width:38px; padding:6px 10px; }
  .pager .cur { background:var(--green-700); color:#fff; border-color:var(--green-700); }

  /* ===== 详情独立页面（/shot/<id>）：整页铺满 ===== */
  .detail-bar {
    display:flex; align-items:center; gap:14px; margin-bottom:16px;
    padding:12px 16px; background:#fff; border:1px solid var(--line);
    border-radius:14px; box-shadow:0 2px 10px rgba(64,145,108,.07);
  }
  .detail-bar h2 { margin:0; font-size:16.5px; color:var(--green-900); }
  .detail-bar .btn { text-decoration:none; }
  .card {
    background:#fff; border:1px solid var(--line); border-radius:14px;
    box-shadow:0 2px 12px rgba(64,145,108,.07);
    padding:20px 22px 28px;
  }
  /* 列表行可点击的提示 */
  tbody tr td:first-child { position:relative; }
  tbody tr:hover td:first-child::after {
    content:"›"; position:absolute; left:2px; top:50%; transform:translateY(-50%);
    color:var(--green-600); font-size:16px; font-weight:700;
  }

  /* 摘要指标卡片：多列自适应网格，放在详情最上方 */
  .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(150px,1fr));
          gap:10px; margin-bottom:6px; }
  .cell {
    background:var(--green-50); border:1px solid var(--line); border-radius:11px;
    padding:10px 12px;
  }
  .cell .k { font-size:11.5px; color:var(--ink-2); letter-spacing:.3px; }
  .cell .v { font-size:15px; font-weight:650; color:var(--green-900); margin-top:2px;
             font-variant-numeric:tabular-nums; }
  .cell .v.warn { color:var(--red); }
  .cell .v.ok { color:var(--green-700); }
  .sub-line {
    margin:4px 0 0; padding:10px 2px 0; border-top:1px dashed #e8f2ec;
    font-size:12.5px; color:var(--ink-2);
  }
  /* 站位表：两列并排，宽屏下不浪费空间 */
  .tables { display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:14px; }

  h3 { font-size:13px; text-transform:uppercase; letter-spacing:.9px;
       color:var(--ink-2); margin:22px 0 10px; font-weight:700; }
  .plot-box {
    border:1px solid var(--line); border-radius:12px; overflow:auto;
    background:#fff; min-height:120px; display:flex; align-items:center;
    justify-content:center; padding:10px;
  }
  .plot-box svg { max-width:100%; height:auto; }
  .empty {
    text-align:center; padding:46px 20px; color:var(--ink-2);
    background:#fff; border:1px dashed var(--line); border-radius:14px;
  }
  .toast {
    position:fixed; left:50%; bottom:28px; transform:translate(-50%,20px);
    background:var(--green-900); color:#fff; padding:10px 20px; border-radius:10px;
    font-size:13.5px; opacity:0; transition:.25s; z-index:60; pointer-events:none;
  }
  .toast.show { opacity:1; transform:translate(-50%,0); }
  .kv-table { width:100%; border:1px solid var(--line); border-radius:10px; overflow:hidden; }
  .kv-table td { padding:7px 11px; border-bottom:1px solid #edf6f0; font-size:13px; }
  .kv-table tr:last-child td { border-bottom:0; }
  .kv-table td:first-child { color:var(--ink-2); width:42%; }
  .kv-table td:last-child { font-weight:600; font-variant-numeric:tabular-nums; }
  .loading { color:var(--green-700); font-size:13px; }
  .kick-list { margin:0; padding-left:20px; font-size:13px; color:var(--ink); }
  .kick-list li { padding:3px 0; font-variant-numeric:tabular-nums; }
</style>
</head>
<body>
<header>
  <h1>⚽ 射门记录浏览器</h1>
  <span class="badge" id="infoTotal">加载中…</span>
  <span class="badge" id="infoGoals"></span>
  <div class="spacer"></div>
  <button class="btn" id="btnReload" title="重新扫描文件（比赛进行中可先 sync 再刷新）">↻ 重新加载</button>
</header>

<div class="wrap">
  <!-- 列表页（只有详情页占位符为空时才显示） -->
  <div id="listView">
    <div class="toolbar">
      <div class="seg" id="segOnly">
        <button data-only="all" class="on">全部射门</button>
        <button data-only="goal">只看进球</button>
      </div>
      <div class="spacer"></div>
      <span class="muted">每页</span>
      <select class="btn" id="selSize" style="padding:6px 10px;">
        <option value="10" selected>10 条</option>
        <option value="20">20 条</option>
        <option value="50">50 条</option>
      </select>
    </div>
    <div id="listArea"></div>
    <div class="pager" id="pager"></div>
  </div>

  <!-- 详情页（独立页面 /shot/<id>）：整页铺满 -->
  <div id="detailView" style="display:none;">
    <div class="detail-bar">
      <a class="btn" href="/">← 返回列表</a>
      <h2 id="detailTitle">射门详情</h2>
    </div>
    <div id="mainBody"></div>
  </div>
</div>
<div class="toast" id="toast"></div>

<script>
// 列表状态从地址栏恢复，翻页/筛选时再用 replaceState 写回，
// 这样从详情页「返回列表」或浏览器后退都能回到原来那一页。
const ALLOWED_SIZES = [10, 20, 50];
const _qs = new URLSearchParams(location.search);
const _qPage = parseInt(_qs.get('page'), 10);
const _qSize = parseInt(_qs.get('size'), 10);
const _qOnly = _qs.get('only');
const state = {
  page: (Number.isFinite(_qPage) && _qPage > 0) ? _qPage : 1,
  size: ALLOWED_SIZES.includes(_qSize) ? _qSize : 10,
  only: _qOnly === 'goal' ? 'goal' : 'all',
  pages: 1, current: null,
};

function syncListUrl() {
  const u = new URL(location.href);
  u.searchParams.set('page', state.page);
  u.searchParams.set('size', state.size);
  u.searchParams.set('only', state.only);
  history.replaceState(null, '', u.pathname + '?' + u.searchParams.toString());
}

const $ = (s) => document.querySelector(s);
const el = (tag, cls, html) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (html !== undefined) n.innerHTML = html;
  return n;
};
const fmt = (v, d = 2) => (v === null || v === undefined || v === '') ? '–'
  : (typeof v === 'number' ? (Number.isInteger(v) ? v : v.toFixed(d)) : v);

function toast(msg) {
  const t = $('#toast');
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove('show'), 1900);
}

async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error(await r.text());
  const ct = r.headers.get('content-type') || '';
  return ct.includes('json') ? r.json() : r.text();
}

/* ---------------- 列表 ---------------- */
async function loadInfo() {
  try {
    const info = await api('/api/info');
    $('#infoTotal').textContent = `共 ${info.total} 次射门`;
    $('#infoGoals').textContent = `进球 ${info.goals} 次`;
  } catch (e) { /* ignore */ }
}

async function loadPage(page) {
  const area = $('#listArea');
  area.innerHTML = '<div class="empty loading">加载中…</div>';
  try {
    const data = await api(`/api/shots?page=${page}&size=${state.size}&only=${state.only}`);
    state.page = data.page; state.pages = data.pages;
    syncListUrl();
    renderList(data);
    renderPager(data);
  } catch (e) {
    area.innerHTML = `<div class="empty">加载失败：${e.message}</div>`;
  }
}

function renderList(data) {
  const area = $('#listArea');
  if (!data.items.length) {
    area.innerHTML = '<div class="empty">这个筛选条件下没有射门记录。</div>';
    return;
  }
  const table = el('table');
  table.innerHTML = `
    <thead><tr>
      <th>#</th><th>球员</th><th>类型</th><th>时长</th><th>帧数</th>
      <th>最高球速</th><th>总位移</th><th>朝球门位移</th><th>距门线</th>
      <th>进球</th><th>比分变化</th>
    </tr></thead>`;
  const tb = el('tbody');
  for (const it of data.items) {
    const tr = el('tr');
    tr.innerHTML = `
      <td class="num"><b>${it.id}</b></td>
      <td class="num">${fmt(it.kicker)}</td>
      <td><span class="pill ${it.is_goal ? '' : 'dim'}">${it.kind || '–'}</span></td>
      <td class="num">${fmt(it.duration)}s</td>
      <td class="num">${fmt(it.frames)}</td>
      <td class="num">${fmt(it.max_speed)} m/s</td>
      <td class="num">${fmt(it.travel)} m</td>
      <td class="num">${fmt(it.to_goal)} m</td>
      <td class="num">${fmt(it.closest)} m</td>
      <td class="${it.is_goal ? 'goal-yes' : 'goal-no'}">${it.is_goal ? '✓ 进球' : '—'}</td>
      <td class="num">${it.score_delta ? JSON.stringify(it.score_delta) : '–'}</td>`;
    // 点击整行跳到独立详情页；把当前列表 URL（含页码/筛选）带过去，供返回使用
    tr.addEventListener('click', () => {
      const back = location.pathname + location.search;
      location.href = `/shot/${it.id}?back=${encodeURIComponent(back)}`;
    });
    tb.appendChild(tr);
  }
  table.appendChild(tb);
  area.innerHTML = '';
  area.appendChild(table);
}

function renderPager(data) {
  const pager = $('#pager');
  pager.innerHTML = '';
  if (data.pages <= 1) return;
  const mk = (label, page, disabled, active) => {
    const b = el('button', 'btn' + (active ? ' cur' : ''));
    b.textContent = label;
    if (disabled) b.disabled = true;
    if (!disabled && !active) b.addEventListener('click', () => loadPage(page));
    return b;
  };
  pager.appendChild(mk('«', 1, data.page === 1));
  pager.appendChild(mk('‹', data.page - 1, data.page === 1));

  const span = 2;
  const from = Math.max(1, data.page - span);
  const to = Math.min(data.pages, data.page + span);
  if (from > 1) pager.appendChild(el('span', 'muted', '…'));
  for (let p = from; p <= to; p++) {
    pager.appendChild(mk(String(p), p, false, p === data.page));
  }
  if (to < data.pages) pager.appendChild(el('span', 'muted', '…'));
  pager.appendChild(mk('›', data.page + 1, data.page === data.pages));
  pager.appendChild(mk('»', data.pages, data.page === data.pages));
  pager.appendChild(el('span', 'muted', `第 ${data.page} / ${data.pages} 页`));
}

/* ---------------- 详情页（独立页面）：整页铺满 ---------------- */
async function loadDetailPage(id) {
  document.title = `射门 #${id} · 射门记录`;
  $('#detailTitle').textContent = `射门 #${id} 详情`;
  $('#mainBody').innerHTML = '<div class="empty loading">加载中…</div>';
  try {
    const d = await api(`/api/shot/${id}`);
    // 详情页用外层卡片包住，视觉上更聚合
    $('#mainBody').innerHTML = '<div class="card" id="detailCard"></div>';
    renderDetailInto(d, document.getElementById('detailCard'));
  } catch (e) {
    $('#mainBody').innerHTML = `<div class="empty">加载失败：${e.message}</div>`;
  }
}

/* 单栏流式渲染：摘要卡片 → 射门瞬间 → 站位表（并排）→ 轨迹图 */
function renderDetailInto(d, body) {
  const m = d.meta || {}, r = d.result || {}, pre = d.pre || {};
  const shot = d.shot || {};
  const snapBall = shot.ball || pre.ball;
  const snapPose = shot.pose || pre.pose;
  const snapOurs = (Array.isArray(shot.ours) && shot.ours.length) ? shot.ours : pre.ours;
  const snapOpps = (Array.isArray(shot.opps) && shot.opps.length) ? shot.opps : pre.opps;
  const isGoal = r.crossed_goal_line;

  const cells = [
    ['射门编号', `#${m.id}`, ''],
    ['射门球员', fmt(m.kicker), ''],
    ['力度来源', m.kind || '–', ''],
    ['时长', `${fmt(m.duration)} s`, ''],
    ['帧数', fmt(m.frames), ''],
    ['最高球速', `${fmt(r.max_ball_speed)} m/s`, ''],
    ['总位移', `${fmt(r.ball_travel)} m`, ''],
    ['朝球门净位移', `${fmt(r.toward_goal)} m`,
      (r.toward_goal !== undefined && r.toward_goal < 0) ? 'warn' : ''],
    ['最接近门线', `${fmt(r.closest_to_goal)} m`,
      (r.closest_to_goal !== undefined && r.closest_to_goal > 2) ? 'warn' : ''],
    ['是否越线', isGoal ? '✓ 进球' : '未越线', isGoal ? 'ok' : ''],
    ['比分变化', r.score_delta ? JSON.stringify(r.score_delta) : '–', ''],
  ];

  let html = '<div class="grid">';
  for (const [k, v, cls] of cells) {
    html += `<div class="cell"><div class="k">${k}</div>
             <div class="v ${cls || ''}">${v}</div></div>`;
  }
  html += '</div>';

  if (snapBall) {
    let sub = `射门瞬间球在 (${fmt(snapBall.x)}, ${fmt(snapBall.y)})`;
    if (snapPose) sub += `，射门者离球 ${fmt(snapPose.db)} m`;
    if (shot.t !== undefined && shot.t !== null) sub += `（t=${fmt(shot.t)}）`;
    if (pre.game) sub += `　·　裁判 ${pre.game.s || '–'} · 剩余 ${fmt(pre.game.left)}s`;
    html += `<div class="sub-line">${sub}</div>`;
  }

  html += '<div class="tables">';
  if (Array.isArray(snapOurs) && snapOurs.length) {
    html += '<div><h3>我方站位</h3><table class="kv-table">';
    for (const o of snapOurs) {
      html += `<tr><td>#${o.id} ${o.a || ''}</td>`
           + `<td>x=${fmt(o.x)}, y=${fmt(o.y)}, 朝向 ${fmt(o.th)}</td></tr>`;
    }
    html += '</table></div>';
  }
  if (Array.isArray(snapOpps) && snapOpps.length) {
    html += '<div><h3>对方站位</h3><table class="kv-table">';
    for (const o of snapOpps) {
      html += `<tr><td>#${o.id}</td>`
           + `<td>x=${fmt(o.x)}, y=${fmt(o.y)}, 朝向 ${fmt(o.th)}</td></tr>`;
    }
    html += '</table></div>';
  }
  html += '</div>';

  html += `<h3>轨迹图</h3>
    <div style="margin-bottom:10px; display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
      <button class="btn primary" id="btnGen">生成轨迹图</button>
      <button class="btn" id="btnSave" style="display:none;">保存到 shot_plots/</button>
      <a class="btn" id="lnkDownload" style="display:none; text-decoration:none;">下载 SVG</a>
      <span class="muted" id="genHint"></span>
    </div>
    <div class="plot-box" id="plotBox">
      <span class="muted">点击「生成轨迹图」预览（不会自动下载或保存）</span>
    </div>`;

  body.innerHTML = html;
  $('#btnGen').addEventListener('click', () => generatePlot(m.id));
  $('#btnSave').addEventListener('click', () => savePlot(m.id));
}

let currentSvg = null;

async function generatePlot(id) {
  const box = $('#plotBox');
  const genBtn = $('#btnGen');
  const saveBtn = $('#btnSave');
  const dl = $('#lnkDownload');
  const hint = $('#genHint');

  if (box.dataset.loaded === '1') {   // 已生成：不重复渲染
    hint.textContent = '已生成';
    return;
  }

  genBtn.disabled = true;
  hint.textContent = '生成中…';
  box.innerHTML = '<span class="loading">渲染轨迹图…</span>';
  try {
    const svg = await api(`/api/plot/${id}`);
    currentSvg = svg;
    box.innerHTML = svg;
    box.dataset.loaded = '1';
    // 只显示、不自动下载；保存/下载都要用户主动点
    saveBtn.style.display = 'inline-block';
    dl.href = `/api/plot/${id}?download=1`;
    dl.style.display = 'inline-block';
    hint.textContent = '已生成（未保存）';
  } catch (e) {
    box.innerHTML = `<span class="muted">生成失败：${e.message}</span>`;
    hint.textContent = '';
  } finally {
    genBtn.disabled = false;
  }
}

async function savePlot(id) {
  const hint = $('#genHint');
  const saveBtn = $('#btnSave');
  saveBtn.disabled = true;
  try {
    const r = await api(`/api/save/${id}`, { method: 'POST' });
    if (r.ok) {
      hint.textContent = `已保存：${r.path}`;
      toast('已保存到 shot_plots/');
    } else {
      hint.textContent = '保存失败：' + (r.error || '');
    }
  } catch (e) {
    hint.textContent = '保存失败：' + e.message;
  } finally {
    saveBtn.disabled = false;
  }
}

/* ---------------- 启动：按 URL 决定渲染列表页还是详情页 ---------------- */
// 后端会把 __DETAIL_PAGE__ 替换成射门编号（列表页为空字符串）
const DETAIL_ID = "__DETAIL_PAGE__";

(async () => {
  if (DETAIL_ID !== "") {
    // 详情页：独立页面，整页铺满
    $('#listView').style.display = 'none';
    $('#detailView').style.display = 'block';
    $('#btnReload').style.display = 'none';
    const back = new URLSearchParams(location.search).get('back');
    const backLink = document.querySelector('.detail-bar a.btn');
    // 只接受站内相对路径，避免开放重定向；没有 back 参数时保持默认的 /
    if (back && back.startsWith('/') && !back.startsWith('//')) backLink.href = back;
    await loadInfo();
    await loadDetailPage(parseInt(DETAIL_ID, 10));
    return;
  }

  // 列表页
  $('#detailView').style.display = 'none';
  $('#btnReload').addEventListener('click', async () => {
    try {
      const r = await api('/api/reload', { method: 'POST' });
      toast(`已重新加载，共 ${r.total} 次射门`);
      await loadInfo();
      loadPage(state.page);
    } catch (e) { toast('重新加载失败：' + e.message); }
  });
  $('#segOnly').addEventListener('click', (e) => {
    const b = e.target.closest('button'); if (!b) return;
    for (const x of $('#segOnly').children) x.classList.remove('on');
    b.classList.add('on');
    state.only = b.dataset.only;
    loadPage(1);
  });
  $('#selSize').addEventListener('change', (e) => {
    state.size = parseInt(e.target.value, 10);
    loadPage(1);
  });
  // 从详情页浏览器后退回来时，优先保留 bfcache 里的当前页；只刷新顶部统计，
  // 不 reload，避免把列表重置回第一页
  window.addEventListener('pageshow', (ev) => {
    if (ev.persisted) loadInfo();
  });

  for (const x of $('#segOnly').children) x.classList.toggle('on', x.dataset.only === state.only);
  $('#selSize').value = String(state.size);
  await loadInfo();
  await loadPage(state.page);
})();
</script>
</body>
</html>
"""


# ----------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------

def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="网页形式浏览射门记录（分页 + 详情 + 轨迹图）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python tools/shot_viewer.py\n"
            "  python tools/shot_viewer.py --port 9000 --no-browser\n"
            "  python tools/shot_viewer.py --sync   # 先从容器拉最新数据\n"
        ),
    )
    parser.add_argument("--port", type=int, default=8765, help="端口，默认 8765")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认本机")
    parser.add_argument("--file", default=None, help="shots.jsonl 路径（默认自动查找）")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--sync", action="store_true", help="启动前先从仿真容器同步一次")
    args = parser.parse_args(argv[1:])

    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass

    if args.sync:
        print("[sync] 从仿真容器同步最新射门数据...")
        az.sync_from_container()

    try:
        path = az.find_file(args.file)
    except SystemExit as exc:
        print(exc)
        return 2

    print(f"[viewer] 数据文件: {path}")
    index = ShotIndex(path)
    if not index.entries:
        print("[viewer] 注意：文件里还没有射门记录，页面会显示为空。")

    Handler.index = index
    Handler.sync_fn = (lambda: az.sync_from_container(quiet=True)) if args.sync else None

    # Windows 上端口可能落在 Hyper-V 的保留区间（报 WinError 10013），
    # 或被别的程序占用，所以顺延试几个端口。
    httpd = None
    last_err = None
    tried = []
    ports = [args.port] + [p for p in
                           (args.port + 1, args.port + 2, 8899, 9000, 9100, 7788)
                           if p != args.port]
    for port in ports:
        try:
            httpd = ThreadingHTTPServer((args.host, port), Handler)
            args.port = port
            break
        except OSError as exc:
            last_err = exc
            tried.append(port)
            continue
    if httpd is None:
        print(f"[viewer] 无法监听端口 {', '.join(map(str, tried))}：{last_err}")
        print("        换一个端口再试：python tools/shot_viewer.py --port 18080")
        return 3

    url = f"http://{args.host}:{args.port}/"
    print(f"[viewer] 共 {len(index.entries)} 次射门（其中进球 {len(index.goal_ids)} 次）")
    print(f"[viewer] 打开 {url}")
    print("[viewer] Ctrl+C 停止服务")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[viewer] 已停止")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))