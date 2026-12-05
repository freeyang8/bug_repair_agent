# AGENTS.md

> 本文件是本仓库的协作约定。**任何 AI coding agent 在动手改代码之前，必须先读完第一部分。**
> 全篇只为一件事：`main` 上永远是可运行、测试全绿的版本。

---

## 一、核心纪律：分支优先

`main` 是主干，**任何改动都不允许直接落在 main 上**。一个任务 = 一个分支 = 一次合并。

### 标准流程

**第 1 步 · 确认起点干净**

```bash
git status                # 有未提交的改动？先停下来问我，不要自作主张处理
git switch main
git pull --ff-only
```

**第 2 步 · 建分支**

```bash
git switch -c <type>/<简述>
```

| 前缀 | 用于 |
|---|---|
| `feat/` | 新功能 |
| `fix/` | 修 bug |
| `refactor/` | 重构，外部行为不变 |
| `chore/` | 依赖、构建、配置 |
| `docs/` | 文档 |
| `test/` | 补测试 |

简述用英文小写加连字符：`feat/token-cache`、`fix/session-leak`。

**第 3 步 · 小步提交**

每完成一个**可独立验证的小块**就提交一次，不要攒到最后一次性提交。

回退的粒度就是 commit 的粒度。攒成一个大提交，等于主动放弃了细粒度回退的能力。

**第 4 步 · 验证（合并前的唯一闸门）**

```bash
# 命令见文末「本项目配置」
```

不通过 → 回到第 3 步继续改。**不要合并回 main。**

**第 5 步 · 通过后才合并**

```bash
git switch main
git merge --no-ff <分支名> -m "merge: <一句话说明>"
git push
git branch -d <分支名>
```

`--no-ff` 必须带。它保留合并节点，让 main 的历史能看出"哪一批改动是一起的"，将来出问题回滚一个节点就能撤销整件事，不用一个个挑 commit。

**第 6 步 · 不通过就整段丢弃**

```bash
git switch main
git branch -D <分支名>
```

这就是分支的全部价值：**放弃一次失败的尝试，成本是零。**

---

## 二、禁止操作

以下命令会不可逆地破坏工作区，**一律不许执行**：

| 禁止 | 后果 | 改成 |
|---|---|---|
| `git reset --hard` | 未提交的改动永久消失 | 停下来问我 |
| `git checkout -- .` | 同上，且波及整个目录 | `git checkout -- <单个文件>` |
| `git restore .` | 同上 | `git restore <单个文件>` |
| `git clean -fd` | 删光所有未跟踪文件，包括我还没提交的新文件 | 停下来问我 |
| `git push --force` | 覆盖远程历史，其他机器的提交会丢 | `git push` |
| `git add -A` / `git add .` | 把临时文件、调试脚本一起提交进去 | `git add <具体文件>` |
| `git commit -am` | 同上，且跳过新文件检查 | `git add <文件> && git commit -m "..."` |

**如果工作区乱到你觉得需要 reset，停下来告诉我，由我判断。不要自己"清理"。**

---

## 三、提交信息

```
<type>: <一句话说明>
```

`type` 取值同分支前缀：`feat` / `fix` / `refactor` / `chore` / `docs` / `test`。

**一个 commit 只做一件事。** 不要把"顺手修了个 typo"和主要改动塞进同一个 commit——那样这个 typo 就再也无法单独回滚了。

---

## 四、合并权归人

- 不要自行 `merge` 到 main
- 不要在 main 上直接 `commit`
- 不要自行向 main `push`

**合并是整个流程里唯一的判断点，必须由人确认。** agent 的职责是把改动做到可验证，人的职责是判断"这确实是我要的"。闸门拆了就等于没有流程。

---

## 五、并行会话

同一时间只在一个分支上工作。

如果同时开着多个 agent 会话，**必须各自在不同分支**。两个会话共用同一个分支、改同一个文件时，后保存的会静默覆盖前面的，全程没有任何报错——你只会发现代码莫名其妙少了一段。

---

## 六、本项目配置

> **换项目时只需要改这一段。** 上面的规则与具体技术栈无关。

- 运行时：Python 3.12，虚拟环境在 `.venv/`
- 验证命令：`./.venv/Scripts/python.exe -m pytest -q`
- 前后端契约检查：`./.venv/Scripts/python.exe scripts/api_contract.py`
  - 契约快照在 `docs/openapi.json`；后端接口有意变更时先运行 `--write`
  - 检查内容：OpenAPI 漂移、前端 `api()` / 下载链接的路径、方法、query 参数、JSON body 顶层字段
- 通过标准：全部通过，且跳过数不超过基线
- 基线：`1071 passed, 9 skipped`（含沙箱真实用例；4 条 opt-in 与 5 条符号链接用例默认跳过）
- 已忽略、绝不入库：`.env`（含密钥）、`.venv/`、`__pycache__/`、`.pytest_cache/`、`sessions/`、`.screenshots/`、`eval_workspace/`
