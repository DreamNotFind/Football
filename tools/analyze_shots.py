"""射门数据查看与导出工具（不影响策略运行，可随时使用）。

用法
----
    python tools/analyze_shots.py list   [shots.jsonl]   # 列表：每次射门的摘要
    python tools/analyze_shots.py detail <编号> [路径]    # 单次射门全部指令
    python tools/analyze_shots.py csv    <编号> [路径]   # 逐帧数据导出 CSV
    python tools/analyze_shots.py plot   <编号> [路径]   # 生成球场俯视轨迹图 SVG
    python tools/analyze_shots.py plot-goals <起> <止> [路径]  # 只给区间内的进球生成 SVG
    python tools/analyze_shots.py sync   [容器名]        # 从仿真容器拉最新数据到 shots_log/
    python tools/analyze_shots.py sync --watch [容器]    # 比赛进行中持续同步

路径寻找顺序：显式路径 > 项目 shots_log/ > 容器内实时数据（未 sync 时自动回退）
> /tmp/soccer_shots > 系统临时目录。

**比赛还在跑时**（无头模式或 Studio 里），数据实时写在容器内：
``/run/3v3_runner/team_1/data/var/log/booster_agent/soccer_shots/shots.jsonl``
所以要么先跑 ``sync`` 拉一份，要么直接 ``list``（会自动同步）。

CSV 列：时间、球坐标/速度、我方每台机器人的坐标/朝向/速度/角速度/是否踢球/
动作/离球距离，对方机器人坐标。
"""

from __future__ import annotations

import csv
import json
import math
import os
import subprocess
import sys
import tempfile
import time

# 自动查找顺序：项目内 shots_log/（推荐放这里） > 容器内默认位置 > 系统临时目录
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DIRS = [
    os.path.join(_PROJECT_DIR, "shots_log"),
    "/tmp/soccer_shots",
    os.path.join(tempfile.gettempdir(), "soccer_shots"),
]

#: 轨迹图统一输出目录（已在 .gitignore 中排除）
PLOT_DIR = os.path.join(_PROJECT_DIR, "shot_plots")


#: 容器内 3v3 runner 的沙箱目录（不同版本路径不同，按优先级探测）
CONTAINER_SHOT_PATHS = (
    "/run/3v3_runner/team_1/data/var/log/booster_agent/soccer_shots/shots.jsonl",
    "/run/football_team_runner/team_1/data/var/log/booster_agent/soccer_shots/shots.jsonl",
    "/var/log/booster_agent/soccer_shots/shots.jsonl",
)
SIM_IMAGE_HINT = "virtual-robot/virtual-robot"
#: sync 拉取到本地的位置
SYNC_DIR = os.path.join(_PROJECT_DIR, "shots_log")


def _docker(args: list[str], timeout: int = 30) -> tuple[int, str]:
    """跑一条 docker 命令，返回 (returncode, stdout)。任何异常都吞掉。"""
    try:
        proc = subprocess.run(
            ["docker", *args], capture_output=True, text=True,
            timeout=timeout, encoding="utf-8", errors="replace",
        )
        return proc.returncode, proc.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def resolve_container(explicit: str | None = None) -> str:
    """定位仿真容器：显式 > 按镜像名自动探测。找不到返回空串。"""
    if explicit:
        return explicit
    code, out = _docker(["ps", "-a", "--format", "{{.Image}}\t{{.Names}}\t{{.State}}"])
    if code != 0:
        return ""
    running, stopped = [], []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        image, name, state = parts[0], parts[1], parts[2].strip().lower()
        if SIM_IMAGE_HINT in image:
            (running if state == "running" else stopped).append(name)
    return (running or stopped or [""])[0]


def container_shot_path(container: str) -> str:
    """返回容器内实际存在的 shots.jsonl 路径；没有则空串。"""
    for path in CONTAINER_SHOT_PATHS:
        code, out = _docker(
            ["exec", container, "bash", "-c",
             f"test -s {path} && echo yes || echo no"], timeout=15)
        if code == 0 and out.strip() == "yes":
            return path
    return ""


def sync_from_container(container: str | None = None, quiet: bool = False) -> str:
    """把容器内最新的 shots.jsonl 复制到项目 shots_log/，返回本地路径。

    找不到容器/文件时返回空串并打印一条提示（供 list 自动回退使用）。
    """
    name = resolve_container(container)
    if not name:
        if not quiet:
            print("[sync] 没找到仿真容器（用 docker ps -a 确认虚拟机器人已启动）")
        return ""
    src = container_shot_path(name)
    if not src:
        if not quiet:
            print(f"[sync] 容器 {name} 里没有 shots.jsonl（比赛尚未产生射门？）")
        return ""
    os.makedirs(SYNC_DIR, exist_ok=True)
    dst = os.path.join(SYNC_DIR, "shots.jsonl")
    code, err = _docker(["cp", f"{name}:{src}", dst], timeout=120)
    if code != 0:
        if not quiet:
            print(f"[sync] docker cp 失败: {err.strip()}")
        return ""
    size = os.path.getsize(dst)
    count = sum(1 for _ in iter_records(dst))
    if not quiet:
        print(f"[sync] {name}:{src}\n    -> {dst}\n    {size} 字节，{count} 次射门")
    return dst


def find_file(explicit: str | None, auto_sync: bool = True) -> str:
    """定位 shots.jsonl。显式给了路径就校验，否则按默认目录依次查找。

    显式给了目录（而不是文件）时，自动拼接其中的 shots.jsonl。
    本地找不到时，若 ``auto_sync`` 为真则尝试从仿真容器同步一份。
    """
    if explicit:
        if os.path.isdir(explicit):
            candidate = os.path.join(explicit, "shots.jsonl")
            if os.path.isfile(candidate):
                return candidate
            raise SystemExit(f"目录里没有 shots.jsonl: {explicit}")
        if os.path.isfile(explicit):
            return explicit
        raise SystemExit(f"找不到文件: {explicit}")
    for d in DEFAULT_DIRS:
        p = os.path.join(d, "shots.jsonl")
        if os.path.isfile(p):
            return p
    if auto_sync:
        print("[info] 本地没找到 shots.jsonl，尝试从仿真容器同步...")
        synced = sync_from_container()
        if synced:
            return synced
    raise SystemExit(
        "没找到 shots.jsonl。可以：\n"
        "  1) 比赛还在跑时直接跑 list（会自动从容器同步）；或\n"
        "  2) 手动同步：python tools/analyze_shots.py sync\n"
        "  3) 显式指定：python tools/analyze_shots.py list 你的路径/shots.jsonl\n"
        "已查找过的目录:\n  " + "\n  ".join(DEFAULT_DIRS)
    )


def iter_records(path: str):
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") == "shot":
                yield obj


def cmd_list(path: str) -> None:
    header = f"{'#':>4} {'kicker':>6} {'kind':>22} {'dur':>6} {'frames':>6} " \
             f"{'maxSpd':>7} {'travel':>7} {'toGoal':>7} {'closest':>8} " \
             f"{'goal?':>5} {'score':>9}"
    print(header)
    print("-" * len(header))
    for rec in iter_records(path):
        m, r = rec.get("meta", {}), rec.get("result", {})
        print(f"{m.get('id', 0):>4} {m.get('kicker', 0):>6} "
              f"{str(m.get('kind')):>22} {m.get('duration', 0):>6.2f} "
              f"{m.get('frames', 0):>6} "
              f"{str(r.get('max_ball_speed')):>7} "
              f"{str(r.get('ball_travel')):>7} "
              f"{str(r.get('toward_goal')):>7} "
              f"{str(r.get('closest_to_goal')):>8} "
              f"{str(r.get('crossed_goal_line')):>5} "
              f"{str(r.get('score_delta')):>9}")


def load_shot(path: str, shot_id: int) -> dict:
    for rec in iter_records(path):
        if rec.get("meta", {}).get("id") == shot_id:
            return rec
    raise SystemExit(f"没有编号为 {shot_id} 的射门")


def cmd_detail(path: str, shot_id: int) -> None:
    rec = load_shot(path, shot_id)
    print(json.dumps({k: v for k, v in rec.items() if k != "frames"},
                     ensure_ascii=False, indent=2))
    frames = rec.get("frames", [])
    print(f"\n逐帧共 {len(frames)} 帧，前 3 帧预览：")
    print(json.dumps(frames[:3], ensure_ascii=False, indent=2))


def cmd_csv(path: str, shot_id: int) -> None:
    rec = load_shot(path, shot_id)
    frames = rec.get("frames", [])
    cols = ["t", "dt", "phase", "ball_x", "ball_y", "ball_vx", "ball_vy", "ball_spd"]
    robot_ids = sorted({o["id"] for fr in frames for o in fr.get("ours", [])})
    for rid in robot_ids:
        for key in ("x", "y", "th", "vx", "vy", "spd", "w", "db", "k", "a"):
            cols.append(f"r{rid}_{key}")
    os.makedirs(PLOT_DIR, exist_ok=True)
    out = os.path.join(PLOT_DIR, f"shot_{shot_id}.csv")
    with open(out, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(cols)
        for fr in frames:
            ball = fr.get("ball") or {}
            row = {
                "t": fr.get("t"), "dt": fr.get("dt"), "phase": fr.get("ph"),
                "ball_x": ball.get("x"), "ball_y": ball.get("y"),
                "ball_vx": ball.get("vx"), "ball_vy": ball.get("vy"),
                "ball_spd": ball.get("spd"),
            }
            by_id = {o["id"]: o for o in fr.get("ours", [])}
            for rid in robot_ids:
                o = by_id.get(rid, {})
                for key in ("x", "y", "th", "vx", "vy", "spd", "w", "db", "k", "a"):
                    row[f"r{rid}_{key}"] = o.get(key)
            writer.writerow([row.get(c) for c in cols])
    print(f"已导出 {out}（{len(frames)} 帧，{len(cols)} 列）")


#: 浅色 / 深色两套配色
THEMES = {
    "dark": {
        "bg": "#1b2b1b", "pitch": "#22331f", "line": "#7fbf7f",
        "own_goal": "#ffffff", "opp_goal": "#ffff66",
        "our_robot": "#ff4444", "opp_robot": "#4aa3ff",
        "text": "#dddddd", "sub_text": "#888888",
        "start": "#66ddff", "end": "#ff5555",
    },
    "light": {
        "bg": "#ffffff", "pitch": "#eef7ef", "line": "#3f9142",
        "own_goal": "#37474f", "opp_goal": "#f9a825",
        "our_robot": "#d32f2f", "opp_robot": "#1976d2",
        "text": "#24352a", "sub_text": "#6b7f70",
        "start": "#00897b", "end": "#e53935",
    },
}


#: 射门瞬间（出脚）识别的经验阈值
SHOT_CONTACT_DIST_M = 0.75        # 出脚前机器人离球的最大距离（球半径 + 肢体裕量）
SHOT_LAUNCH_SPEED_MIN = 1.5       # 出脚后球速至少达到该值（m/s）才视为击球
SHOT_LAUNCH_ACCEL_MIN = 1.0       # 击球帧相对上一帧的最小提速（m/s）
SHOT_FLIGHT_PEAK_WINDOW_S = 0.9   # 统计后续飞行峰值球速的时间窗（秒）
SHOT_KICKER_PEAK_RATIO = 0.5      # 记录射门者的击球峰值达到全局该比例才优先采用


def _ball_transition_speed(frames: list, i: int) -> float | None:
    """第 i-1 帧到第 i 帧的球速（m/s）；数据缺失或时间差无效时返回 None。"""
    if i <= 0 or i >= len(frames):
        return None
    a = frames[i - 1].get("ball") or {}
    b = frames[i].get("ball") or {}
    if a.get("x") is None or a.get("y") is None \
            or b.get("x") is None or b.get("y") is None:
        return None
    ta, tb = frames[i - 1].get("t"), frames[i].get("t")
    if ta is None or tb is None:
        return None
    dt = float(tb) - float(ta)
    if dt <= 1e-6:
        return None
    return math.hypot(float(b["x"]) - float(a["x"]),
                      float(b["y"]) - float(a["y"])) / dt


def _nearest_our_robot(frames: list, idx: int):
    """返回该帧离球最近的我方机器人 ``(id, 距离)``；没有位置时返回 None。"""
    fr = frames[idx]
    ball = fr.get("ball") or {}
    bx, by = ball.get("x"), ball.get("y")
    if bx is None or by is None:
        return None
    best = None
    for o in fr.get("ours", []) or []:
        ox, oy = o.get("x"), o.get("y")
        if ox is None or oy is None:
            continue
        d = math.hypot(ox - bx, oy - by)
        if best is None or d < best[1]:
            best = (o.get("id"), d)
    return best


def _flight_peak_speed(frames: list, start_idx: int) -> float:
    """触球后时间窗内球达到的峰值速度（m/s），用于区分真射门和带球轻碰。"""
    t0 = frames[start_idx].get("t")
    if t0 is None:
        return 0.0
    peak = 0.0
    for j in range(start_idx + 1, len(frames)):
        tj = frames[j].get("t")
        if tj is None:
            continue
        if float(tj) - float(t0) > SHOT_FLIGHT_PEAK_WINDOW_S:
            break
        v = _ball_transition_speed(frames, j)
        if v is not None and v > peak:
            peak = v
    return peak


def find_shot_frame_index(frames: list, meta: dict | None = None) -> int:
    """定位「射门瞬间」对应的帧下标：出脚前最后一帧（球仍在脚下）。

    记录器以 ``Player.is_kicking`` 的上升沿作为会话起点，但那只是下发踢球
    指令的时刻——机器人可能还在助跑、带球调整数秒，因此不能直接拿首个
    ``k=True`` 的帧当作射门瞬间。这里改从逐帧球轨迹识别真正的出脚：

    1. 候选击球帧：相邻两帧球速从低速突然加速（``>= 1.5 m/s`` 且提速
       ``>= 1.0 m/s``），且击球前一刻有我方机器人贴近球（``<= 0.75 m``）；
    2. 用击球后时间窗内的峰值球速打分，过滤带球过程中的轻碰、拨球；
    3. 优先采用记录射门者本人的击球；若其峰值明显偏弱（如记录重叠），
       回退到全体候选；
    4. 同一段飞行中取最早的那次击球，返回其前一帧（球未离脚、球员站位的
       瞬间），保证「出脚」标记、球员位置和轨迹起点对齐。
    """
    meta = meta or {}
    n = len(frames)
    if n == 0:
        return 0

    candidates = []
    for i in range(1, n):
        v = _ball_transition_speed(frames, i)
        if v is None or v < SHOT_LAUNCH_SPEED_MIN:
            continue
        v_prev = _ball_transition_speed(frames, i - 1) or 0.0
        if v - v_prev < SHOT_LAUNCH_ACCEL_MIN:
            continue
        nearest = _nearest_our_robot(frames, i - 1)
        if nearest is None or nearest[1] > SHOT_CONTACT_DIST_M:
            continue
        candidates.append({
            "frame": i - 1,
            "speed": v,
            "robot": nearest[0],
            "peak": _flight_peak_speed(frames, i - 1),
        })

    if not candidates:
        # 兜底：识别不到击球瞬间时退回旧逻辑（首个踢球状态帧 / 最接近 start_t）
        for i, fr in enumerate(frames):
            if any(o.get("k") for o in fr.get("ours", []) or []):
                return i
        if meta.get("start_t") is not None:
            cand = [(abs((fr.get("t") or 0) - meta["start_t"]), i)
                    for i, fr in enumerate(frames) if fr.get("t") is not None]
            if cand:
                return min(cand)[1]
        return 0

    overall_peak = max(c["peak"] for c in candidates)
    kicker_cands = [c for c in candidates if c["robot"] == meta.get("kicker")]
    if kicker_cands and max(c["peak"] for c in kicker_cands) >= \
            SHOT_KICKER_PEAK_RATIO * overall_peak:
        pool = kicker_cands
    else:
        pool = candidates

    best_peak = max(c["peak"] for c in pool)
    tied = [c for c in pool if c["peak"] >= 0.95 * best_peak]
    best_speed = max(c["speed"] for c in tied)
    tied = [c for c in tied if c["speed"] >= 0.5 * best_speed]
    return min(tied, key=lambda c: c["frame"])["frame"]


def shot_snapshot(frames: list, meta: dict | None = None) -> dict:
    """返回射门瞬间（出脚前最后一帧）的球与双方机器人位置快照。

    字段结构与记录里的 ``pre`` 类似，但取自真正的击球时刻，而不是会话起点
    （下发踢球指令的瞬间）。供详情页展示和核对。
    """
    meta = meta or {}
    idx = find_shot_frame_index(frames, meta)
    fr = frames[idx] if frames else {}
    ball = fr.get("ball") or {}
    ball_xy = None
    if ball.get("x") is not None and ball.get("y") is not None:
        ball_xy = {"x": ball.get("x"), "y": ball.get("y")}

    def _robot(o, keys):
        return {k: o.get(k) for k in keys if o.get(k) is not None}

    ours = [_robot(o, ("id", "x", "y", "th", "a"))
            for o in fr.get("ours", []) or [] if o.get("x") is not None]
    opps = [_robot(o, ("id", "x", "y", "th"))
            for o in fr.get("opps", []) or [] if o.get("x") is not None]

    kicker = meta.get("kicker")
    kicker_pose = None
    for o in ours:
        if o.get("id") == kicker and ball_xy is not None:
            kicker_pose = dict(o)
            kicker_pose["db"] = round(
                math.hypot(o["x"] - ball_xy["x"], o["y"] - ball_xy["y"]), 4)
            break

    return {
        "frame": idx,
        "t": fr.get("t"),
        "ball": ball_xy,
        "pose": kicker_pose,
        "ours": ours,
        "opps": opps,
    }


def build_trajectory_svg(rec: dict, theme: str = "light") -> str:
    """把一条射门记录渲染成球场俯视轨迹图 SVG 字符串。

    球轨迹按速度渐变着色（慢=青，快=红），叠加射门瞬间双方机器人位置与球门线。
    纯字符串拼接，无外部依赖，可直接嵌入网页。
    """
    c = THEMES.get(theme, THEMES["light"])
    frames = rec.get("frames", [])
    meta = rec.get("meta", {})
    res = rec.get("result", {})

    goal_x = next((f["goal_x"] for f in frames if f.get("goal_x")), 7.0)
    half_goal = next((f["half_goal"] for f in frames if f.get("half_goal")), 1.3)
    half_l, half_w = goal_x, goal_x * 9.0 / 14.0    # 无场地宽度字段时按 14:9 估算

    scale, pad, top_pad = 46.0, 40.0, 56.0
    w = int(half_l * 2 * scale + pad * 2)
    h = int(half_w * 2 * scale + pad * 2 + top_pad)

    def sx(x):
        return pad + (x + half_l) * scale

    def sy(y):
        return top_pad + (half_w - y) * scale     # 球场 +y 向上，SVG y 向下

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
        f'viewBox="0 0 {w} {h}" font-family="system-ui,-apple-system,Segoe UI,sans-serif">',
        f'<rect width="{w}" height="{h}" fill="{c["bg"]}"/>',
        # 场地
        f'<rect x="{sx(-half_l):.1f}" y="{sy(half_w):.1f}" '
        f'width="{half_l*2*scale:.1f}" height="{half_w*2*scale:.1f}" '
        f'fill="{c["pitch"]}" stroke="{c["line"]}" stroke-width="2"/>',
        f'<line x1="{sx(0):.1f}" y1="{sy(half_w):.1f}" x2="{sx(0):.1f}" '
        f'y2="{sy(-half_w):.1f}" stroke="{c["line"]}" stroke-width="1.5" '
        f'stroke-opacity="0.7"/>',
        f'<circle cx="{sx(0):.1f}" cy="{sy(0):.1f}" r="{1.5*scale:.1f}" '
        f'fill="none" stroke="{c["line"]}" stroke-width="1.5" stroke-opacity="0.7"/>',
        f'<circle cx="{sx(0):.1f}" cy="{sy(0):.1f}" r="2.5" fill="{c["line"]}"/>',
        # 两个球门（左边己方，右边对方）
        f'<line x1="{sx(-half_l):.1f}" y1="{sy(half_goal):.1f}" '
        f'x2="{sx(-half_l):.1f}" y2="{sy(-half_goal):.1f}" '
        f'stroke="{c["own_goal"]}" stroke-width="6" stroke-linecap="round"/>',
        f'<line x1="{sx(half_l):.1f}" y1="{sy(half_goal):.1f}" '
        f'x2="{sx(half_l):.1f}" y2="{sy(-half_goal):.1f}" '
        f'stroke="{c["opp_goal"]}" stroke-width="6" stroke-linecap="round"/>',
    ]

    # ---- 定位「射门瞬间」：真正出脚前的那一帧 ----
    # 会话起点只是下发踢球指令的时刻，机器人可能还在跑位/调整，不能直接用
    # 首个踢球状态帧；必须按球轨迹找出脚瞬间，站位、出脚标记和轨迹分段才
    # 与球真正离脚的时刻一致。
    kick_idx = find_shot_frame_index(frames, meta)
    kick_frame = frames[kick_idx] if frames else {}

    # ---- 球轨迹：出脚前（助跑/来球）浅灰细线，出脚后按速度着色 ----
    speeds = [f["ball"]["spd"] for f in frames
              if f.get("ball") and f["ball"].get("spd") is not None]
    vmax = max(speeds) if speeds else 1.0
    for i, (a, b) in enumerate(zip(frames, frames[1:])):
        ba, bb = a.get("ball"), b.get("ball")
        if not ba or not bb or ba.get("x") is None or bb.get("x") is None:
            continue
        if i < kick_idx:
            # 出脚前：浅灰虚线，表示这是预录的来球/助跑段
            parts.append(
                f'<line x1="{sx(ba["x"]):.1f}" y1="{sy(ba["y"]):.1f}" '
                f'x2="{sx(bb["x"]):.1f}" y2="{sy(bb["y"]):.1f}" '
                f'stroke="#b9c9c0" stroke-width="1.8" stroke-dasharray="4 3" '
                f'stroke-linecap="round"/>')
            continue
        spd = bb.get("spd") or 0.0
        ratio = min(1.0, spd / vmax) if vmax > 0 else 0.0
        r = int(40 + 215 * ratio)
        g = int(220 - 190 * ratio)
        parts.append(
            f'<line x1="{sx(ba["x"]):.1f}" y1="{sy(ba["y"]):.1f}" '
            f'x2="{sx(bb["x"]):.1f}" y2="{sy(bb["y"]):.1f}" '
            f'stroke="rgb({r},{g},60)" stroke-width="3.2" stroke-linecap="round"/>'
        )

    # ---- 起点（来球位置）/ 出脚点 / 终点 ----
    pts = [(i, f["ball"]) for i, f in enumerate(frames)
           if f.get("ball") and f["ball"].get("x") is not None]
    if pts:
        _i0, p0 = pts[0]
        _i1, p1 = pts[-1]
        parts.append(f'<circle cx="{sx(p0["x"]):.1f}" cy="{sy(p0["y"]):.1f}" '
                     f'r="5" fill="none" stroke="#b9c9c0" stroke-width="2"/>')
        kb = kick_frame.get("ball")
        if kb and kb.get("x") is not None:
            parts.append(
                f'<circle cx="{sx(kb["x"]):.1f}" cy="{sy(kb["y"]):.1f}" '
                f'r="7" fill="#ffffff" stroke="{c["start"]}" stroke-width="2.5"/>')
            parts.append(
                f'<text x="{sx(kb["x"]):.1f}" y="{sy(kb["y"]) - 12:.1f}" '
                f'fill="{c["start"]}" font-size="11.5" font-weight="600" '
                f'text-anchor="middle">出脚</text>')
        parts.append(f'<circle cx="{sx(p1["x"]):.1f}" cy="{sy(p1["y"]):.1f}" '
                     f'r="6" fill="{c["end"]}"/>')

    # ---- 机器人：画「出脚那一刻」的位置（与出脚点同帧，保证对齐） ----
    def _robots(frame_ours, frame_opps):
        for o in frame_ours:
            if o.get("x") is None:
                continue
            parts.append(f'<circle cx="{sx(o["x"]):.1f}" cy="{sy(o["y"]):.1f}" '
                         f'r="9" fill="{c["our_robot"]}" fill-opacity="0.85"/>')
            th = o.get("th") or 0.0
            parts.append(
                f'<line x1="{sx(o["x"]):.1f}" y1="{sy(o["y"]):.1f}" '
                f'x2="{sx(o["x"] + 0.55 * math.cos(th)):.1f}" '
                f'y2="{sy(o["y"] + 0.55 * math.sin(th)):.1f}" '
                f'stroke="#ffffff" stroke-width="2"/>')
            parts.append(f'<text x="{sx(o["x"]):.1f}" y="{sy(o["y"]) - 14:.1f}" '
                         f'fill="{c["our_robot"]}" font-size="13" font-weight="600" '
                         f'text-anchor="middle">{o["id"]}</text>')
        for o in frame_opps:
            if o.get("x") is None:
                continue
            parts.append(f'<circle cx="{sx(o["x"]):.1f}" cy="{sy(o["y"]):.1f}" '
                         f'r="9" fill="none" stroke="{c["opp_robot"]}" '
                         f'stroke-width="2" stroke-opacity="0.85"/>')

    our_now = [o for o in kick_frame.get("ours", []) if o.get("x") is not None]
    opp_now = [o for o in kick_frame.get("opps", []) if o.get("x") is not None]
    if our_now or opp_now:
        _robots(our_now, opp_now)
    else:
        # 兜底：帧里没位置信息时退回 pre 快照
        pre = rec.get("pre") or {}
        _robots(pre.get("ours", []), pre.get("opps", []))

    # 标题 / 摘要 / 图例
    goal_txt = "进球" if res.get("crossed_goal_line") else "未越线"
    title = (f'射门 #{meta.get("id")}  ·  球员 {meta.get("kicker")}  ·  '
             f'{meta.get("kind")}  ·  {goal_txt}')
    parts.append(f'<text x="{pad}" y="24" fill="{c["text"]}" font-size="15" '
                 f'font-weight="600">{title}</text>')
    sub = (f'时长 {meta.get("duration")}s  ·  {meta.get("frames")} 帧  ·  '
           f'最高球速 {res.get("max_ball_speed")} m/s  ·  '
           f'朝球门净位移 {res.get("toward_goal")} m  ·  '
           f'比分变化 {res.get("score_delta")}')
    parts.append(f'<text x="{pad}" y="43" fill="{c["sub_text"]}" font-size="12.5">{sub}</text>')
    parts.append(f'<text x="{pad}" y="{h - 10}" fill="{c["sub_text"]}" font-size="12">'
                 f'轨迹颜色：青=慢 红=快（峰值 {vmax:.1f} m/s）　'
                 f'实心=我方 空心=对方　黄线=对方球门</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def cmd_plot(path: str, shot_id: int, theme: str = "light") -> None:
    """生成球场俯视 SVG 文件并打印路径。"""
    rec = load_shot(path, shot_id)
    svg = build_trajectory_svg(rec, theme=theme)
    os.makedirs(PLOT_DIR, exist_ok=True)
    out = os.path.join(PLOT_DIR, f"shot_{shot_id}_trajectory.svg")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(svg)
    print(f"已生成 {out}（{len(rec.get('frames', []))} 帧；浏览器双击即可查看）")


def cmd_plot_goals(path: str, lo: int, hi: int) -> None:
    """把编号 lo..hi 之间所有**进球**的射门各生成一张轨迹图。"""
    lo, hi = min(lo, hi), max(lo, hi)
    picked = []
    for rec in iter_records(path):
        sid = rec.get("meta", {}).get("id")
        if sid is None or not (lo <= sid <= hi):
            continue
        if (rec.get("result") or {}).get("crossed_goal_line"):
            picked.append(rec)
    if not picked:
        print(f"编号 {lo}~{hi} 之间没有进球的射门。")
        return
    os.makedirs(PLOT_DIR, exist_ok=True)
    for rec in picked:
        sid = rec["meta"]["id"]
        out = os.path.join(PLOT_DIR, f"shot_{sid}_trajectory.svg")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(build_trajectory_svg(rec, theme="light"))
        print(f"已生成 {out}")
    print(f"共 {len(picked)} 个进球（编号 "
          f"{', '.join(str(r['meta']['id']) for r in picked)}）")


def main(argv: list[str]) -> None:
    if len(argv) < 2:
        print(__doc__)
        return
    cmd = argv[1]
    if cmd == "list":
        cmd_list(find_file(argv[2] if len(argv) > 2 else None))
    elif cmd == "detail":
        if len(argv) < 3:
            raise SystemExit("用法: analyze_shots.py detail <编号> [路径]")
        cmd_detail(find_file(argv[3] if len(argv) > 3 else None), int(argv[2]))
    elif cmd == "csv":
        if len(argv) < 3:
            raise SystemExit("用法: analyze_shots.py csv <编号> [路径]")
        cmd_csv(find_file(argv[3] if len(argv) > 3 else None), int(argv[2]))
    elif cmd == "plot":
        if len(argv) < 3:
            raise SystemExit("用法: analyze_shots.py plot <编号> [路径]")
        cmd_plot(find_file(argv[3] if len(argv) > 3 else None), int(argv[2]))
    elif cmd in ("plot-goals", "goals"):
        # python tools/analyze_shots.py plot-goals <开始编号> <结束编号> [路径]
        if len(argv) < 4:
            raise SystemExit(
                "用法: analyze_shots.py plot-goals <开始编号> <结束编号> [路径]\n"
                "  例：plot-goals 1 20   -> 只给 1~20 号里进球的射门各生成一张轨迹图")
        cmd_plot_goals(find_file(argv[4] if len(argv) > 4 else None),
                       int(argv[2]), int(argv[3]))
    elif cmd == "sync":
        rest = [a for a in argv[2:] if not a.startswith("--")]
        watch = "--watch" in argv
        container = rest[0] if rest else None
        if not watch:
            sync_from_container(container)
            return
        # --watch：持续同步，供比赛进行中边跑边看
        print(f"[sync] 持续同步中（每 5 秒）。容器: {container or '自动探测'}；Ctrl+C 退出")
        last = -1
        try:
            while True:
                path = sync_from_container(container, quiet=True)
                if path:
                    n = sum(1 for _ in iter_records(path))
                    if n != last:
                        print(f"[sync] {time.strftime('%H:%M:%S')}  {n} 次射门  -> {path}")
                        last = n
                time.sleep(5)
        except KeyboardInterrupt:
            print("\n[sync] 已停止")
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)