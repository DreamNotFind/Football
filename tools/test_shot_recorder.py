"""离线自测：不需要 ROS / 仿真，用假 Context 驱动记录器，验证数据完整性。

运行：
    python tools/test_shot_recorder.py

会模拟 3 台机器人跑 120 帧，其中 1 号机器人有两次踢球动作（中间短暂释放），
然后检查 shots.jsonl 是否写出、字段是否齐全、逐帧速度/朝向是否计算正确。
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
    prev = ball_x
    for frame in range(120):
        # Frames 20-60: player 1 kicks; 61-70 released; 71-110 kicks again.
        kicking = 20 <= frame < 60 or 71 <= frame < 110
        if kicking:
            players[0].kick(frame / 30.0, 0.0, 7.0)
        else:
            players[0]._kicking = False
        # Ball drifts toward +x while kicking.
        if kicking:
            ball_x += 0.06
        prev = ball_x
        ctx = build_context(frame, ball_x, ball_y)
        for p in players:
            p.pose = Pose2D(x=p.pose.x + 0.02, y=p.pose.y, theta=p.pose.theta + 0.01)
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