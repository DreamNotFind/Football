"""射门数据记录器：低开销采样 + 后台线程落盘，用于赛后还原和分析每次射门。

设计要点
--------
``play()`` 每帧（约 30 Hz）调用 :meth:`ShotRecorder.observe`，这一步只做
内存操作：把当前帧的球、我方每台机器人、对方每台机器人、裁判状态和策略
角色拼成一个字典，压入环形缓冲。**绝不在 ``play()`` 里做文件 IO、字符串
格式化或 JSON 序列化**，这些都交给后台守护线程完成。

一次「射门」的判定
------------------
以 ``Player.is_kicking`` 的上升沿为起点（``Player.kick()`` 置 True，
``release_kick()`` / ``stop()`` 置 False），并在结束后继续录
``SHOT_RECORD_POSTROLL_FRAMES`` 帧观察球飞出后的轨迹。起点之前还会补录
``SHOT_RECORD_PREROLL_FRAMES`` 帧，因此能还原助跑、站位和瞄准过程。

会话结束时还会用逐帧球轨迹校验该球员是否**真的完成了射门**：击球前踢球者
贴近球、球速突增、随后峰值球速达到下限。没有真正射门（踢球任务空转、只
轻碰/带球，或会话被其他球员的射门重叠）的会话直接丢弃，不写入文件。

输出
----
``<目录>/shots.jsonl``，一行一个 JSON：

- 第一行是 ``{"type": "header", ...}``：写出时间、队伍编号、场地尺寸。
- 之后每一行是 ``{"type": "shot", ...}``：一次完整射门。

每次射门记录的内容（字段很多，目的就是能完整还原）：

- ``meta``：射门编号、射门球员、策略阶段、触发原因、开始/结束时刻、时长。
- ``pre``：射门开始瞬间球的位置，以及每台机器人的位置/朝向/速度/距离。
- ``kick_cmds``：所有实际下发的踢球指令（场地系方向、机体系方向、力度、
  球在机体系坐标、瞄准点、力度来源、目标是否朝球门），连续的相同指令会去重。
- ``frames``：逐帧快照，每帧包含球与双方所有机器人的位置、**速度**（由相邻
  帧差分得到）、**朝向与角速度**、踢球状态、动作标签、距离球/距离球门等。
- ``result``：球的最大速度、总位移、朝球门方向的位移、最接近球门的程度、
  是否越过门线、比分变化等结果指标。

取数据
------
启动时日志会打印 ``[shot_recorder] writing to <dir>/shots.jsonl``。
容器内默认在 ``/tmp/soccer_shots``；可以设环境变量 ``SOCCER_SHOT_LOG_DIR``
或改 ``param.SHOT_RECORD_DIR`` 指定目录。
用 ``tools/analyze_shots.py`` 可以列出所有射门摘要或导出单次射门的 CSV。
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
import time
from collections import deque

from ..param import (
    SHOT_RECORD_DIR,
    SHOT_RECORD_ENABLED,
    SHOT_RECORD_MAX_FRAMES,
    SHOT_RECORD_MAX_MB,
    SHOT_RECORD_POSTROLL_FRAMES,
    SHOT_RECORD_PREROLL_FRAMES,
    SHOT_RECORD_SHOT_CONTACT_M,
    SHOT_RECORD_SHOT_MIN_ACCEL_MPS2,
    SHOT_RECORD_SHOT_MIN_PEAK_MPS,
    SHOT_RECORD_SHOT_MIN_SPEED_MPS,
    SHOT_RECORD_SHOT_PEAK_WINDOW_S,
    SHOT_RECORD_SUMMARY_LOG,
)

_log = logging.getLogger(__name__)

__all__ = ["ShotRecorder"]


#: Candidate base directories, in priority order. The agent runs inside a
#: sandbox where ``/tmp`` is a private tmpfs that disappears when the match
#: ends, so the agent log directory (which the runner bind-mounts to
#: ``/run/3v3_runner/<team>/data/var/log``) is the only durable location.
_LOG_ROOTS = (
    "/var/log/booster_agent",          # sandboxed match: durable, mounted out
    "/run/3v3_runner",                 # runner data dir, if writable
)


def _resolve_dir(explicit: str) -> str:
    """Return the first writable output directory.

    Order: explicit config > ``SOCCER_SHOT_LOG_DIR`` > agent log dir >
    ``/tmp/soccer_shots`` > system temp. The log dir is preferred because the
    3v3 runner bind-mounts it out of the sandbox, so data survives the match.
    """
    if explicit:
        return explicit
    env = os.environ.get("SOCCER_SHOT_LOG_DIR")
    if env:
        return env
    for root in _LOG_ROOTS:
        if not os.path.isdir(root):
            continue
        candidate = os.path.join(root, "soccer_shots")
        try:
            os.makedirs(candidate, exist_ok=True)
            probe = os.path.join(candidate, ".write_probe")
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("ok")
            os.remove(probe)
            return candidate
        except OSError:
            continue
    if os.path.isdir("/tmp"):
        return "/tmp/soccer_shots"
    return os.path.join(tempfile.gettempdir(), "soccer_shots")


def _num(value, digits: int = 4):
    """Round a float for compact output; pass through None."""
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _score(context) -> list[int] | None:
    """Return [our_score, opponent_score] from the referee state."""
    game = context.game
    if game is None:
        return None
    our = game.get_team_state(context.team_id)
    if our is None:
        return None
    opp = None
    for team in game.teams:
        if team.team_number != context.team_id:
            opp = team
            break
    return [int(our.score), int(opp.score) if opp is not None else -1]


class ShotRecorder:
    """记录我方每次射门的全过程数据。所有方法都不会向调用方抛异常。"""

    def __init__(self, directory: str | None = None) -> None:
        self._enabled = bool(SHOT_RECORD_ENABLED)
        self._lock = threading.Lock()
        self._queue: list[dict] = []
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._file = None
        self._path: str | None = None
        self._bytes = 0
        self._part = 1

        # Rolling pre-roll buffer of frame snapshots.
        self._preroll: deque = deque(maxlen=max(0, SHOT_RECORD_PREROLL_FRAMES))
        # Per-player active session state.
        self._sessions: dict[int, dict] = {}
        self._prev_kicking: dict[int, bool] = {}
        # Previous poses for finite-difference velocity estimation.
        self._prev_ball: tuple[float, float, float] | None = None
        self._prev_robots: dict[int, tuple[float, float, float, float]] = {}
        self._shot_id = 0

        if not self._enabled:
            _log.info("[shot_recorder] disabled by SHOT_RECORD_ENABLED")
            return

        try:
            self._dir = _resolve_dir(directory if directory is not None
                                     else SHOT_RECORD_DIR)
            os.makedirs(self._dir, exist_ok=True)
            self._open_file()
            self._thread = threading.Thread(
                target=self._writer_loop, name="shot_recorder_writer", daemon=True,
            )
            self._thread.start()
            _log.info("[shot_recorder] writing to %s", self._path)
        except Exception as exc:                     # never break the match
            _log.warning("[shot_recorder] init failed, disabled: %s", exc)
            self._enabled = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def observe(self, context, players: list, store=None, phase: str | None = None) -> None:
        """每帧调用一次。只做内存操作，不做 IO。

        ``phase`` 由策略传入（如 "normal"），避免反向 import main 造成循环依赖。
        """
        if not self._enabled:
            return
        try:
            frame = self._build_frame(context, players, store, phase)
            self._preroll.append(frame)
            self._track_sessions(context, players, frame)
        except Exception as exc:
            _log.debug("[shot_recorder] observe skipped: %s", exc)

    def close(self) -> None:
        """结束记录：先把未完成的会话收尾，再等后台线程写完。"""
        if not self._enabled:
            return
        try:
            for pid in list(self._sessions):
                session = self._sessions.pop(pid, None)
                if session is not None:
                    self._finalize(session, reason="closed")
            self._stop.set()
            self._wake.set()
            if self._thread is not None:
                self._thread.join(timeout=3.0)
            if self._file is not None:
                self._file.flush()
                self._file.close()
                self._file = None
            _log.info("[shot_recorder] closed, %d shot(s), file=%s",
                      self._shot_id, self._path)
        except Exception as exc:
            _log.warning("[shot_recorder] close failed: %s", exc)

    # ------------------------------------------------------------------
    # Per-frame snapshot
    # ------------------------------------------------------------------

    def _build_frame(self, context, players: list, store, phase: str | None = None) -> dict:
        now = context.now
        dt = context.dt
        team_id = context.team_id
        field = context.field
        game = context.game

        # Ball position and velocity from the previous frame.
        ball = context.ball
        ball_part = None
        if ball is None:
            self._prev_ball = None
        else:
            vx = vy = None
            if self._prev_ball is not None and dt > 1e-6:
                px, py, pt = self._prev_ball
                if now - pt <= 1e-6 or now > pt:
                    vx = (ball.x - px) / max(now - pt, 1e-6)
                    vy = (ball.y - py) / max(now - pt, 1e-6)
            speed = None if vx is None else math.hypot(vx, vy)
            ball_part = {
                "x": _num(ball.x), "y": _num(ball.y),
                "vx": _num(vx), "vy": _num(vy), "spd": _num(speed),
                "age": _num(now - ball.last_seen_at, 2),
            }
            self._prev_ball = (ball.x, ball.y, now)

        goal_x = field.length / 2.0
        half_goal = field.goal_width / 2.0

        ours = []
        seen_ids = set()
        for p in players:
            pose = p.pose
            entry = {
                "id": p.id,
                "k": bool(p.is_kicking),
                "a": getattr(p, "action", ""),
            }
            if pose is None:
                entry["pose"] = None
                ours.append(entry)
                self._prev_robots.pop(p.id, None)
                continue
            seen_ids.add(p.id)
            vx = vy = wz = None
            prev = self._prev_robots.get(p.id)
            if prev is not None and dt > 1e-6:
                px, py, pth, pt = prev
                span = max(now - pt, 1e-6)
                vx = (pose.x - px) / span
                vy = (pose.y - py) / span
                wz = _wrap(pose.theta - pth) / span
            self._prev_robots[p.id] = (pose.x, pose.y, pose.theta, now)
            entry.update({
                "x": _num(pose.x), "y": _num(pose.y), "th": _num(pose.theta),
                "vx": _num(vx), "vy": _num(vy),
                "spd": _num(None if vx is None else math.hypot(vx, vy)),
                "w": _num(wz),
                "pen": p.is_penalized,
                "fall": bool(p.is_fallen),
                "mode": p.mode,
            })
            if ball is not None:
                entry["db"] = _num(math.hypot(pose.x - ball.x, pose.y - ball.y))
                entry["db_g"] = _num(goal_x - ball.x)
            ours.append(entry)
        for pid in list(self._prev_robots):
            if pid not in seen_ids and pid not in {p.id for p in players}:
                self._prev_robots.pop(pid, None)

        opps = []
        for rid, robot in (context.opponents or {}).items():
            pose = robot.pose
            if pose is None:
                continue
            opps.append({
                "id": rid, "x": _num(pose.x), "y": _num(pose.y),
                "th": _num(pose.theta),
                "db": _num(None if ball is None else
                           math.hypot(pose.x - ball.x, pose.y - ball.y)),
            })

        frame = {"t": _num(now, 3), "dt": _num(dt)}

        if game is not None:
            frame["g"] = {
                "s": game.state.value, "sp": game.set_play.value,
                "kt": int(game.kicking_team), "st": bool(game.stopped),
                "sec2": _num(game.secondary_time, 1),
                "left": int(game.secs_remaining),
            }
        frame["score"] = _score(context)
        frame["ball"] = ball_part
        frame["ours"] = ours
        frame["opps"] = opps

        # Strategy bookkeeping: current phase and role assignment.
        if phase is not None:
            frame["ph"] = phase
        attacker = getattr(store, "normal_attacker", None) if store else None
        taker = getattr(store, "kickoff_taker", None) if store else None
        frame["role"] = {"att": attacker, "taker": taker}

        frame["goal_x"] = _num(goal_x)
        frame["half_goal"] = _num(half_goal)
        frame["team"] = team_id
        return frame

    # ------------------------------------------------------------------
    # Session (one shot attempt) tracking
    # ------------------------------------------------------------------

    def _track_sessions(self, context, players: list, frame: dict) -> None:
        """维护每台机器人的踢球会话：上升沿开录，下降沿再录若干帧后收尾。"""
        now = context.now
        for p in players:
            pid = p.id
            kicking = bool(p.is_kicking)
            was = self._prev_kicking.get(pid, False)
            self._prev_kicking[pid] = kicking
            session = self._sessions.get(pid)

            if kicking and not was and not self._restart_pending(session):
                # 新的踢球动作开始。
                self._start_session(context, p, now, frame)
                continue

            if session is None:
                continue

            if kicking:
                # 仍在踢球：若上一段已收尾（球被释放后又踢），另开一段。
                if session.get("ending") is not None:
                    self._start_session(context, p, now, frame)
                    continue
                session["end_t"] = now
                self._extend(pid, frame)
                continue

            # 已结束踢球：第一次检测到下降沿时设置后录帧数。
            if session.get("ending") is None:
                session["ending"] = SHOT_RECORD_POSTROLL_FRAMES
                session["end_t"] = now
            elif session["ending"] > 0:
                session["ending"] -= 1
            self._extend(pid, frame)
            if session["ending"] <= 0:
                self._sessions.pop(pid, None)
                self._finalize(session)

    @staticmethod
    def _restart_pending(session: dict | None) -> bool:
        return session is not None and session.get("ending") is not None

    def _start_session(self, context, player, now: float, frame: dict) -> None:
        # 上一段仍在后录窗口内时先收尾，避免被新会话覆盖而丢失数据。
        pending = self._sessions.pop(player.id, None)
        if pending is not None:
            self._finalize(pending, reason="interrupted_by_next_kick")
        kick = getattr(player, "last_kick", None) or {}
        pose = player.pose
        ball = context.ball
        pre = {
            "kicker": player.id,
            "action": getattr(player, "action", ""),
            "pose": None if pose is None else {
                "x": _num(pose.x), "y": _num(pose.y), "th": _num(pose.theta),
                "db": _num(None if ball is None else
                           math.hypot(pose.x - ball.x, pose.y - ball.y)),
            },
            "ball": None if ball is None else {"x": _num(ball.x), "y": _num(ball.y)},
            "ours": [{k: v for k, v in o.items() if k in ("id", "x", "y", "th", "a")}
                     for o in frame.get("ours", [])],
            "opps": [{k: v for k, v in o.items() if k in ("id", "x", "y", "th")}
                     for o in frame.get("opps", [])],
            "score": frame.get("score"),
            "phase": frame.get("ph"),
            "game": frame.get("g"),
        }
        frames = list(self._preroll)
        session = {
            "id": self._next_id(),
            "kicker": player.id,
            "kind": kick.get("source") or "unknown",
            "start_t": now,
            "end_t": now,
            "ending": None,
            "pre": pre,
            "cmds": [],
            "frames": frames,
            # 当前帧（上升沿）在 frames 中的下标；之前的是预录帧，不算本次射门
            "start_idx": max(0, len(frames) - 1),
            "last_cmd": None,
            "score0": frame.get("score"),
        }
        if kick:
            session["last_cmd"] = self._cmd_of(kick)
            session["cmds"].append(session["last_cmd"])
        self._sessions[player.id] = session

    def _extend(self, pid: int, frame: dict) -> None:
        """把当前帧追加进会话；超过上限则以 max_frames 收尾。"""
        session = self._sessions.get(pid)
        if session is None:
            return
        session["frames"].append(frame)
        if len(session["frames"]) >= SHOT_RECORD_MAX_FRAMES:
            self._sessions.pop(pid, None)
            self._finalize(session, reason="max_frames")

    def note_kick(self, player, kick: dict) -> None:
        """Player.kick() 每次下发指令时调用，只记录控制量（无 IO）。"""
        if not self._enabled:
            return
        session = self._sessions.get(player.id)
        if session is None:
            return
        cmd = self._cmd_of(kick)
        if cmd != session.get("last_cmd"):
            session["cmds"].append(cmd)
            session["last_cmd"] = cmd

    def _cmd_of(self, kick: dict) -> dict:
        return {
            "t": _num(kick.get("t"), 3),
            "dir": _num(kick.get("direction_field")),
            "dir_body": _num(kick.get("direction_body")),
            "pw": _num(kick.get("power"), 2),
            "src": kick.get("source"),
            "aim": [_num(v) for v in kick["aim"]] if kick.get("aim") else None,
            "aim_goal": kick.get("aims_at_goal"),
            "ball_body": [_num(kick.get("ball_x_body")), _num(kick.get("ball_y_body"))],
        }

    def _next_id(self) -> int:
        self._shot_id += 1
        return self._shot_id

    # ------------------------------------------------------------------
    # Finalize: compute result metrics and hand off to the writer thread
    # ------------------------------------------------------------------

    def _finalize(self, session: dict, reason: str = "released") -> None:
        try:
            real = self._has_real_shot(session)
        except Exception as exc:
            _log.debug("[shot_recorder] shot check failed: %s", exc)
            real = False
        if not real:
            # 会话结束但该球员没有真正完成射门（空转/轻碰/被重叠覆盖），不保存。
            if SHOT_RECORD_SUMMARY_LOG:
                _log.info("[shot_recorder] skip #%d kicker=%s kind=%s reason=%s "
                          "(no actual shot)", session.get("id"),
                          session.get("kicker"), session.get("kind"), reason)
            return
        try:
            record = self._build_record(session, reason)
        except Exception as exc:
            _log.debug("[shot_recorder] finalize failed: %s", exc)
            return
        with self._lock:
            self._queue.append(record)
        self._wake.set()
        if SHOT_RECORD_SUMMARY_LOG:
            r = record.get("result") or {}
            _log.info(
                "[shot] #%d kicker=%s kind=%s frames=%d dur=%.2fs "
                "max_spd=%s travel=%s to_goal=%s crossed=%s score=%s",
                record["meta"]["id"], record["meta"]["kicker"],
                record["meta"]["kind"], record["meta"]["frames"],
                record["meta"]["duration"],
                r.get("max_ball_speed"), r.get("ball_travel"),
                r.get("toward_goal"), r.get("crossed_goal_line"),
                r.get("score_delta"),
            )

    # ------------------------------------------------------------------
    # Real-shot validation
    # ------------------------------------------------------------------

    @staticmethod
    def _ball_speed_between(frames: list, i: int) -> float | None:
        """第 i-1 帧到第 i 帧的球速 (m/s)。缺数据/时间差无效返回 None。"""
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

    @staticmethod
    def _kicker_ball_dist(frame: dict, kicker) -> float | None:
        """该帧里踢球者（记录会话所属球员）离球的距离。"""
        ball = frame.get("ball") or {}
        bx, by = ball.get("x"), ball.get("y")
        if bx is None or by is None:
            return None
        for o in frame.get("ours", []) or []:
            if o.get("id") != kicker:
                continue
            ox, oy = o.get("x"), o.get("y")
            if ox is None or oy is None:
                return None
            return math.hypot(float(ox) - float(bx), float(oy) - float(by))
        return None

    @classmethod
    def _flight_peak_speed(cls, frames: list, start_idx: int) -> float:
        """触球后时间窗内球达到的峰值速度 (m/s)，用于区分射门和轻碰。"""
        t0 = frames[start_idx].get("t")
        if t0 is None:
            return 0.0
        peak = 0.0
        for j in range(start_idx + 1, len(frames)):
            tj = frames[j].get("t")
            if tj is None:
                continue
            if float(tj) - float(t0) > SHOT_RECORD_SHOT_PEAK_WINDOW_S:
                break
            v = cls._ball_speed_between(frames, j)
            if v is not None and v > peak:
                peak = v
        return peak

    @classmethod
    def _has_real_shot(cls, session: dict) -> bool:
        """会话内该球员是否真的完成了一次有效射门。

        只看会话开始帧及之后的球轨迹（``start_idx`` 之前的预录帧不算），
        要求：球速从慢突然加快、击球前该球员贴近球、后续峰值球速达标。
        这样只轻碰/带球或从未触球的会话会被丢弃。
        """
        frames = session.get("frames") or []
        if len(frames) < 2:
            return False
        kicker = session.get("kicker")
        start_idx = int(session.get("start_idx") or 0)
        for i in range(max(1, start_idx), len(frames)):
            v = cls._ball_speed_between(frames, i)
            if v is None or v < SHOT_RECORD_SHOT_MIN_SPEED_MPS:
                continue
            v_prev = cls._ball_speed_between(frames, i - 1) or 0.0
            if v - v_prev < SHOT_RECORD_SHOT_MIN_ACCEL_MPS2:
                continue
            dist = cls._kicker_ball_dist(frames[i - 1], kicker)
            if dist is None or dist > SHOT_RECORD_SHOT_CONTACT_M:
                continue
            if cls._flight_peak_speed(frames, i - 1) < SHOT_RECORD_SHOT_MIN_PEAK_MPS:
                continue
            return True
        return False

    def _build_record(self, session: dict, reason: str) -> dict:
        frames = session["frames"]
        field_goal_x = None
        half_goal = None
        max_speed = 0.0
        travel = 0.0
        toward_goal = 0.0
        closest = None
        crossed = False
        first_ball = None
        last_ball = None
        prev_xy = None
        score_end = None

        for fr in frames:
            goal_x = fr.get("goal_x")
            if goal_x is not None:
                field_goal_x = goal_x
            if fr.get("half_goal") is not None:
                half_goal = fr["half_goal"]
            if fr.get("score") is not None:
                score_end = fr["score"]
            ball = fr.get("ball")
            if ball is None or ball.get("x") is None:
                continue
            x, y = ball["x"], ball["y"]
            if first_ball is None:
                first_ball = (x, y)
            if prev_xy is not None:
                dx, dy = x - prev_xy[0], y - prev_xy[1]
                travel += math.hypot(dx, dy)
                if field_goal_x is not None:
                    toward_goal += dx
            prev_xy = (x, y)
            last_ball = (x, y)
            spd = ball.get("spd")
            if spd is not None and spd > max_speed:
                max_speed = spd
            if field_goal_x is not None:
                gap = field_goal_x - x
                if closest is None or gap < closest:
                    closest = gap
                # 球越过对方门线且落在门柱宽度内，视为进球/出界候选。
                if half_goal is not None and x >= field_goal_x and abs(y) <= half_goal:
                    crossed = True

        score_delta = None
        if session.get("score0") is not None and score_end is not None:
            s0, s1 = session["score0"], score_end
            score_delta = [s1[0] - s0[0], s1[1] - s0[1]]

        return {
            "type": "shot",
            "meta": {
                "id": session["id"],
                "kicker": session["kicker"],
                "kind": session["kind"],
                "start_t": _num(session["start_t"], 3),
                "end_t": _num(session["end_t"], 3),
                "duration": _num(session["end_t"] - session["start_t"], 3),
                "frames": len(frames),
                "reason": reason,
            },
            "pre": session["pre"],
            "kick_cmds": session["cmds"],
            "result": {
                "first_ball": [_num(v) for v in first_ball] if first_ball else None,
                "last_ball": [_num(v) for v in last_ball] if last_ball else None,
                "ball_travel": _num(travel, 3),
                "toward_goal": _num(toward_goal, 3),
                "max_ball_speed": _num(max_speed, 3),
                "closest_to_goal": _num(closest, 3),
                "crossed_goal_line": crossed,
                "score_delta": score_delta,
            },
            "frames": frames,
        }

    # ------------------------------------------------------------------
    # Background writer
    # ------------------------------------------------------------------

    def _open_file(self) -> None:
        name = "shots.jsonl" if self._part == 1 else f"shots_{self._part:04d}.jsonl"
        self._path = os.path.join(self._dir, name)
        self._file = open(self._path, "a", encoding="utf-8")
        self._bytes = 0
        try:
            self._bytes = os.path.getsize(self._path)
        except OSError:
            self._bytes = 0
        if self._bytes == 0:
            header = {
                "type": "header",
                "written_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "team_id": None,
                "note": "每次射门一行 type=shot，含逐帧球与双方机器人状态",
            }
            self._write_line(header)

    def _write_line(self, obj: dict) -> None:
        if self._file is None:
            return
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        self._file.write(line + "\n")
        self._bytes += len(line) + 1

    def _writer_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=1.0)
            self._wake.clear()
            with self._lock:
                batch, self._queue = self._queue, []
            if not batch:
                continue
            try:
                for record in batch:
                    self._write_line(record)
                if self._file is not None:
                    self._file.flush()
                limit = max(1, SHOT_RECORD_MAX_MB) * 1024 * 1024
                if self._bytes >= limit:
                    if self._file is not None:
                        self._file.close()
                    self._part += 1
                    self._open_file()
                    _log.info("[shot_recorder] rotated to %s", self._path)
            except Exception as exc:
                _log.warning("[shot_recorder] write failed: %s", exc)


def _wrap(angle: float) -> float:
    """Normalize an angle to (-pi, pi] for angular-velocity estimation."""
    while angle > math.pi:
        angle -= 2.0 * math.pi
    while angle < -math.pi:
        angle += 2.0 * math.pi
    return angle