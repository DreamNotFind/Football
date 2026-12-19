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

# References
[BoosterOS Developer API Document](https://booster.feishu.cn/wiki/Fjj9wJS4OivUSaksW2HctpVonTh)
[Booster Agent Developer Guide](https://itq6ucn0mk.feishu.cn/wiki/J0FywI2CdinfU0kKLKycNiqfnwc?from=from_copylink)