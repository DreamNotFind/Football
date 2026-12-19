Simplified Version of Booster Champion 3v3 Soccer Tournament agent

This strategy framework has been greatly simplified to make it easier for players to implement, but it still needs optimization to achieve the best results. Players should try it out thoroughly in a simulation environment and only use it in the competition after successful debugging.

# How to use
1. Download [Booster Studio](https://studio.booster.tech/)
2. Open this project from Booster Studio
3. Waiting for environment prepare
4. Select a Virtual Robot
4. Just click "Activate, build, deploy and run agent"

# 版本管理（Git）

本项目已初始化为 Git 仓库，分支 `main`。每完成一次有意义的改动就存档一个版本：

```
git status                          # 1. 看哪些文件被改过
git diff                            # 2. 看具体改了什么（可加文件名只看一个文件）
git add -A                          # 3. 把改动放进暂存区
git commit -m "说明这次改了什么"     # 4. 存档成一次提交
git tag 赛前-v1                     # 5.（可选）给当前版本打标签，方便赛后对比
```

回退：`git checkout -- 文件` 丢弃单文件改动；`git reset --hard HEAD~1` 回到上一个版本。
实验性战术建议开分支：`git switch -c 试三前锋`，不满意就 `git switch main` 回来。
`build/`、`__pycache__/` 已加入 `.gitignore`，不会入库。

# 射门数据记录（分析射门策略用）

策略内置了射门数据记录器：每次我方射门都会自动采一整套数据，用于赛后还原过程、
定位失败原因（打偏、力度不足、被挡、站位不对等）。

## 记录了什么

每次射门一条 JSON，字段分层如下：

| 字段 | 内容 |
|---|---|
| `meta` | 射门编号、射门机器人 id、触发类型（力度来源，如 `shot_midfield` / `set_play_corner`）、起止时刻、时长、帧数 |
| `pre` | 射门瞬间：球的位置；射门者的位置/朝向/离球距离；我方全部机器人位置朝向与动作角色；对方全部机器人位置朝向；比分；策略阶段；裁判状态（含 `set_play`、剩余时间） |
| `kick_cmds` | 逐条记录的踢球指令：时间、场地系方向、机体系方向、力度、球在机体系坐标、瞄准点、力度来源、是否瞄准球门（连续重复指令已去重） |
| `frames` | 逐帧快照：球 `x/y/vx/vy/spd/age`；我方每台 `x/y/朝向/速度/角速度/是否踢球/动作标签/离球距离/受罚/倒地/模式`；对方每台 `x/y/朝向/离球距离`；比分、阶段、角色分配。**含射门前 45 帧预录**，能还原助跑与站位 |
| `result` | 球的最高速度、总位移、朝对方球门的净位移、最近距离门线、是否越过门线、比分变化 |

## 怎么用

**1) 正常跑比赛**，数据会自动写盘（`play()` 里只做内存采样，序列化和写文件在后台线程，不影响比赛节奏）。

**2) 比赛结束后取数据**（数据写在 agent 日志目录，沙箱里的 `/tmp` 会随比赛销毁，不要用）：

```bash
docker cp flotk-k1:/run/football_team_runner/team_1/data/var/log/booster_agent/soccer_shots/shots.jsonl .
```

容器名可用 `docker ps -a` 查；team 2 的队伍换成 `team_2`。

**3) 看数据**：

```bash
python tools/analyze_shots.py list   shots.jsonl      # 每次射门摘要表
python tools/analyze_shots.py detail 2 shots.jsonl    # 指定编号的完整数据 + 首帧预览
python tools/analyze_shots.py csv    2 shots.jsonl    # 导出逐帧 CSV（38 列，可直接用 Excel 画轨迹）
```

`list` 输出示例：

```
   # kicker   kind           dur  frames maxSpd travel toGoal closest goal?  score
   1    1   shot_midfield  13.19   202  10.82  13.67   6.79   -0.52  False  [0,0]
   2    1   shot_midfield   2.56   108  15.19  13.84   1.24   -0.41  True   [1,0]  ← 进球
```

`closest` 是球最接近对方门线的距离：明显大于 0 说明球没滚到门前（力度不够或方向偏）；
`toGoal` 很小甚至为负说明球没往球门方向走。

## 记录开关（`src/param.py`）

| 参数 | 作用 |
|---|---|
| `SHOT_RECORD_ENABLED` | 总开关，关掉后完全不采样、不写文件 |
| `SHOT_RECORD_DIR` | 输出目录；留空自动挑选（环境变量 `SOCCER_SHOT_LOG_DIR` > agent 日志目录 > /tmp > 系统临时目录） |
| `SHOT_RECORD_PREROLL_FRAMES` | 射门前预录帧数，默认 45（约 1.5 s） |
| `SHOT_RECORD_POSTROLL_FRAMES` | 射门结束后跟录帧数，默认 60（约 2 s，用于观察球飞出后的轨迹） |
| `SHOT_RECORD_MAX_FRAMES` | 单次射门最多帧数，默认 900，防止异常无限增长 |
| `SHOT_RECORD_MAX_MB` | 单文件上限，超过后自动滚动到 `shots_0002.jsonl` |
| `SHOT_RECORD_SUMMARY_LOG` | 每次射门结束在 Studio 日志打一行 `[shot] #N ...` 摘要 |

启动时日志会打印 `[shot_recorder] writing to <路径>`，可据此确认是否开启。

## 自测

不需要仿真，可直接验证记录链路：

```bash
python tools/test_shot_recorder.py
```

模拟 3 台机器人跑 120 帧、包含两次射门，检查文件生成、字段完整性、速度差分、
预录帧、射门编号连续性等。全部通过会打印 `全部检查通过 [OK]`。

# References
[BoosterOS Developer API Document](https://booster.feishu.cn/wiki/Fjj9wJS4OivUSaksW2HctpVonTh)
[Booster Agent Developer Guide](https://itq6ucn0mk.feishu.cn/wiki/J0FywI2CdinfU0kKLKycNiqfnwc?from=from_copylink)