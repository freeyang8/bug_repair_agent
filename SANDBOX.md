# Windows 沙箱（srt-win）

> 一句话口径：**沙箱只包 Bash 拉起的子进程**；agent 主进程与 Read / Write / Edit 不在沙箱内。
> Windows 后端是 **alpha**；没有来自 SRT 的资源配额，配额来自 Job Object。

## 1. 它是什么

Bash 工具执行命令时，用 [`@anthropic-ai/sandbox-runtime`](https://www.npmjs.com/package/@anthropic-ai/sandbox-runtime)
（npm 包 `srt`，版本 `0.0.83`）包裹：

```text
node <entry.js> --settings <settings.json> -c "<bash.exe 8.3短路径> <scratch脚本>"
```

隔离由 `srt-win.exe` 实现：

| 面 | 机制 |
|---|---|
| 网络 | WFP 出口围栏（`FWPM_LAYER_ALE_AUTH_CONNECT_V4/V6`，按 `srt-sandbox` 账户 SID 匹配）；默认全拒，只通 allowlist；流量经 srt 自起的本地代理（端口段 60080–60089） |
| 写 | 写受限令牌 + 显式 NTFS ACL，只允许 `allowWrite` 列出的目录 |
| 读 | 依赖安装时的 profile 授权：只有工具目录可读，凭据目录被排除 |
| 进程 | 子进程在 srt 的 Job 内；本项目的 Job 再做一层孤儿兜底与内存/进程数配额 |

## 2. 三个模式

`BUG_REPAIR_AGENT_SANDBOX`：

| 值 | 行为 |
|---|---|
| `off` | 完全不走沙箱，argv 与接入前逐字相同（测试默认值） |
| `available`（**默认**） | 装了且 provision 了就包；否则降级执行并在结果里注明 `[sandbox] not applied (...)` |
| `required` | 没有沙箱直接拒绝（`sandbox_required` / `sandbox_unavailable`），绝不降级 |

`dangerously_disable_sandbox: true` 是显式逃逸：**非 required 模式下一律 `ask`**（当前无审批通道 → `permission_required`）；`required` 模式下直接 `permission_denied`。

## 3. 策略从哪来

`tool_runtime/sandbox_policy.py: policyFromContext()` 按当前会话生成，**只写 allowWrite 根内部**的路径（P0 实测：profile 内 `denyRead` 会挂死、根外会 acl 失败）：

| 字段 | 内容 |
|---|---|
| `allowWrite` | Workspace roots + `<home>/sandbox/<sid>/scratch` |
| `denyWrite` | 每个 root 的 `.git/hooks`、`.git/config`（`allow_git_config` 时放开）、`.env*`、`<root>/.bug_repair_agent` |
| `denyRead` | 同上 `.env*` 与项目内 agent 状态目录（profile 级凭据由安装时的授权排除兜底） |
| `allowRead` | scratch（沙箱要读得脚本与缓存） |
| `network.allowedDomains` | 默认开发名单（pypi / npm / github / huggingface）+ 本次调用 `allowed_domains`（≤20 条，`host[:port]`、`*.host`） |
| `network.deniedDomains` | `[]`（schema 必填；默认拒绝由 `strictAllowlist` + WFP 保证） |
| `git.safeDirectories` | roots（沙箱以 `srt-sandbox` 身份跑 git，否则报 dubious ownership） |

`restricted` 与 `bypassPermissions` **都不会放宽**沙箱策略：应用层放行 ≠ 沙箱放行。

## 4. 一次执行的判定

| 情况 | 判定方式 | 返回 |
|---|---|---|
| 沙箱不可用 | `resolveSrt()` 为空或 `probe()` 失败 | `required` → 报错；`available` → 降级 + 标注 |
| 启动失败 | 进程退出、未被 kill、**stdout 没有 cwd 哨兵** | `sandbox_start_failed`（附 stderr），什么都不算跑过 |
| 命令被拦（代理层） | 有哨兵，stderr 有 `<sandbox_violations>` | 退出码照常，结果追加 `[sandbox] N violation(s): ...` |
| 命令被拦（文件 ACL） | 有哨兵，子进程报 `Permission denied` | 退出码照常；**没有 violations 块**（ACL 拒绝不经过 srt 的违规通道），靠 stderr 原文告知模型 |
| 代理层拒绝 | 输出含 `host is not on the allow list` / `blocked-by-sandbox-runtime` | 同上（这条兜底是实测补的：代理 403 不带 violations 块） |

## 5. 安装与撤销（机器级变更，需一次 UAC）

```bash
# 项目内安装（不污染 WorkBuddy 的 Node 目录）
npm install --prefix .sandbox-runtime --no-audit --no-fund @anthropic-ai/sandbox-runtime@0.0.83

# 提权 provision：建 srt-sandbox 账户 + 组 + WFP 过滤器 + profile 读授权
node .sandbox-runtime/node_modules/@anthropic-ai/sandbox-runtime/dist/cli.js windows-install

# 撤销
node .sandbox-runtime/node_modules/@anthropic-ai/sandbox-runtime/dist/cli.js windows-uninstall
```

- 入口可固定到 `BUG_REPAIR_AGENT_SANDBOX_ENTRY`（Node 路径同理 `..._NODE`），避免 WorkBuddy 升级后找不到
- `probe()` 结果缓存 60 s：装/卸之后要重启服务才生效
- `--skip-profile-grant` 可跳过 profile 授权（快，但沙箱里读不到工具链）

## 6. 能力报告

`GET /workspace/capabilities` → `shell.sandbox`：

```json
{"mode": "available", "available": true, "mechanism": "srt-win", "version": "0.0.83",
 "egressFence": true, "reason": null, "node": "...", "entry": "...",
 "filesystem": "NTFS",
 "quotas": {"memoryMb": 2048, "maxProcesses": 256, "coversSandboxTree": true}}
```

装没装、装成什么样、哪些限制是平台决定的，全部如实列出；不虚构。

## 7. 平台限制（实测与官方说明）

- **Schannel 类工具在沙箱内无法 HTTPS**：`curl.exe`、`Invoke-WebRequest`、`dotnet restore`、`winget`。要发 HTTP 请求用 Python + requests
- **读不跨会话隔离，写授权跨会话保留**：共享机器上另一个沙箱会话能读同一 root
- **ACL 授权是会话级的**；`srt-sandbox` 身份运行会带来文件属主变化（宿主用户仍可删）
- **没有 CPU 配额**；内存/进程数配额来自本项目 Job，不是 SRT
- **POSIX 后端未接入**（`bwrap` / `sandbox-exec` 需要另一套执行模型）
- **沙箱内 `~` 指向工作根，不是用户 profile**（srt 重映射了 HOME，实测 `HOME=/e/<project>`）。
  所以 `cat ~/.ssh/id_rsa` 在沙箱里读的是 `<project>/.ssh/...`；要验证凭据保护必须用绝对路径
- 文件系统拒绝走 ACL，表现为 `Permission denied`，**不会**进 `<sandbox_violations>`；
  只有代理层的网络拒绝才有违规块（这条是实测补的）
- **沙箱内跑 pytest 会遇到 deepeval 插件读 `.env` 失败**：加 `DEEPEVAL_DISABLE_DOTENV=1`，
  或 `-p no:deepeval`（实测两者都能让 `pytest -q` 正常返回，模型自己能诊断出来）

## 8. 测试

```bash
# 默认：沙箱关闭，全部用例与接入前一致
./.venv/Scripts/python.exe -m pytest -q

# 真实沙箱（需已 provision；会真的起 srt）
BUG_REPAIR_AGENT_TEST_SANDBOX=1 BUG_REPAIR_AGENT_SANDBOX=available \
  ./.venv/Scripts/python.exe -m pytest tests/test_sandbox_real.py -q
```

- `tests/test_sandbox_policy.py`：settings 渲染、`-c` 包裹、违规解析、probe 打桩（纯函数）
- `tests/test_sandbox_spawn.py`：假 srt 下的 argv 形态、settings 生命周期、降级/拒绝、启动失败
- `tests/test_sandbox_tool.py`：策略生成、逃逸参数三态、`allowed_domains` 校验、bypass 不放宽
- `tests/test_sandbox_real.py`：网络围栏、文件边界、杀树、沙箱内跑 pytest（opt-in）
