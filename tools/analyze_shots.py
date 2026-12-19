"""射门数据查看与导出工具（不影响策略运行，可随时使用）。

用法
----
    python tools/analyze_shots.py list   [shots.jsonl]   # 列表：每次射门的摘要
    python tools/analyze_shots.py detail <编号> [路径]    # 单次射门全部指令
    python tools/analyze_shots.py csv    <编号> [路径]   # 逐帧数据导出 CSV
    python tools/analyze_shots.py plot   <编号> [路径]   # 生成球场俯视轨迹图 SVG

不写路径时自动在 /tmp/soccer_shots 或系统临时目录的 soccer_shots 里找
shots.jsonl。若把文件拷到本地，直接传入路径即可。

CSV 列：时间、球坐标/速度、我方每台机器人的坐标/朝向/速度/角速度/是否踢球/
动作/离球距离，对方机器人坐标。
"""

from __future__ import annotations

import csv
import json
import os
import sys
import tempfile

# 自动查找顺序：项目内 shots_log/（推荐放这里） > 容器内默认位置 > 系统临时目录
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DIRS = [
    os.path.join(_PROJECT_DIR, "shots_log"),
    "/tmp/soccer_shots",
    os.path.join(tempfile.gettempdir(), "soccer_shots"),
]

#: 轨迹图统一输出目录（已在 .gitignore 中排除）
PLOT_DIR = os.path.join(_PROJECT_DIR, "shot_plots")


def find_file(explicit: str | None) -> str:
    """定位 shots.jsonl。显式给了路径就校验，否则按默认目录依次查找。

    显式给了目录（而不是文件）时，自动拼接其中的 shots.jsonl。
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
    raise SystemExit(
        "没找到 shots.jsonl。可以：\n"
        "  1) 不写路径，先把文件放到项目下的 shots_log/ 目录；或\n"
        "  2) 显式指定：python tools/analyze_shots.py list 你的路径/shots.jsonl\n"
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


def cmd_plot(path: str, shot_id: int) -> None:
    """生成球场俯视 SVG：球轨迹按速度着色，叠加双方位置与门线。"""
    rec = load_shot(path, shot_id)
    frames = rec.get("frames", [])
    meta = rec.get("meta", {})
    res = rec.get("result", {})

    goal_x = next((f["goal_x"] for f in frames if f.get("goal_x")), 7.0)
    half_goal = next((f["half_goal"] for f in frames if f.get("half_goal")), 1.3)
    half_l, half_w = goal_x, goal_x * 9.0 / 14.0    # 无场地宽度字段时按 14:9 估算

    scale, pad = 46.0, 40.0
    w = int(half_l * 2 * scale + pad * 2)
    h = int(half_w * 2 * scale + pad * 2)

    def sx(x):
        return pad + (x + half_l) * scale

    def sy(y):
        return pad + (half_w - y) * scale     # 球场 +y 向上，SVG y 向下

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
        f'viewBox="0 0 {w} {h}">',
        f'<rect width="{w}" height="{h}" fill="#1b2b1b"/>',
        # 场地线
        f'<rect x="{sx(-half_l):.1f}" y="{sy(half_w):.1f}" '
        f'width="{half_l*2*scale:.1f}" height="{half_w*2*scale:.1f}" '
        f'fill="none" stroke="#7fbf7f" stroke-width="2"/>',
        f'<line x1="{sx(0):.1f}" y1="{sy(half_w):.1f}" '
        f'x2="{sx(0):.1f}" y2="{sy(-half_w):.1f}" stroke="#7fbf7f" stroke-width="1.5"/>',
        f'<circle cx="{sx(0):.1f}" cy="{sy(0):.1f}" r="{1.5*scale:.1f}" '
        f'fill="none" stroke="#7fbf7f" stroke-width="1.5"/>',
        # 两个球门
        f'<line x1="{sx(-half_l):.1f}" y1="{sy(half_goal):.1f}" '
        f'x2="{sx(-half_l):.1f}" y2="{sy(-half_goal):.1f}" '
        f'stroke="#ffffff" stroke-width="6"/>',
        f'<line x1="{sx(half_l):.1f}" y1="{sy(half_goal):.1f}" '
        f'x2="{sx(half_l):.1f}" y2="{sy(-half_goal):.1f}" '
        f'stroke="#ffff66" stroke-width="6"/>',
    ]

    # 球轨迹：逐段按速度着色（慢=青，快=红）
    speeds = [f["ball"]["spd"] for f in frames
              if f.get("ball") and f["ball"].get("spd") is not None]
    vmax = max(speeds) if speeds else 1.0
    for a, b in zip(frames, frames[1:]):
        ba, bb = a.get("ball"), b.get("ball")
        if not ba or not bb or ba.get("x") is None or bb.get("x") is None:
            continue
        spd = bb.get("spd") or 0.0
        ratio = min(1.0, spd / vmax) if vmax > 0 else 0.0
        r = int(40 + 215 * ratio)
        g = int(220 - 190 * ratio)
        parts.append(
            f'<line x1="{sx(ba["x"]):.1f}" y1="{sy(ba["y"]):.1f}" '
            f'x2="{sx(bb["x"]):.1f}" y2="{sy(bb["y"]):.1f}" '
            f'stroke="rgb({r},{g},60)" stroke-width="3" stroke-linecap="round"/>'
        )

    # 起点与终点标记
    pts = [f["ball"] for f in frames if f.get("ball") and f["ball"].get("x") is not None]
    if pts:
        p0, p1 = pts[0], pts[-1]
        parts.append(f'<circle cx="{sx(p0["x"]):.1f}" cy="{sy(p0["y"]):.1f}" '
                     f'r="6" fill="none" stroke="#66ddff" stroke-width="2"/>')
        parts.append(f'<circle cx="{sx(p1["x"]):.1f}" cy="{sy(p1["y"]):.1f}" '
                     f'r="6" fill="#ff5555"/>')

    # 机器人：射门瞬间（我方实心，对方空心）
    pre = rec.get("pre") or {}
    for o in pre.get("ours", []):
        if o.get("x") is None:
            continue
        parts.append(f'<circle cx="{sx(o["x"]):.1f}" cy="{sy(o["y"]):.1f}" '
                     f'r="9" fill="#ff4444" opacity="0.85"/>')
        parts.append(f'<line x1="{sx(o["x"]):.1f}" y1="{sy(o["y"]):.1f}" '
                     f'x2="{sx(o["x"] + 0.55 * __import__("math").cos(o.get("th") or 0)):.1f}" '
                     f'y2="{sy(o["y"] + 0.55 * __import__("math").sin(o.get("th") or 0)):.1f}" '
                     f'stroke="#ffffff" stroke-width="2"/>')
        parts.append(f'<text x="{sx(o["x"]):.1f}" y="{sy(o["y"]) - 14:.1f}" '
                     f'fill="#ffaaaa" font-size="13" text-anchor="middle">'
                     f'{o["id"]}</text>')
    for o in pre.get("opps", []):
        if o.get("x") is None:
            continue
        parts.append(f'<circle cx="{sx(o["x"]):.1f}" cy="{sy(o["y"]):.1f}" '
                     f'r="9" fill="none" stroke="#4aa3ff" stroke-width="2"/>')

    # 图例 / 摘要
    legend = (
        f'射门 #{meta.get("id")}  球员{meta.get("kicker")}  '
        f'{meta.get("kind")}  {meta.get("duration")}s  {meta.get("frames")}帧  '
        f'最高球速 {res.get("max_ball_speed")} m/s  '
        f'越线 {res.get("crossed_goal_line")}  比分 {res.get("score_delta")}'
    )
    parts.append(f'<text x="{pad}" y="24" fill="#dddddd" font-size="14">{legend}</text>')
    parts.append(f'<text x="{pad}" y="{h - 10}" fill="#888888" font-size="12">'
                 f'轨迹颜色：青=慢  红=快（峰值 {vmax:.1f} m/s）  '
                 f'红实心=我方  蓝空心=对方  黄线=对方球门</text>')
    parts.append("</svg>")

    os.makedirs(PLOT_DIR, exist_ok=True)
    out = os.path.join(PLOT_DIR, f"shot_{shot_id}_trajectory.svg")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(parts))
    print(f"已生成 {out}（{len(frames)} 帧；浏览器双击即可查看）")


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
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)