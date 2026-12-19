# Open Long-Term Memory

[English](README.md) | 简体中文

**面向 AI Agent 的长期记忆 —— 可读、可迁移，用纯 Markdown 保存。**

> **LongMemEval-S 全量 500 题最新成绩：91.0%（455/500）总准确率** · 任务平均 **92.92%**（较 v1.0 基线同口径 **+3.80pp / 净增 19 题**，McNemar *p* = 0.0110）— `v1.2.1`（`03157e7`）第三方可复现评测（[查看明细与口径](#评测)）。

不用数据库，不用向量库，零运行时依赖。Open Long-Term Memory 是一套轻量、可审计的框架：持久事实可在任何编辑器中阅读、用 Git 追踪，并在多台机器间同步。它适用于 Codex、Claude Code，以及其他能读写文件或运行 shell 命令的 Agent；内置一段可直接交给 Agent 的安装提示词。

核心规则很简单：**一个事实一个文件**。YAML frontmatter 是唯一真相，索引和内容地图（MOC）都是由脚本生成的投影。

## 评测

在 LongMemEval-S 全量 500 题上，对 **v1.2.1（`03157e7`）** 的第三方可复现评测总准确率为 **91.0%（455/500）**，任务平均准确率（六类题型等权平均）为 **92.92%**，拒答子集为 **83.33%（25/30）**。在完全冻结模型、提示词、数据集与裁判口径的前提下，较 v1.0 基线（`c6d6e4b`，87.2%，436/500）净增 **19 题（+3.80 个百分点）**（35 进 / 16 退，McNemar 双侧精确检验 *p* = 0.0110，统计显著）。

| 题型 / 指标 | 题数 | v1.2.1（`03157e7`） | v1.0（`c6d6e4b`） | 变化 |
|---|---:|---:|---:|---:|
| **总体（Overall）** | 500 | **455 (91.00%)** | 436 (87.20%) | **+3.80pp** |
| **任务平均（Task-Avg）** | 6 类 | **92.92%** | 89.07% | **+3.84pp** |
| single-session-user | 70 | 68 (97.14%) | 68 (97.14%) | 0.00pp |
| single-session-preference | 30 | 30 (100%) | 30 (100%) | 0.00pp |
| single-session-assistant | 56 | **52 (92.86%)** | 43 (76.79%) | **+16.07pp** |
| multi-session | 133 | **110 (82.71%)** | 105 (78.95%) | +3.76pp |
| temporal-reasoning | 133 | **123 (92.48%)** | 117 (87.97%) | +4.51pp |
| knowledge-update | 78 | 72 (92.31%) | 73 (93.59%) | -1.28pp |

全量净增的 19 题中有 18 题集中在作答阶段调用了 `memory-ctx.sh query` 的 200 题子集（81.5% → 90.5%，+9.00pp，*p* = 0.00053）；其中 `single-session-assistant` 提升最大（+16.07pp），主要由 `sessions/` 冷归档与检索增强驱动。

这是第三方可复现评测（pi + open-long-term-memory + DeepSeek V4.1 Flash，GLM-5.4 判分）；不是官方榜单或 GPT-4o 裁判口径，得分反映的是整套评测配置，而非框架单独的效果。评测方法、遥测明细和限制见[评测仓库](https://github.com/kulebbb/open-long-term-memory-eval)与 [v1.2.1 全量对比报告](https://github.com/kulebbb/open-long-term-memory-eval/blob/main/results/v1.2.1_full/report_v1.2.1_full.html)。

## 设计目标

- **人类可读**：每条记忆都是普通 Markdown 文件。
- **渐进式披露**：Agent 从小型索引开始，不把整个仓库塞进上下文。
- **可审计**：Git 记录每条事实由谁在何时修改。
- **Agent 友好**：提供 `scripts/memory-ctx.sh` 一步定位入口、`SessionStart` Hook 自动注入以及内置召回/写入 Skills。
- **多机与多 Agent 并行安全**：支持 fast-forward 同步、被 `.gitignore` 忽略的 `inbox/` 候选隔离池（防并行试错污染），以及内核级加锁提交与派生索引 rebase 冲突自愈。
- **尘封记忆周期保鲜**：内置五级客观信号只读 `--stale` 体检（永不按时间自动遗忘），方便接入 Grok Bot、OpenClaw 等个人助理做月度例行复核。
- **零运行时依赖**：Python 3.9+ 标准库与 POSIX `sh`。
- **兼容 Obsidian**：文件名等于记忆 ID，因此 `[[id]]` 会自动成为图谱边。

## 工作原理

召回分为三层：

| 层级 | 读取内容 | 用途 |
|------|----------|------|
| L0 | `sh scripts/memory-ctx.sh "$PWD"`（或 `SessionStart` Hook）→ 当前项目 MOC + 三行 `moc/radar.md` | 开工一步定位（约 200–600 tokens） |
| L1 | `sh scripts/memory-ctx.sh query <关键词>` 的候选摘要与 frontmatter | 雷达词条命中时按需筛选 |
| L2 | 自动展开 1–3 条核心记录正文及 `supersedes` / `contradicts` / `links` 关系链 | 只加载真正需要的证据 |

Agent 不应把整个记忆仓库直接写入提示词。多 Agent 并行试错（多 worktree、多窗口、后台子任务）时，只读 `main`，未验证发现通过 `scripts/memory-inbox.sh propose` 投递进 `.gitignore` 忽略的 `inbox/`，验真后再串行归并。

## 快速开始

环境要求：

- Python 3.9 或更高版本
- Git
- 可运行 `scripts/memory-sync.sh` 的 POSIX 兼容 shell

```bash
git clone https://github.com/kulebbb/open-long-term-memory.git
cd open-long-term-memory

# 启用提交前的自动索引重建
git config core.hooksPath .githooks

# 验证演示数据和生成索引
python3 -m unittest discover -s tests -v
python3 scripts/build_memory_index.py --check
```

仓库自带一组虚构的 `sample-app` 演示数据，确保所有索引页面都有可查看的内容。开始使用自己的记忆库时，替换或删除所有 `example-*` 记录即可。

## 一条提示词让 Agent 安装并启用

将下面整段复制给能够使用终端和编辑文件的 Agent。如果你没有在消息中提供 GitHub 仓库地址，Agent 必须先询问地址，不能直接安装或修改任何内容。

```text
你负责在我本机安装并启用 Open Long-Term Memory。

开始前先确认我已经提供 GitHub 仓库地址。如果我没有提供，先停下来问我：
- 我的长期记忆仓库完整 GitHub URL；真实个人记忆必须使用 private 仓库；
- 本地安装路径，默认 ~/open-long-term-memory。

如果我还没有创建仓库，引导我先在 GitHub 创建一个空的 private 仓库，再把完整地址发给你。使用我现有的 Git 或 GitHub 认证，不要让我在对话中粘贴访问令牌。

确认后请完整执行以下安装流程：

1. 检查 git、python3（3.9 或更高版本）和 POSIX 兼容的 sh 是否可用。
2. 不得覆盖、删除、reset 或 force-push 已存在的目录或仓库。先检查现有内容，任何修改前都先问我。
3. 如果我的仓库已经包含 SCHEMA.md、INDEX.md、scripts/ 和 skills/，直接克隆该仓库。
4. 如果仓库为空或缺少本框架，从 https://github.com/kulebbb/open-long-term-memory.git 引导安装。保留框架、许可证、脚本、测试和 Agent Skills；只有我确认后才能删除虚构的 sample-* 和 example-* 数据。将我的 GitHub 地址设为 origin；创建聚焦的中文提交；只有我确认后才能 push。
5. 在克隆目录运行：
   git config core.hooksPath .githooks
   python3 -m unittest discover -s tests -v
   python3 scripts/build_memory_index.py --check
   sh scripts/memory-sync.sh
6. 使用仓库安装器自动安装并启用 Skills。根据你当前运行的 Agent 平台选择命令：
   sh "<绝对克隆路径>/scripts/install-agent-skills.sh" --agent codex

   Claude Code 使用 --agent claude；其他平台使用：
   sh "<绝对克隆路径>/scripts/install-agent-skills.sh" --agent generic --skills-dir <skills目录> --instructions-file <Agent全局指令文件>

   安装器会用 symlink 指向当前克隆，并维护幂等全局指令块。如果它因为路径已存在而拒绝执行，停下来问我，不要覆盖。
7. 如果当前平台支持 SessionStart Hook（Claude Code、Gemini CLI 或 Antigravity），检查现有配置文件并在征得我确认后合并 docs/agent-integration.md 中的 `SessionStart` Hook 片段（调用 `sh "<绝对克隆路径>/scripts/memory-ctx.sh" --hook`），再用 stdin 模拟载荷验证输出，确保不破坏原有配置。
8. 如果仓库是公开的，提醒我生成索引可能暴露个人数据，并在写入任何个人事实前帮我迁移到私有仓库。
9. 安装完成后汇报：仓库 URL、本地路径、分支与 commit、测试和同步结果、pre-commit 钩子 / SessionStart Hook / Skills 是否已启用，并让我提供一个召回测试。

绝不输出秘密，绝不 force-push，绝不编造仓库地址。
```

## 接入 Agent

### 自动安装

将本仓库作为独立克隆保存，然后根据 Agent 平台运行安装器：

```bash
# Codex
sh scripts/install-agent-skills.sh --agent codex

# Claude Code
sh scripts/install-agent-skills.sh --agent claude

# 其他 Agent
sh scripts/install-agent-skills.sh \
  --agent generic \
  --skills-dir <skills目录> \
  --instructions-file <Agent全局指令文件>

# 预演，或后续卸载
sh scripts/install-agent-skills.sh --agent codex --dry-run
sh scripts/install-agent-skills.sh --agent codex --uninstall
```

默认安装使用 symlink，因此记忆仓库 `git pull` 后，Skill 文件和全局指令中的路径都会使用最新版本，不需要维护第二份副本。安装器不会覆盖无关文件、目录或符号链接。

安装器每台机器、每个 Agent 平台显式执行一次。后续 `git pull` 不需要重新执行，因为 symlink 和全局指令路径会继续指向更新后的克隆。只有克隆路径、Agent 平台、Skill 目录名或安装布局变化时才需要重跑。仓库不会通过 `post-merge` 或 `post-checkout` 钩子自动执行安装器。

### SessionStart Hook 自动注入（可选，推荐）

在支持生命周期 Hook 的 Agent 平台上，可通过 `sh "<clone>/scripts/memory-ctx.sh" --hook` 在每次开新会话时自动拉取最新记忆并注入「当前项目 MOC + 三行记忆雷达」（自动识别 Claude Code / Gemini CLI 与 Antigravity 的 JSON 协议，异常时 fail-open 返回 `{}` 绝不阻塞启动）：

- **Claude Code / Gemini CLI**（`~/.claude/settings.json` 或 `~/.gemini/settings.json`）：在 `hooks.SessionStart` 中添加命令 `sh "<clone>/scripts/memory-ctx.sh" --hook`。
- **Antigravity**（`~/.gemini/config/hooks.json` 或工作区 `.agents/hooks.json`）：在 `SessionStart` 中添加命令 `sh "<clone>/scripts/memory-ctx.sh" --hook`。
- **无 SessionStart Hook 的平台（Codex CLI、Cursor 等）**：无需额外配 Hook，安装器写入的全局指令会在首轮检测不到 `[MEMORY ` 注入标记时自动补跑 `sh "<clone>/scripts/memory-ctx.sh" "$PWD"`。

完整可复制的 JSON 片段与本地 `stdin` 联调验证命令见 [Agent 接入说明](docs/agent-integration.md#2-sessionstart-hook-configuration-recommended)。

### 用 Personal Agent（如 Grok Bot、OpenClaw）配置尘封记忆定期体检

写代码时的 IDE Agent 只盯着当前打开的项目，很容易让其他项目的旧待办（`open-loop`）、暂停态决策或失效连边一直挂着 `active`。如果平时有 **Grok Bot**、**OpenClaw** 这类支持定时任务 / Heartbeat 且能跑本地命令的个人助理工具，非常适合用来做月度只读体检：

1. **低频 + 限流**：建议每月第一个周一早间触发，固定加 `--limit 5`（一次最多审 5 条）：`sh "<clone>/scripts/memory-ctx.sh" stale --limit 5 --sync`（可顺带跑 `sh "<clone>/scripts/memory-inbox.sh" list` 检查本地 `inbox/` 是否有积压提案）。
2. **零噪音**：体检 0 命中且无积压提案时直接静默跳过，不打扰用户；有命中时按「建议归档 / 建议保留（只刷 `verified` 不改 `updated`）/ 建议免催（`review_after: never`）」配一句理由汇总成一条消息。
3. **绝不静默删记忆**：只有收到你一句确认回复后，Bot 才按写入规范改文件并用 `scripts/memory-commit.sh` 提交。

可直接复制给 Grok Bot / 个人 Agent 的完整 Prompt 模板，以及无 Bot 时的本机 `crontab` 回退方案见 [Agent 接入说明](docs/agent-integration.md#3-periodic-stale-memory-audit-with-a-personal-agent-grok-bot-openclaw-etc)。

### 手动回退

如果平台无法使用安装器，将以下说明加入 Agent 的全局指令，并替换为实际克隆路径：

```text
长期记忆（克隆路径 "<clone>"）：
- 开工定位：若上下文尚未出现 `[MEMORY ` 自动注入标记，首轮执行 `sh "<clone>/scripts/memory-ctx.sh" "$PWD"`。
- 盘中检索：提及雷达中的人名、项目名或专题动作时，执行 `sh "<clone>/scripts/memory-ctx.sh" query "<关键词>"`。
- 深度召回技能：<clone>/skills/recall-long-term-memory/SKILL.md。
- 写入与归并技能：<clone>/skills/write-long-term-memory/SKILL.md。
```

手动方式同样保持单一事实源；大多数用户应优先使用安装器，因为它会同时注册 Skills 目录。

更多细节见 [Agent 接入说明](docs/agent-integration.md)。

## 日常命令

```bash
# 开工一步定位（匹配项目 MOC + 三行记忆雷达）
sh scripts/memory-ctx.sh "$PWD"

# 盘中 BM25 渐进检索（支持 --all、--since/--until、--timeline、--snippets、--include-sessions）
sh scripts/memory-ctx.sh query <关键词...>

# 只读 PA 健康探针（记忆园丁）、尘封体检与仓库规模 / L0 预算统计
sh scripts/memory-ctx.sh health [--limit 5] [--json]
sh scripts/memory-ctx.sh stale --limit 5
sh scripts/memory-ctx.sh stats [--json]

# 单步或整批原子写入 / 替代 / 归档 / 复核 / sessions/ 冷归档 / 项目安全改名
sh scripts/memory-write.sh upsert --id <id> --type <type> --author <name> --body "..." --commit -m "memory(...): ..."
sh scripts/memory-write.sh batch --commit -m "memory(session): ..." < payload.json
sh scripts/memory-write.sh session --slug <slug> --author <name> --body "..." --commit -m "memory(session): ..."
sh scripts/memory-write.sh rename-project <旧slug> <新slug> --commit -m "memory(project): rename <old> to <new>"

# 内核锁原子提交（自动重建索引并自愈派生索引 rebase 冲突）
sh scripts/memory-commit.sh -m "memory(decision): ..." <记忆文件...>

# 多 Agent 候选提案池（propose / list / inspect / promote / drop / prune）
sh scripts/memory-inbox.sh list
sh scripts/memory-inbox.sh inspect <proposal_id>

# 重新生成或校验 INDEX.md 与 moc/*.md（含 moc/radar.md）
python3 scripts/build_memory_index.py
python3 scripts/build_memory_index.py --check
python3 scripts/build_memory_index.py --suggest-links <id>

# 检查当前克隆是否与远端一致
sh scripts/memory-sync.sh

# 运行全部测试与语法检查
make check
```

每次提交记忆变更时，`pre-commit` 钩子会自动重建生成文件。GitHub Actions 会重复执行相同检查，因此即使有人绕过了本地钩子，也无法在索引过期时静默发布。

## 仓库结构

| 路径 | 用途 |
|------|------|
| `profile/` | 稳定的身份、偏好和长期规则 |
| `people/` | 人物、角色和关系 |
| `projects/<slug>/` | 某个产品、团队或项目的长期事实 |
| `decisions/` | 带日期的决定，ADR-lite |
| `journal/` | 时间性笔记，可归档 |
| `open-loops/` | 未完成事项及明确的关闭条件 |
| `moc/` | 自动生成的内容地图（含 `moc/radar.md` 与 `moc/project-<slug>.md`） |
| `skills/` | Agent 召回与写入工作流 |
| `scripts/` | 索引生成、多机同步、`memory-ctx`、单步写入 `memory-write`、多 Agent `memory-inbox`、加锁 `memory-commit` 与 Skill 安装器 |
| `sessions/` | 可选冷归档目录（`sessions/YYYY-MM/`），记录高价值助手产物摘要，不进入 L0，按需用 `--include-sessions` 检索 |
| `inbox/` | 被 `.gitignore` 忽略的本地候选提案池，供并行 Agent 隔离写入（按需创建） |
| `templates/` | 可复制的 frontmatter 模板 |
| `tests/` | 标准库测试套件 |
| `INDEX.md` | 自动生成的顶层索引 |

`profile` 回答的问题是：“什么会一直成立，直到被明确修改？”

`decision` 回答的问题是：“在某个时间点决定了什么，以及以后是否可能被替代？”

字段、关系规则、校验行为和生成页面的完整规则见 [SCHEMA.zh-CN.md](SCHEMA.zh-CN.md)。英文规范见 [SCHEMA.md](SCHEMA.md)。

## 多机同步

每台机器保留自己的克隆。读取或写入记忆前，先运行：

```bash
sh scripts/memory-sync.sh
```

脚本只执行 fetch 和 fast-forward，不会 merge、rebase，也不会修改未提交文件。

| 标签 | 含义 | 建议操作 |
|------|------|----------|
| `OK` / `SYNCED` | 已与远端对齐 | 继续 |
| `STALE` | 落后，但本地改动阻止了拉取 | 读取时注明可能落后；写入前先清理工作区 |
| `OFFLINE` | 远端不可用 | 使用本地数据，并说明未核对远端 |
| `AHEAD` | 本地存在未推送提交 | 在其他地方写入前先 push |
| `DIVERGED` | 本地和远端都有新提交 | 停下询问用户，禁止 force-push |
| `SKIP` | 不在 `main`、没有远端或不是 Git 仓库 | 按本地副本处理并明确说明 |

## 隐私与安全

本仓库作为**模板**可以公开；真实记忆通常应使用私有仓库。

- 不存密码、API Key、访问令牌、银行卡号或私钥。
- 个人资料、客户数据、内部 URL 和专有决策均按敏感信息处理。
- 除非所有贡献者都已检查内容，否则不要公开真实记忆仓库。
- 生成索引会包含记忆摘要。被 `.gitignore` 忽略的文件和符号链接不会进入索引，以降低意外泄露风险。
- 内置演示记录全部为虚构数据。不要向公开模板贡献真实个人或组织记忆。

安全报告和操作建议见 [SECURITY.md](SECURITY.md)。备份、索引恢复、敏感信息轮换和项目退役流程见 [运维说明](docs/operations.md)。

## 扩展框架

默认只保留少量类型：

- `profile`
- `person`
- `project`
- `decision`
- `journal`
- `open-loop`

如果要增加新类型，需要同步修改 `SCHEMA.md`、`scripts/build_memory_index.py`、模板和测试。生成索引永远不要手动修改，应重新运行索引器。

## 贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。所有贡献必须使用虚构示例，不得包含秘密或真实个人数据。

## 许可证

采用 Apache License 2.0，见 [LICENSE](LICENSE)。
