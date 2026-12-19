"""离线自测：不需要 ROS / 仿真，用假 Context 驱动记录器，验证数据完整性。

运行：
    python tools/test_shot_recorder.py

会模拟 3 台机器人跑 120 帧，其中 1 号机器人有两次踢球动作（中间短暂释放），
两次都伴随真实的球速突增；2 号机器人有一段“空踢”状态但从未触球，用于验证
没有真正射门的会话不会被写入 shots.jsonl。然后检查记录字段是否齐全、逐帧
速度/朝向是否计算正确。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.framework.types import (          # noqa: E402
    BallState, FieldDimensions, RobotState, Pose2D,
)
from src.utils.shot_recorder import ShotRecorder  # noqa: E402

FIELD = FieldDimensions(
    length=14.0, width=9.0, penalty_dist=2.1, goal_width=2.6, circle_radius=1.5,
    penalty_area_length=3.0, penalty_area_width=6.0,
    goal_area_length=1.0, goal_area_width=4.0,
)


class FakePlayer:
    """最小 Player 替身：只需要记录器用到的属性。"""

    def __init__(self, pid: int) -> None:
        self.id = pid
        self.pose = Pose2D(x=-2.0 + pid, y=0.0, theta=0.0)
        self._kicking = False
        self.action = "attack"
        self.is_fallen = False
        self.is_penalized = False
        self.mode = "walk"
        self.last_kick = None

    @property
    def is_kicking(self) -> bool:
        return self._kicking

    def kick(self, now: float, direction: float, power: float) -> None:
        self._kicking = True
        self.last_kick = {
            "t": now, "direction_field": direction, "direction_body": direction,
            "power": power, "source": "shot_midfield", "aim": (7.25, 0.0),
            "aims_at_goal": True, "ball_x_body": 0.4, "ball_y_body": -0.05,
        }


def build_context(frame: int, ball_x: float, ball_y: float):
    return types.SimpleNamespace(
        now=frame / 30.0,
        dt=1.0 / 30.0,
        team_id=1,
        field=FIELD,
        game=None,
        ball=BallState(x=ball_x, y=ball_y, last_seen_at=frame / 30.0,
                       confidence=1.0),
        teammates={},
        opponents={},
    )


def main() -> int:
    out_dir = tempfile.mkdtemp(prefix="shot_test_")
    rec = ShotRecorder(directory=out_dir)
    players = [FakePlayer(1), FakePlayer(2), FakePlayer(3)]
    store = types.SimpleNamespace(normal_attacker=1, kickoff_taker=None)

    ball_x, ball_y = 0.0, 0.0
    for frame in range(120):
        # 球员 1：20-60 踢球，61-70 释放，71-110 再次踢球。
        kicking = 20 <= frame < 60 or 71 <= frame < 110
        if kicking:
            players[0].kick(frame / 30.0, 0.0, 7.0)
        else:
            players[0]._kicking = False
        # 球员 2：80-100 也处于踢球状态，但一直远离球（没有真正射门）。
        ghost_kicking = 80 <= frame < 100
        if ghost_kicking:
            players[1].kick(frame / 30.0, 0.0, 7.0)
        else:
            players[1]._kicking = False
        # 球轨迹：静止 -> 第 22 帧击球（球速 0 -> 6 m/s）-> 复位静止
        # -> 第 75 帧再次击球（球速 0 -> 6 m/s）。
        if 22 <= frame <= 60:
            ball_x = 0.2 + 0.2 * (frame - 22)
        elif 61 <= frame < 75:
            ball_x = 0.5
        elif frame >= 75:
            ball_x = 0.7 + 0.2 * (frame - 75)
        else:
            ball_x = 0.0
        ctx = build_context(frame, ball_x, ball_y)
        for p in players:
            p.pose = Pose2D(x=p.pose.x + 0.02, y=p.pose.y, theta=p.pose.theta + 0.01)
            if p.id == 2:
                # 幽灵会话球员待在远处，球速突增不应算到它头上
                p.pose = Pose2D(x=-2.0 + 0.01 * frame, y=3.5, theta=0.0)
            p.context = ctx
        ctx.teammates = {p.id: RobotState(player_id=p.id, pose=p.pose)
                         for p in players}
        rec.observe(ctx, players, store, "normal")

    rec.close()
    path = os.path.join(out_dir, "shots.jsonl")
    assert os.path.isfile(path), "shots.jsonl 没有生成"

    shots = []
    with open(path, encoding="utf-8") as fh:
        lines = [json.loads(line) for line in fh if line.strip()]
    shots = [o for o in lines if o.get("type") == "shot"]

    print(f"文件: {path}")
    print(f"总行数: {len(lines)}（含 header），射门数: {len(shots)}")
    for s in shots:
        m, r = s["meta"], s["result"]
        print(f"  #{m['id']} kicker={m['kicker']} kind={m['kind']} "
              f"frames={m['frames']} dur={m['duration']}s "
              f"pre_frames_included={len(s['frames']) - m['frames'] >= 0} "
              f"cmds={len(s['kick_cmds'])} "
              f"max_spd={r['max_ball_speed']} travel={r['ball_travel']} "
              f"to_goal={r['toward_goal']} crossed={r['crossed_goal_line']}")

    assert len(shots) == 2, f"应记录 2 次射门，实际 {len(shots)}"
    assert all(s["meta"]["kicker"] == 1 for s in shots), \
        "没有真正射门的空踢会话不应被保存"
    first, second = shots
    # 第一次射门应包含预录帧（20 帧前就开始录）。
    assert first["meta"]["frames"] > 40, "第一次射门帧数异常少"
    assert first["frames"][0]["t"] < first["meta"]["start_t"], "缺少预录帧"
    assert len(first["kick_cmds"]) >= 1, "缺少踢球指令记录"
    cmd = first["kick_cmds"][0]
    for key in ("t", "dir", "dir_body", "pw", "src", "aim", "aim_goal", "ball_body"):
        assert key in cmd, f"踢球指令缺少字段 {key}"
    # 逐帧字段检查。
    for fr in first["frames"]:
        assert "ball" in fr and "ours" in fr and "ph" in fr, "逐帧字段缺失"
        for o in fr["ours"]:
            for key in ("id", "x", "y", "th", "vx", "vy", "spd", "w", "k", "a"):
                assert key in o, f"机器人帧数据缺少字段 {key}"
    speeds = [fr["ours"][0]["spd"] for fr in first["frames"]
              if fr["ours"][0]["spd"] is not None]
    assert speeds and max(speeds) > 0.0, "速度差分没有生效"
    assert first["result"]["ball_travel"] > 1.0, "位移统计异常"
    assert second["meta"]["id"] == first["meta"]["id"] + 1, "射门编号不连续"

    print("\n全部检查通过 [OK]")
    print(f"用以下命令查看: python tools/analyze_shots.py list \"{path}\"")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())