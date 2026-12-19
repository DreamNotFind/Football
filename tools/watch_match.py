"""实时监测 3v3 比赛：比分、比分时间、事件时间线（进球 / 出界 / 定位球 / 犯规）。

两种用法
--------
1) **只看不跑**（比赛已经由 Studio 或 headless_match.py 跑起来了）::

       python tools/watch_match.py

2) **一边开赛一边监测**（等价于 headless_match.py + 本脚本，推荐）::

       python tools/watch_match.py --run

原理
----
- 比分/状态：轮询容器内 game-control 的 ``GET /status``（38383，只在容器内监听，
  所以走 ``docker exec <容器> curl``）。
- 事件时间线：增量读容器里的 ``events.jsonl``（记录 baseline 行号，之后
  ``tail -n +<baseline+1>`` 只取新增行），解析出进球、出界、定位球、犯规等。
- 每 ``--interval`` 秒刷新一次；状态行覆盖重写，事件行追加，互不干扰。

按 Ctrl+C 退出（``--run`` 模式下会先 POST /match/end 再安全收尾）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import headless_match as hm  # noqa: E402  复用容器定位/HTTP 封装

EVENTS_LOG = hm.EVENTS_LOG
AGENT_EXTRACT = hm.AGENT_EXTRACT


# ----------------------------------------------------------------------
# 事件翻译：把 referee 事件变成一行中文
# ----------------------------------------------------------------------

SIDE_CN = {"home": "我方", "away": "对方"}

SET_PLAY_CN = {
    "throwIn": "界外球",
    "cornerKick": "角球",
    "goalKick": "球门球",
    "directFreeKick": "直接任意球",
    "indirectFreeKick": "间接任意球",
    "penaltyKick": "点球",
    "kickOff": "开球",
    "noSetPlay": "无",
}

PENALTY_CN = {
    "illegalPosition": "站位违规",
    "illegalTouch": "非法触球",
    "fallenRobot": "机器人摔倒",
    "unsportingBehaviour": "非体育行为",
    "pushing": "推人",
    "leavingField": "离场",
    "incapableRobot": "机器人失效",
}

REASON_CN = {
    "ball_crossed_goal_line": "球越过球门线",
    "ball_out": "球出界",
    "unconfirmed_set_play_ball_out": "定位球出界，重罚",
    "indirect_goal_requirement_not_satisfied": "间接任意球未经过第二人触球",
    "no_robot_touched_ball": "长时间无机器人触球",
    "defender_set_play_interference": "防守方干扰定位球",
    "global_game_stuck": "比赛停滞",
    "ball_stuck": "球卡住",
    # 判罚类 reason（与 outcome.penalty 同名，直接翻译成人话）
    "illegalPosition": "站位违规",
    "illegalTouch": "非法触球",
    "fallenRobot": "机器人摔倒",
    "unsportingBehaviour": "非体育行为",
    "pushing": "推人",
    "leavingField": "擅自离场",
    "incapableRobot": "机器人失效",
    "enteredOpponentHalf": "越过半场",
}

#: 符号降级表。Windows 的 GBK 控制台无法编码 ⚽▶ 这类字符，reconfigure 失败时
#: 会发生 UnicodeEncodeError 直接把监测循环打崩，所以这里准备纯 ASCII 替代。
_ASCII_FALLBACK = {
    "⚽": "[GOAL]", "▶": ">", "■": "#", "⚠": "!", "⟳": "~", "🟨": "[PEN]",
    "✔": "+", "↻": "<", "⚑": "-", "❌": "X", "└": "\\", "—": "-",
}


def _encodable(text: str) -> bool:
    """当前 stdout 能否编码这段文本。"""
    enc = getattr(sys.stdout, "encoding", None) or "ascii"
    try:
        text.encode(enc)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def safe_text(text: str) -> str:
    """把无法编码的符号替换成 ASCII 版本。"""
    if _encodable(text):
        return text
    for sym, repl in _ASCII_FALLBACK.items():
        text = text.replace(sym, repl)
    return text


def _side(event: dict) -> str:
    actor = event.get("actor") or {}
    side = actor.get("side") or event.get("game", {}).get("kickingSide")
    return SIDE_CN.get(side, side or "?")


def _who(event: dict) -> str:
    """返回 '我方 robot2' / '对方' 这样的主体描述。"""
    actor = event.get("actor") or {}
    side = _side(event)
    robot = actor.get("robotName") or ""
    num = actor.get("playerNumber")
    if robot:
        return f"{side} {robot}"
    if num:
        return f"{side} {num}号"
    return side


def _reason(event: dict) -> str:
    outcome = event.get("outcome") or {}
    reason = outcome.get("reason") or ""
    return REASON_CN.get(reason, reason)


def describe(event: dict) -> tuple[str, str] | None:
    """把一个事件翻译成 (等级, 文本)。返回 None 表示不关心（噪声事件）。"""
    t = event.get("type") or ""
    game = event.get("game") or {}
    score = event.get("score") or {}
    score_txt = f"{score.get('home', 0)}:{score.get('away', 0)}"
    outcome = event.get("outcome") or {}
    evidence = event.get("evidence") or {}

    if t == "goal":
        return "GOAL", f"⚽ 进球！{_who(event)}  比分 {score_txt}  ({_reason(event)})"

    if t == "goal_disallowed_indirect":
        return "WARN", f"❌ 进球无效：{_who(event)}  —  {_reason(event)}  比分 {score_txt}"

    if t == "match_started":
        return "INFO", f"▶ 比赛开始  {score_txt}"

    if t == "match_finished":
        return "INFO", f"■ 比赛结束  最终比分 {score_txt}  ({_reason(event)})"

    if t == "global_game_stuck":
        # 同一次停滞随后必有一个 dropped_ball，这里只报一次，避免刷两行。
        return "WARN", f"⚠ 比赛停滞：{_reason(event)}（裁判坠球重新开始）"

    if t == "dropped_ball":
        # 与上一条 global_game_stuck 是同一个事件的两半，跳过不重复打印。
        return None

    if t == "penalty":
        pen = outcome.get("penalty") or ""
        pen_cn = PENALTY_CN.get(pen, pen)
        secs = outcome.get("seconds")
        sev = "ERROR" if (outcome.get("discipline") or {}).get("sentOff") else "WARN"
        summary = evidence.get("summary") or ""
        extra = f"  {_reason(event)}"
        if _reason(event) == "defender_set_play_interference":
            extra = "  防守方在定位球开出前触球"
        txt = f"🟨 判罚：{_who(event)}  {pen_cn}{f' {int(secs)}s' if secs else ''}{extra}"
        if summary:
            txt += f"\n       └ {summary}"
        return sev, txt

    if t == "penalty_complete":
        return "INFO", f"✔ 判罚结束：{_who(event)} 回到场上"

    if t == "set_play_retake":
        # 因犯规导致的重罚，紧随其后的 penalty 事件已说明原因，这里跳过避免重复。
        if outcome.get("reason") == "defender_set_play_interference":
            return None
        sp = SET_PLAY_CN.get(outcome.get("setPlay") or "", outcome.get("setPlay"))
        return "WARN", f"↻ {sp}重罚：{_who(event)}  —  {_reason(event)}  比分 {score_txt}"

    # 出界：定位球开始意味着球出界后重新开出
    if t.endswith("_start") and t.replace("_start", "") in (
        "throw_in", "corner_kick", "goal_kick",
    ):
        kind = {
            "throw_in": "界外球",
            "corner_kick": "角球",
            "goal_kick": "球门球",
        }[t.replace("_start", "")]
        boundary = evidence.get("boundary") or ""
        bound_txt = {"touch_line": "边线", "goal_line": "底线"}.get(boundary, boundary)
        extra = f"（{bound_txt}出界）" if bound_txt else ""
        return "EVENT", f"⚑ {kind}{extra}：由 {_who(event)} 开出"

    if t in ("direct_free_kick_start", "indirect_free_kick_start",
             "penalty_kick_start"):
        kind = {
            "direct_free_kick_start": "直接任意球",
            "indirect_free_kick_start": "间接任意球",
            "penalty_kick_start": "点球",
        }[t]
        return "EVENT", f"⚑ {kind}：由 {_who(event)} 开出"

    return None


# ----------------------------------------------------------------------
# 事件增量读取
# ----------------------------------------------------------------------

def count_lines(container: str) -> int:
    _code, out, _err = hm.exec_sh(
        container, f"wc -l < {EVENTS_LOG} 2>/dev/null || echo 0", timeout=10)
    try:
        return int((out or "0").strip().split()[0])
    except (ValueError, IndexError):
        return 0


def read_tail(container: str, start_line: int) -> list[dict]:
    """读 events.jsonl 从 start_line（1 基）开始的新行。"""
    _code, out, _err = hm.exec_sh(
        container, f"tail -n +{start_line} {EVENTS_LOG} 2>/dev/null", timeout=20)
    events = []
    for line in (out or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


# ----------------------------------------------------------------------
# 终端渲染
# ----------------------------------------------------------------------

LEVEL_COLOR = {
    "GOAL": "\033[1;92m",
    "WARN": "\033[1;93m",
    "ERROR": "\033[1;91m",
    "EVENT": "\033[96m",
    "INFO": "\033[37m",
}
RESET = "\033[0m"
CLEAR_LINE = "\r\033[K"


class Screen:
    """把「状态行」压在底部、事件行往上滚，互不覆盖。"""

    def __init__(self, use_color: bool = True) -> None:
        self.use_color = use_color
        self.has_status = False

    def event(self, level: str, text: str, stamp: str) -> None:
        if self.has_status:
            sys.stdout.write(CLEAR_LINE)
        color = LEVEL_COLOR.get(level, "") if self.use_color else ""
        end = RESET if self.use_color else ""
        prefix = {"GOAL": "  ", "WARN": "  ", "ERROR": "  "}.get(level, "  ")
        sys.stdout.write(f"{prefix}{stamp} {color}{safe_text(text)}{end}\n")
        sys.stdout.flush()
        self.has_status = False

    def status(self, text: str) -> None:
        sys.stdout.write(CLEAR_LINE + safe_text(text))
        sys.stdout.flush()
        self.has_status = True

    def note(self, text: str) -> None:
        if self.has_status:
            sys.stdout.write(CLEAR_LINE)
        sys.stdout.write(safe_text(text) + "\n")
        sys.stdout.flush()
        self.has_status = False


def match_clock(remaining: float) -> str:
    """把剩余秒数格式化成 mm:ss。"""
    if remaining is None or remaining <= 0:
        return "00:00"
    m, s = divmod(int(remaining), 60)
    return f"{m:02d}:{s:02d}"


def event_stamp(event: dict) -> str:
    """事件的时间戳：优先用事件自带的 timing.timeRemaining。

    ⚠️ 不能拿 `simTime` 直接减，那是仿真累计时钟（多场比赛后会是几千秒），
    算出来的剩余时间永远是负数。
    """
    timing = event.get("timing") or {}
    remaining = timing.get("timeRemaining") or timing.get("primaryTime")
    if isinstance(remaining, (int, float)):
        return f"[{match_clock(remaining)}]"
    return "[--:--]"


def status_line(status: dict) -> tuple[str, bool]:
    """构造底部状态栏文本，返回 (文本, 是否已结束)。"""
    match = status.get("match") or {}
    game = status.get("game") or {}
    score = match.get("score") or {}
    home = score.get("home", 0)
    away = score.get("away", 0)
    state = str(game.get("state") or "?").lower()
    set_play = game.get("setPlay") or game.get("set_play") or "noSetPlay"
    kicking = game.get("kickingSide") or ""
    sec2 = game.get("secondaryTime")

    time_left = None
    timing = match.get("timing") or match.get("time") or {}
    for key in ("timeRemaining", "remainingSeconds", "secondsRemaining"):
        if isinstance(timing.get(key), (int, float)):
            time_left = float(timing[key])
            break
    if time_left is None:
        for key in ("timeRemaining", "remainingSeconds"):
            if isinstance(match.get(key), (int, float)):
                time_left = float(match[key])
                break

    state_cn = {
        "playing": "进行中", "ready": "准备", "set": "就位",
        "finished": "已结束", "initial": "初始化",
    }.get(state, state)
    sp_cn = SET_PLAY_CN.get(set_play, set_play)
    if sp_cn == "无":
        sp_cn = ""

    clock = match_clock(time_left) if time_left is not None else "--:--"
    parts = [f"比分 {home}:{away}", f"剩余 {clock}", state_cn]
    if sp_cn:
        parts.append(sp_cn)
        if kicking:
            parts.append(f"({SIDE_CN.get(kicking, kicking)}开)")
    if isinstance(sec2, (int, float)) and sec2 > 0:
        parts.append(f"倒计时 {int(sec2)}s")
    finished = bool(match.get("isFinal")) or state == "finished"
    if finished:
        parts.append("已结束")
    return "  |  ".join(parts), finished


# ----------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------

def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="实时监测 3v3 比赛（比分、时间、进球/出界/定位球/犯规事件）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python tools/watch_match.py            # 只看已在跑的比赛\n"
            "  python tools/watch_match.py --run      # 先开赛再监测\n"
        ),
    )
    parser.add_argument("--run", action="store_true",
                        help="先启动无头比赛再监测（等价于 headless_match.py）")
    parser.add_argument("--teams", nargs=2, metavar=("TEAM1", "TEAM2"),
                        default=list(hm.DEFAULT_TEAMS),
                        help="--run 时的双方 agent id")
    parser.add_argument("--container", default="",
                        help="仿真容器名，留空自动探测")
    parser.add_argument("--port", type=int, default=38383,
                        help="game-control 端口（容器内），默认 38383")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="刷新间隔秒数，默认 1.0")
    parser.add_argument("--max-seconds", type=int, default=0,
                        help="--run 时的安全阀：超过该秒数主动结束；0 = 不限")
    parser.add_argument("--health-timeout", type=int, default=90,
                        help="--run 时等待 runner 就绪的秒数，默认 90")
    parser.add_argument("--keep-runner", action="store_true",
                        help="--run 结束后不清理 runner")
    parser.add_argument("--no-color", action="store_true", help="关闭颜色")
    parser.add_argument("--from-start", action="store_true",
                        help="从 events.jsonl 第 1 行开始回放（默认只看新增事件）")
    args = parser.parse_args(argv[1:])

    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass

    if hm.shutil.which("docker") is None:
        hm.log("[错误] 找不到 docker 命令。")
        return 2

    container = hm.resolve_container(args.container)
    if not container:
        hm.log("[错误] 没找到仿真容器。请先在 Booster Studio 启动虚拟机器人。")
        return 2

    screen = Screen(use_color=not args.no_color)

    # --run：先按 headless_match 的流程把比赛拉起来
    if args.run:
        teams = tuple(args.teams)
        ok, runner_dir = hm.check_env(container, teams, args.port)
        if not ok:
            return 2
        hm.stop_runner(container)
        if not hm.start_runner(container, runner_dir, teams):
            return 3
        if not hm.wait_health(container, args.port, args.health_timeout):
            return 3
        hm.log("[开赛] POST /match/start")
        if not hm.api_post(container, "/match/start", args.port):
            hm.log("[错误] /match/start 失败")
            return 4

    # 建立事件基线
    baseline = 1 if args.from_start else count_lines(container) + 1
    screen.note(f"监测中：容器 {container}  事件日志 {EVENTS_LOG}")
    screen.note(f"从第 {baseline} 行开始监听事件；按 Ctrl+C 退出")
    screen.note("-" * 72)

    started = time.time()
    finished = False
    failures = 0
    final_score = "?"

    try:
        while True:
            raw = hm.api_get(container, "/status", args.port, timeout=8)
            status = None
            if raw:
                try:
                    status = json.loads(raw)
                except json.JSONDecodeError:
                    status = None
            if status:
                failures = 0
                text, finished = status_line(status)
                screen.status(text)
                score = status.get("match", {}).get("score") or {}
                final_score = f"{score.get('home', 0)}:{score.get('away', 0)}"
            else:
                failures += 1
                if failures == 3:
                    screen.note("（暂时读不到 /status，继续重试...）")

            # 拉新事件
            new_events = read_tail(container, baseline)
            for ev in new_events:
                described = describe(ev)
                if described is None:
                    continue
                level, msg = described
                screen.event(level, msg, event_stamp(ev))
            if new_events:
                baseline += len(new_events)

            elapsed = int(time.time() - started)
            if args.run and args.max_seconds > 0 and elapsed >= args.max_seconds:
                screen.note(f"\n[结束] 达到 --max-seconds={args.max_seconds}")
                break
            if finished:
                screen.note("")
                break
            if not args.run and failures >= 30:
                screen.note("\n[退出] 连续 30 次读不到 /status，比赛可能未启动。")
                break

            time.sleep(args.interval)

    except KeyboardInterrupt:
        screen.note("")
        screen.note("[中断] 收到 Ctrl+C" + ("，正在安全收尾..." if args.run else ""))
    finally:
        # 把最后一批事件补上
        for ev in read_tail(container, baseline):
            described = describe(ev)
            if described:
                level, msg = described
                screen.event(level, msg, event_stamp(ev))

        if args.run and not args.keep_runner:
            screen.note("[收尾] POST /match/end 并清理进程")
            hm.api_post(container, "/match/end", args.port)
            time.sleep(2)
            hm.stop_runner(container)

        screen.note("")
        screen.note("=" * 60)
        screen.note(f"最终比分（我方:对方） = {final_score}")
        screen.note("=" * 60)

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))