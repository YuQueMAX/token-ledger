# Token Ledger

[English](README.md) | [简体中文](README.zh-CN.md)

一个本地运行、离线友好的 **AI 用量看板**，用于汇总本机上多个 AI 编程助手的 Token 消耗与费用。

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-blue.svg)](LICENSE)

它仅读取本地日志（无网络请求、无遥测、不上传任何数据），自动对重复记录去重，并提供带动画效果的 Web 界面，支持按天 / 模型 / 项目维度查看明细及点击抽屉详情。

> 灵感来自 [ccusage](https://github.com/ccusage/ccusage) 和 [Claude Code Usage Monitor](https://github.com/Maciek-roboblog/Claude-Code-Usage-Monitor)，在此基础上提供了浏览器看板 UI 与多工具聚合支持。

**本地 1.1.0 看板预览（演示数据）**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/dashboard-1.1.0-dark.png">
  <img alt="本地 1.1.0 看板预览（演示数据）" src="docs/dashboard-1.1.0-light.png" width="1280">
</picture>

[浅色](docs/dashboard-1.1.0-light.png) · [深色](docs/dashboard-1.1.0-dark.png) · [当前 master 分支截图](docs/screenshot-dark.png)

---

## 功能特性

- **多数据源聚合** — 一次扫描 DSH、Antigravity、Codex、Trae CN、Claude Code、Gemini CLI、OpenCode、Cline、Roo Code、Kilo Code、Continue 与 WorkBuddy 积分数据
- **超长历史范围** — 扫描全部可用日志文件，无固定保留窗口；支持快捷时间范围（7d / 30d / 90d / 1y / YTD / 全部）与日 / 周 / 月 / 年粒度切换
- **自动去重** — 重复或重放的记录只统计一次
- **动画 Web 看板** — 每日柱状图、工具占比环形图、模型排行、项目卡片
- **固定 GitHub 风格热力图** — 固定 53 周 × 7 天（371 格，每格 16px），小屏横向滚动而非变形拉伸
- **模型用量 / 费用 / 积分趋势** — 支持 Top 8 分模型曲线与总量概览，Token / 费用 / 积分指标切换，悬浮提示与全屏模式；检测到 WorkBuddy 数据时自动启用积分展示
- **点击下钻详情** — 点击任意项目 / 模型 / 工具即可打开详情抽屉
- **多维筛选** — 日期范围、关键词搜索、工具标签、模型多选、来源标签
- **数据导出** — 导出当前筛选视图为 CSV / JSON（含 `credits` 与 `costEst` 字段）
- **浅色 / 深色主题**
- **费用追踪** — 按模型计算人民币费用，并按记录汇率换算美元费用
- **极简依赖** — 仅依赖 Python 标准库（读取压缩日志时可选安装 `zstandard`）
- **演示模式** — 本地暂无数据时自动加载内置模拟数据以便预览

---

## 支持的数据源

| 数据源 | 本地路径 | 说明 |
|---|---|---|
| **DSH** | `~/.dsh/sessions/**/session.v4.jsonl.zstd` | zstd 压缩的 JSONL；按唯一模型回复去重；费用来自 `~/.dsh/.dshw-usage.json` |
| **Antigravity (Gemini)** | `~/.gemini/antigravity/pricing_ledger_v1.json` + `conversation_summaries.db` | 逐次调用 Token 与费用；通过 SQLite 关联工作区 |
| **Codex (GPT)** | `~/.codex/sessions/**/*.jsonl` 与 `~/.codex/archived_sessions/**/*.jsonl` | `token_usage_record` 事件 |
| **Trae CN** | `%APPDATA%/Trae CN/logs/*/Modular/ai-agent_*_stdout.log` | 仅统计真实的 `TokenUsageEvent` 行 |
| **Claude Code** | `~/.claude/projects/**/*.jsonl`（或 `CLAUDE_CONFIG_DIR`） | 逐消息 `usage`；同一 `requestId` 的多个内容块取最大值合并 |
| **Gemini CLI** | `~/.gemini/tmp/<project>/chats/session-*.jsonl` / `.json`（或 `GEMINI_HOME`） | 同消息 ID 的流式重写取最大值合并；缓存 Token 计为输入子集 |
| **OpenCode** | `~/.local/share/opencode/opencode.db` 与 `storage/message/**/*.json`（或 `OPENCODE_DATA_DIR`） | 只读方式读取 SQLite 与旧版 JSON；使用工具提供的 `cost` |
| **Cline / Roo Code / Kilo Code** | VS Code 系 `User/globalStorage/<extension>/tasks/<task>/ui_messages.json` | 读取 `api_req_started` 数据；同时兼容 Cursor、Windsurf、Trae 等宿主 |
| **Continue** | `~/.continue/sessions/*.json`（或 `CONTINUE_GLOBAL_DIR`） | 会话汇总或逐条历史 `usage` |
| **WorkBuddy** | `~/.wb-switch/official_usage_cache.json` | 每日积分消耗（无 Token 明细）；导入导出支持可选 `credits` 列 |

不存在的数据目录会自动跳过，仅安装了部分工具的机器也可以正常使用。

> **隐私说明**：所有数据均在本地处理。`data/` 目录（真实用量数据）已加入 `.gitignore`，不会被提交到仓库。仓库仅包含内置的模拟演示数据。

---

## 环境要求

- Python 3.9+
- `zstandard`（仅在读取 DSH 日志时需要）

```bash
pip install zstandard
```

看板前端本身无需构建步骤，也不依赖任何第三方 JavaScript 库。

---

## 快速开始

只需安装 Python 3.9 或更高版本。在项目目录中运行以下命令即可打开看板。首次启动时，如果没有账本，服务会自动扫描本机日志。

```bash
python serve.py --open
```

默认地址为 [http://127.0.0.1:8791/](http://127.0.0.1:8791/)。如需使用 8901 端口，运行 `python serve.py --port 8901 --open`。读取 DSH 压缩日志前请先安装 `zstandard`。

### 常用命令

```bash
python collect.py            # 扫描所有数据源并写入 data/token-data.json
python collect.py -q         # 静默模式
python make_demo.py          # 生成模拟演示数据
python serve.py              # 启动 http://127.0.0.1:8791
python serve.py --port 9000  # 指定端口
python serve.py --open       # 启动后自动打开浏览器
```

### API 接口

| 路由 | 说明 |
|---|---|
| `GET /` | 看板页面 |
| `GET /data/token-data.json` | 聚合后的用量数据 |
| `GET /api/status` | `{ok, generatedAt, total, rows}` |
| `GET /api/refresh` | 重新执行采集并返回最新汇总 |
| `POST /api/import` | 导入其他机器导出的 CSV/JSON（multipart `file`，可选 `source`） |
| `POST /api/imports` | `{action:"list"}` 或 `{action:"delete", source}` |

---

## 多设备数据导入（合并与去重）

你可以从另一台设备导出 CSV/JSON 并导入到当前看板：

```bash
python collect.py --import other-machine.csv --source "work-pc"
python collect.py --list-imports
```

也可以直接点击工具栏的 **导入** 按钮上传（`source` 默认使用文件名）。

CSV 列格式为：
`date,tool,workspace,model,provider,source,calls,total,input,output,cache,costCNY,costUSD,credits,costEst`。
`credits` 与 `costEst` 在导入时为可选列，兼容旧版文件。

**去重机制**

每行以 `(source, date, tool, workspace, model, provider)` 为唯一键，导入时对每个数值字段保留**最大值**：

- 重复导入同一文件不会翻倍计数。
- **当前 master 分支**会覆盖同一来源、同一格式的旧文件。请为每台设备使用固定且不同的来源名，并导入完整历史。只导入今天的数据会使旧文件中的其他日期从看板消失。
- 本机扫描来源固定为 `local`；导入文件保存在 `data/imports/<source>.csv`（或 `.json`），每次重建都会重新合并。

存在导入来源时，界面会自动显示 **来源** 列及筛选标签。

### 1.1.0 本地构建与 master 的区别

本地 1.1.0 压缩包支持增量合并、导入校验、扫描异常提示和自动备份。这些功能尚未合入本仓库的 `master` 分支。运行 `python collect.py --help`，查看是否提供 `--restore`。

使用该构建时，`data/backups/imports/` 按来源保留最近 5 个版本，`data/backups/dashboard/` 保存最近 5 份看板快照。停止服务后运行 `python collect.py --restore "备份文件路径"`。恢复来源会重新汇总账本，恢复快照仅保留到下次扫描。备份含私人用量数据，请勿公开上传。

---

## 项目结构

```text
token-ledger/
├── collect.py          # 日志扫描器 -> data/token-data.json
├── make_demo.py        # 模拟演示数据生成器
├── serve.py            # 轻量本地 HTTP 服务 + 刷新接口
├── index.html          # 单文件看板 UI（零构建）
├── docs/               # 截图
├── data/               # 生成的数据目录（已 gitignore）
└── LICENSE
```

---

## 统计口径与费用估算

- **Token 总量口径**：各工具按其官方字段规则计算（例如 Codex 的 `input_tokens` 已含缓存，不再重复相加；Gemini CLI 的 `cached` 为输入子集，不重复计入）。
- **费用计算与估算**：优先使用本地账本 / 工具自带的真实费用；对缺失费用（`costCNY = 0`）的记录会由 `fill_estimated_costs()` 按优先级估算并标记 `costEst: true`（界面显示 `≈` 前缀，详情见 [English README](README.md#how-costs-are-computed)）。

> 估算值为 API 等价参考，并非订阅账单：例如 Qoder 按 Credits 计费、WorkBuddy 按积分计费、Codex 走 ChatGPT 订阅计划。

---

## 扩展新数据源

在 `collect.py` 中实现 `collect_<name>(log)` 函数（返回单元格字典及 `tool` / `calls` 汇总），并在 `build()` 中挂载即可。单元格键为 `(day, workspace, model, provider)`，值为 `[calls, total, input, output, cache, costUSD, credits]`。

## 开源协议

本项目采用 [**MITNC-1.0**（`LicenseRef-MITNC-1.0`，MIT + NO CLAUDE）](LICENSE) 协议，可自由使用、修改与分发（须遵守第 2 条 NO CLAUDE 排除条款）。
