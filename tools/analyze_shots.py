"""射门数据查看与导出工具（不影响策略运行，可随时使用）。

用法
----
    python tools/analyze_shots.py list   [shots.jsonl]   # 列表：每次射门的摘要
    python tools/analyze_shots.py detail <编号> [路径]    # 单次射门全部指令
    python tools/analyze_shots.py csv    <编号> [路径]   # 逐帧数据导出 CSV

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

DEFAULT_DIRS = ["/tmp/soccer_shots",
                os.path.join(tempfile.gettempdir(), "soccer_shots")]


def find_file(explicit: str | None) -> str:
    if explicit:
        if os.path.isfile(explicit):
            return explicit
        raise SystemExit(f"找不到文件: {explicit}")
    for d in DEFAULT_DIRS:
        p = os.path.join(d, "shots.jsonl")
        if os.path.isfile(p):
            return p
    raise SystemExit("没找到 shots.jsonl，请显式传入路径。可用目录: "
                     + ", ".join(DEFAULT_DIRS))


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
    out = f"shot_{shot_id}.csv"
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
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)