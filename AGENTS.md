# AGENTS.md — Sugar Bee (蜜蜂健康)

> 家庭场景慢病管理与健康数据记录 Web 应用（Flask + SQLite + 单页 Jinja 前端）。
> 本文档是**唯一规范源**；Claude Code 入口见 [`CLAUDE.md`](CLAUDE.md)（仅指针）。

## 与用户沟通的方式（Agent 请遵守）

用户不是专业程序员，请按下面方式对话，不要改这条约束：

- **默认用中文**回复；代码、命令、日志、字段名沿用仓库原样，不必翻译。
- **少用术语**。必须用时，先用一句大白话说明它是什么，再带上原词（例如「索引（index，相当于书的目录）」）。
- **由浅入深**：先给结论和类比，再讲细节；不要一上来就罗列实现细节或大量文件路径。
- 结尾说明「改了什么、我验证了什么、你还需要做什么」，不要假设用户能读懂 diff。

## 🔁 跨 Harness 接力（强制）

- 开工先读 `HANDOFF.md` / `TASKS.md`（若存在）；缺失则按需创建，至少包含当前 commit、任务、卡点、已证伪路径、下一棒。
- 收工覆盖 `HANDOFF.md`（≤900 行），更新 `TASKS.md`；详细证据写 `docs/YYYY-MM-DD-*.md`。
- 不把任务进度写进本文件。

## Quick Reference

```bash
# Install dependencies
uv pip install -r requirements.txt

# Run app (debug, port 5001)
uv run python app.py

# Run all tests
uv run python -m pytest tests/ -q

# Run with coverage
uv run python -m pytest tests/ --cov --cov-report=term-missing

# Run a specific test
uv run python -m pytest tests/test_settings.py -v
```

## 部署

Cloud Run/Makefile 流程已于 2026-10-28 弃用（生产迁至腾讯云轻量服务器）；发版只走 `scripts/ops/deploy_app.sh`，不要手打 rsync。详见 `docs/RUNBOOK.md`。

## Environment Constraints (Enforced)

- **Package manager**: `uv pip install <pkg>` — NEVER use `pip` or `python -m pip`
- **Run scripts**: `uv run python <script>.py` — NEVER bare `python`
- Python 3.12+ required

## Git Workflow 与提交规范

- **中文界面**：所有用户可见文本使用中文。
- **一文件一 commit**：禁止 `git add .`；commit message 中英双语，英文在前、中文在后。
- **分支**：功能/修复走 `feat/*`、`fix/*`、`refactor/*`、`docs/*`、`chore/*`；禁止直接在 `main` 开发；建议用 `/git-feature start` / `/git-feature done`。
- **改动边界**：大规模修改先 Plan Mode；禁止顺手重构无关文件；禁止与 `quant_lab` 等其他项目共享非通用代码。
- **敏感文件**：严禁读取、输出或修改 `.env`、`secrets.json`、`cookies.json`；不得提交密钥、`user_config.json`、数据库或备份文件。
- **改前检查**：修改 `glucose_parser.py` 前先校验 `user_config.json` Schema；改数据库前先提示用户备份。
- **数据写入**：Agent 直接写数据见 [`mcp_adapter/README.md`](mcp_adapter/README.md)；更多项目文档见 [`docs/260616-README.md`](docs/260616-README.md)。

## Architecture

Monolithic Flask app (`app.py`) with Blueprint modules for routing. Single-page frontend (`templates/index.html`, ~9400 lines) with Jinja2 + CSS + JS, using Bootstrap 5, Chart.js, FullCalendar, and Marked.js.

### Core Modules

| File | Role |
|---|---|
| `app.py` | Flask app, route `/`, backup, Garmin sync, Blueprint registration |
| `routes/` | 11 Blueprint modules: auth, user, records, chat, dashboard, health, meds, prediction, admin, bone, checkup |
| `ai_client.py` | AI call layer — one provider order shared by text/vision/report/chat: 端砚(Sage-A1.5)→ SenseNova → Agnes → ModelScope, configured in `settings.AI_PROVIDERS` |
| `glucose_parser.py` | AI natural language/image → structured health records |
| `glucose_slots.py` | 测量槽位唯一来源：每用户作息表存 `user_profiles.glucose_slots`（空 = 默认 6 个），校验/匹配/提示词规则都在这里，消费方一律经 `slots=` 参数接收 |
| `checkup_parser.py` | 体检报告图片（照片或 PDF 页）→ 结构化指标（视觉模型只抄录，状态按参考范围自算） |
| `bone_density.py` | 骨密度领域逻辑：T 值 WHO 分级、部位归一化、趋势汇总、入参校验 |
| `bone_parser.py` | 骨密度（DXA）报告图片（照片或 PDF 页）→ 多部位 T/Z/BMD（视觉模型只抄录，一次报告出多条） |
| `utils/report_files.py` | 报告上传解码：base64 → 模型图片列表，PDF 服务端渲染成 JPEG，多文件合并，`MAX_IMAGES` 上限 |
| `routes/api_bone.py` | 骨密度记录 CRUD + `/api/bone/parse` 报告识别，独立表 `bone_density_records` |
| `routes/api_checkup.py` | 体检历史（`/api/checkup/parse` 只解析、`/save` 落库、`/list`、`/<id>`、`/delete`） |
| `static/css/main.css` | 全局样式；`.dropdown-item` 是 flex，两行式菜单项要用 `.item-stacked` 改回 block |
| `user_manager.py` | Multi-user management, password auth, profile CRUD, phone/email auth bindings |
| `branding.py` | 应用品牌个性化：场景模板（persona）、自定义应用名/图标/标语、模块建议与校验 |
| `settings.py` | Glucose targets (Chinese Diabetes Guideline 2024), badge system, AI model config, BMI calc |
| `core/config.py` | `DB_NAME` (env `SUGAR_BEE_DB_PATH`), `AVATAR_FOLDER` |
| `utils/db.py` | `get_db()`, `close_db()`, `init_db()` — SQLite via Flask `g` |
| `utils/responses.py` | `api_success()` / `api_error()` — standard JSON envelope |
| `utils/auth.py` | `@login_required`, `@login_or_token_required` decorators |
| `mcp_adapter/servers/writer.py` | 写 MCP server（stdio/sse，11 工具）：单条走 Flask API，批量内联写库 |
| `mcp_adapter/servers/reader.py` | 只读分析 MCP server（12 个 `sbhealth_*` 工具），`mode=ro`，可独立部署 |
| `mcp_adapter/core/` | MCP 共享核心：`domain.py` 类型/阈值、`timefmt.py` 时间口径、`analytics.py` 纯计算 |
| `scripts/deploy_mcp.sh` | 两个 MCP server 一起发布到 `/root/health_tools`（`--dry-run` / `--restart` / `--only`） |
| `generate_report.py` | PDF health report generation (reportlab) |
| `models.py` | SQLAlchemy models for Alembic migrations |

### Database

- **本地 / 生产 (SQLite)**: `glucose.db`（默认，可 `SUGAR_BEE_DB_PATH` 覆盖；生产为 WAL 模式）
- **PostgreSQL 逃生舱**: 仅当设置 `SUGAR_BEE_DATABASE_URL` 时启用；不是现役生产环境

`DB_TYPE` 由 `core/config.py` 自动判断：有 `SUGAR_BEE_DATABASE_URL` 则为 `postgres`，否则 `sqlite`。
`utils/sql_dialect.py` 提供统一 SQL 片段（`date_sql`、`epoch_sql` 等），业务代码无需写 `if DB_TYPE`。

Core `records` table stores all health data types (glucose/bp/exercise/diet/weight/medication) via a `type` column. All queries filter by `user_id`。

### Background Threads

- AI prediction (`predict_morning_fpg`, `predict_post_exercise_glucose`) runs in daemon threads
- 备份由服务器 cron 快照执行；应用内**不再**启动自动备份线程（见「数据备份分层」）
- Garmin auto-sync every 2h (configurable via `GARMIN_SYNC_INTERVAL`)
- Uses separate `sqlite3.connect()` connections (not Flask `g`)

### AI Provider Chain

One ordered list (`settings.AI_PROVIDER_ORDER`) serves all four task types; `settings.AI_TASK_PROVIDER_ORDER` can override it per task.

端砚 Sage-A1.5 → SenseNova deepseek-flash → Agnes → ModelScope

- `settings.AI_PROVIDERS` holds base URL, per-provider `extra_body` shape, timeout and the model list per task
- `extra_body` differs per provider: ModelScope needs the flat `{'enable_thinking': False}`; 端砚/Agnes need the nested `chat_template_kwargs` form — the flat form silently does nothing on 端砚
- Thinking models put their output in `reasoning_content` and return an empty `content`; `_try_provider` treats empty content as a failure and keeps descending, otherwise it would silently return nothing
- `call_chat_stream` shares the same order but stays a separate function (messages array + generator vs single prompt + string)
- `vision` runs ModelScope-first (`Qwen3.5-122B` → `Qwen3.5-397B`). Same 27-page report: 122B 191s/133 items/4 divergent, 端砚 Sage-A1.5 458s/137/14, SenseNova deepseek-flash 669s/135/14, Agnes 3.0-flash 977s/140/23, Agnes 2.5-flash 177s/104/13. `Qwen3.8-*` were tested and rejected — no gain, and `Flash-Next` splits historical trend rows into duplicate items
- SenseNova `vision` is `['deepseek-flash']` only: `sensenova-6.8-flash-lite` took 1292s, dropped 9/27 pages and returned 50 items on that report
- 端砚 `deepseek-v4.1-flash-1017` needs ~93s to read an image, beyond its 60s timeout, so it is deliberately kept out of `vision` (it backs up text/report/chat)
- `utils/report_processing.MAX_PARSE_WORKERS = 1`: at 2 concurrent batches ModelScope answers 429 "Request rate increased too quickly" and a 27-page report lost 9/27 pages; serial runs produced zero 429 across 54 batches
- `_try_provider` retries once after a 3s backoff on 429 / timeout / connection errors; empty content and other deterministic failures skip the retry and move straight to the next model

## Linting

- **Tool**: ruff (in dev deps: `uv pip install ruff`)
- **Global config**: `~/.config/ruff/ruff.toml` — all projects inherit this
- **Project config**: `pyproject.toml` extends global, adds project-specific ignores

```bash
# Check code
uv run ruff check .

# Auto-fix
uv run ruff check . --fix

# Check specific file
uv run ruff check app.py
```

**ruff config in `pyproject.toml`**:
```toml
[tool.ruff]
extend = "~/.config/ruff/ruff.toml"

[tool.ruff.lint]
select = ["E", "F", "W", "I", "N", "UP", "B", "C4", "SIM"]
ignore = ["E501", "E402", "E702"]  # E402/E702 for test files
```

**Global rules**: `E` (errors), `F` (Pyflakes), `W` (warnings), `I` (imports), `N` (naming), `UP` (pyupgrade), `B` (bugbear)

## Testing

- **Framework**: pytest 9.x, 69 test files, **1836 tests** + 2 skipped
- **Coverage**: **97%** (6,372 statements, 175 missing; CI threshold `fail_under=95`)
- **CI threshold**: `fail_under=95` in `pyproject.toml`
- **Test DB**: Each test gets a temp SQLite file via `db_info` fixture; `SUGAR_BEE_DB_PATH` env var set automatically
- **Auth helper**: `client_authenticated` fixture creates `_test` user and logs in
- **Isolation**: `isolate_db` fixture patches `core.config.DB_NAME` for integration tests
- **Async support**: `pytest-asyncio` for MCP server async tests
- **CI env vars**: `SECRET_KEY=test-secret-key-for-ci`, `FLASK_ENV=testing`

### Key Test Files

| File | Coverage Target |
|---|---|
| `test_app_py.py` | `app.py`: index route, backup, Garmin sync, background tasks |
| `test_ai_client.py` | `ai_client.py`: provider order, empty-content fallback, CN endpoint, stream fallback |
| `test_auth_decorators.py` | `utils/auth.py`: login_required, login_or_token_required |
| `test_generate_report.py` | `glucose_parser.py`: parse, history_context |
| `test_glucose_parser.py` | `glucose_parser.py` additional branches |
| `test_mcp_server.py` | `mcp_adapter/servers/writer.py`: all tools, inline batch, regex parse |
| `test_routes_coverage.py` | Route coverage gaps: auth, health, records, user |
| `test_remaining_routes.py` | Prediction, meds, admin, font registration |
| `test_services_garmin.py` | Garmin connect API, activity mapping, sync logic |
| `test_user_manager.py` / `test_user_manager_extended.py` | User CRUD, password, phone/email auth bindings |

### CI (GitHub Actions)

```yaml
# .github/workflows/ci.yml
- pip install -r requirements.txt
- pytest -v          # 数量以当前套件为准
- py_compile check   # syntax validation
- docker build -t sugar-bee:ci .
```

**Note**: CI uses `pip` (not `uv`) — intentional for GitHub Actions compatibility.

## Gotchas

- **功能模块与品牌**：模块白名单唯一来源是 `branding.ALL_MODULES`（glucose / blood_pressure / exercise / weight / medication / diet / bone_density / checkup），前端 `index.html` 的 Jinja `ALL_MODULES`、`MODULE_LABELS` 和 JS `ACTIVE_MODULES` 必须同步
- 新用户默认 `branding.BASE_MODULES`（慢病管理基础版：血压/用药/体重/运动/餐食/骨密度/体检），血糖按首次引导场景显式开启；`enabled_modules` 为空仍视为「全部启用」（历史兼容）
- **`enabled_modules` 空数组 = 全部启用**，不是「一个都不要」。所有读它的地方必须用同一套语义：`app.py` 首页和 `/api/user/modules` 都是 `or ALL_MODULES`；`/api/user/branding` 返回的是原始值（`[]`），前端 `initOnboarding()` 必须自己补上 `raw.length ? raw : data.all_modules`。写它的两个接口都禁止空数组（`build_branding_payload` 和 `/api/user/modules` POST），否则「关掉全部」会被读成「全部打开」
- 应用名/图标/标语/场景存于 `user_profiles`（`app_name` / `app_emoji` / `app_tagline` / `persona`），展示前统一走 `branding.resolve_branding()` 回落默认品牌；`app_name` 为空即「未完成初始化」，前端会弹首次引导
- **场景模板只管功能，不管名字**：所有模板默认应用名都是「蜜蜂健康」、默认图标都是 🐝，模板之间只有功能模块和标语不同。`PERSONAS` 里的 `icon` 只用于选择卡片上的小图标（让选项看起来不一样），不会被写进用户品牌设置；`emoji` / `name_suggestions` 由 `persona_options()` 统一注入。历史行为是每个模板各起各的名字（我的血压本 / 我的运动日志），一家人的界面看起来像六个不同应用，已废弃
- **场景模板固定 4 个**（`daily_health` 日常健康 / `glucose_care` 多维控糖 / `fitness` 运动健身 / `family_care` 为家人记录）：血糖是唯一不在 `BASE_MODULES` 里的模块，所以模板差异主要落在「要不要血糖」上。加模板前先想清楚——曾经有 6 个，其中「全部功能」和「控糖」模块完全相同（纯重复），已删。`tests/test_branding.py` 会卡住模板数量、顺序和模块组合重复
- **设置页点场景只换模块**：`applyPersona(persona, prefix)` 里只有 `prefix === 'onboarding'` 才用默认值填名字/图标/标语，设置页只改模块勾选，不能覆盖用户已经改好的名字
- **扩容模块白名单要配一次性数据迁移**：`enabled_modules` 非空即白名单，老账号存的旧列表里没有新模块，不补的话升级后新功能入口直接消失。做法是在 `utils/db.py` 的 `_apply_module_backfill()` 里加模块名，并把 `MIGRATION_NEW_MODULES` 换个新标记名（标记存 `app_migrations` 表，只跑一次，否则用户主动关掉后重启又被打回）
- **首次引导不能套用模板覆盖老配置**：`initOnboarding()` 里若 `branding.enabled_modules` 非空就沿用其勾选，只在新账号时才 `applyPersona()`。默认模板 `daily_health` 不含血糖，套用会把血糖用户的血糖模块冲掉
- **两段式引导**：先「品牌初始化」(`onboardingModal`)，再「新手使用引导」(`tutorialModal`，教怎么记、怎么测才准)。后者由 `maybeShowTutorial()` 触发，标记存 `localStorage['sbTutorialSeen:<userId>']`（按用户隔离，同设备换人要再教一次），右上角菜单「📖 使用引导」可随时重看
- **引导文案要跟着模块走**：`tutorialModal` 里的示例和「怎么测才准」各段都用 `{% if 'xxx' in active_modules %}` 包着。妈妈/岳母没有血糖模块，讲「长按血糖格子」等于讲了个不存在的功能。`tests/test_tutorial.py` 会校验这层条件
- **AI 生成类功能必须先过模块门禁**（历史 bug）：血糖预测曾挂在首页后台线程上无条件跑，给不测血糖的家人凭空插「空腹 6.x mmol/L」+ 一段 AI 解释，在「每日详情」里看着像他自己测的。现在三层都要挡：
  1. 入口层：`app.py` 首页 `if 'glucose' not in enabled_modules` 就不起线程；`/trigger_prediction` 直接 400 `module_disabled`；`backfill_post_exercise_predictions` 开头短路
  2. 渲染层：`renderDayDetails` 和日视图时间轴的循环里 `if (r.is_predicted && !ACTIVE_MODULES.has('glucose')) return;` —— 只藏「预测」徽章不够，数值/类型/AI 解释会一起漏出来
  3. 数据层：`utils/db.py::_apply_prediction_cleanup()` 一次性删掉非血糖用户的历史 `is_predicted = 1` 记录（只删 AI 生成的，用户真实数据一条不动）
  门禁**不要放进 `predict_morning_fpg` 内部**：那些函数被大量测试用精确的 `fetchone.side_effect` 序列驱动，内部多一次查询会把序列整体错位
- **报告上传走 `utils/report_files.py`，不要直接塞 base64 给视觉模型**（历史 bug：只支持单张 jpg，PDF 直接被拒）。两个入口 `/api/checkup/parse` 和 `/api/bone/parse` 都先用 `to_report_pages(images_b64)` 展开全部页面，再交给 `utils/report_processing.py` 分批：
  - PDF 有可靠原生文字层时走文本模型；扫描件、乱码、文本输出异常或指标缺乏原文依据时回退视觉模型。视觉页才用 pypdfium2 惰性渲染成 JPEG（`PDF_DPI=150`），不要在请求开始时渲染整份 PDF
  - `MAX_IMAGES=3` 是**每次模型调用**的页数上限，`MAX_REPORT_PAGES=50` 是整次上传的安全上限；整份报告必须全部处理，超过上限明确报错，不能静默截断。模型并发最多 2，部分失败必须返回 `failed_pages` / `warnings`
  - 前端 `REPORT_MAX_FILES=50` 只负责超限提示，不得再 `slice()` 静默丢弃文件；失败页提示要转义
  - 解码失败抛 `ReportFileError`，路由统一转 400 + 「请上传体检报告照片或 PDF」，不要让它冒成 500
  - 渲染后的图片一律按 `image/jpeg` 往下传，别再用上传时的 mime（PDF 的 mime 传下去模型会报错）

- **`{% set active_modules %}` 必须放在模板最顶部**（`<body>` 之后第一件事）：右上角头像菜单里的入口也要按模块显示，Jinja 的 `{% set %}` 只对之后的内容生效，放到页面中间会让菜单渲染时 `active_modules` 还是 undefined，条件恒为假、入口静默消失
- **低频功能入口在头像菜单里**：骨密度 / 体检历史一年才做一次，不占首页版面，入口是头像菜单里「💊 药物管理」下面那两项（带「最近一次」摘要，靠 `boneEntrySummary` / `checkupEntrySummary` 两个 id 填充）。药物管理本身也做了 `medication` 模块判断——运动健身模板没有用药，不该出现这个入口
- **首页趋势卡片必须跟着模块开关走**（历史 bug）：`glucoseMonitorCard` / `bloodPressureChartCard` / `weightChartCard` 曾经无条件渲染，没开血糖的家人打开首页会看到一张只有绿色目标区间、一条数据都没有的「血糖趋势」图，像是自己的记录丢了。三张卡片现在都包在 `{% if 'xxx' in active_modules %}` 里；对应的 `initGlucoseChart` / `initBloodPressureChart` / `initWeightChart` 开头有 `if (!document.getElementById('xxx')) return;` 兜底——卡片不渲染时它们会被 JS 调用到（`changeBPRange` 等），缺这行就是 TypeError。血压/体重还有一层「没数据就 `display:none`」的 JS 兜底，但那只管有没有数据，管不了模块关没关
- **`avg_glucose` 的黑名单要跟着新维度补**：`services/timeline_service.py` 用「value>0 且没有 systolic_pressure 且 type 不在黑名单」判断一条记录是不是血糖，黑名单漏一个类型就会把别的维度当血糖算（`体重` 漏过一次，日历上出现「血糖68 (0%)」）。前端 `generateCalendarEvents` 里的 `NON_GLUCOSE_TYPES` / `isGlucoseEntry` 是同一份规则，改一边要改另一边
- **能量统计只在真记了饮食时显示**（两轮历史 bug）：后端恒按 `净热量 = 摄入 - (基础代谢 + 运动消耗)` 算，什么都没记的一天 `净热量 = 0 - 基础代谢` 也恒为负，于是日历徽章和每日详情天天写着「👍 减糖减脂 1417」，等于说「你躺着就减了 1417 大卡」。第一轮修法是「记了饮食**或**运动就显示」，第二轮用户反馈：只记运动的那天摄入是「未知」不是 0，「能量缺口」还是编的——最终口径收紧为 **必须有摄入数据（`cal_in > 0`）才显示**（2026-10-30 定稿）。徽章文案为「👍 能量缺口 X」（绿）/「⚠️ 能量盈余 X」（红），与日视图 chips 同口径。三个渲染点（`generateCalendarEvents` 的能量徽章、`showDayStats` 的 chips 行、`renderDayDetails` 的统计行）统一用 `hasEnergyData(stats)` 把关，`tests/test_home_energy_badge.py` 会卡住调用点数量和口径（判断里不许再出现 `cal_out_exercise`）
- **CGM 槽位匹配口径：5 分钟窗口、窗口内 CGM 优先**（2026-10-29 定稿，勿改回 30 分钟）：三个入口必须同步——`routes/api_dashboard.py::api_day_overview`、`routes/api_prediction.py::prediction_status`、`services/dashboard_service.py::get_dashboard_stats`。规则：CGM 读数距槽位 ≤5 分钟才算数（6–30 分钟窗外回退手工记录）；`prediction_status` 里窗口内有 CGM 时**以 CGM 为准并重算预测误差**，不再只作「无手工记录时的兜底」。手工记录按 type 归槽（空腹→fasting），CGM 按时间贴近槽位，两套匹配逻辑不要混。CGM 归槽后的**达标标准**（2026-11-25 用户拍板）：cgm_compliance_type 各槽位用自身类别标准——空腹/餐前/晚饭前按餐前（数值同空腹）、运动后按运动后（4.0-8.0，下限宽松防低血糖误报、上限 8.0 为用户拍板的个人基线）、睡前按睡前（5.0-8.0，夜间安全）、其余按餐后 2 小时；前后端（glucose_slots.cgm_compliance_type / app.js cgmComplianceType）已同口径，改一处必须同步另一处
- **测量槽位唯一来源是 `glucose_slots.py`**（2026-11-24 落地，勿再硬编码 07:15）：每用户存 `user_profiles.glucose_slots`，空/坏 = 默认 6 个（按创始人父亲作息定；2026-11-25 运动后移出出厂默认，可在编辑器加回，历史变体「早餐前」仍能归槽）。类别只能从 `GLUCOSE_SLOT_TYPES` 白名单选（决定达标标准），用户可改名称/时刻/是否参与预测（≤12 个、时刻与类别不可重复）；保存与显示一律按时刻升序，新增槽位自动落进一天的时间线而不是表尾；**保存/读取按类别从 `DEFAULT_ALIASES_BY_TYPE` 恢复出厂同义词**（早餐前→运动后、晚餐前→晚饭前这类历史变体标签的归槽能力不能丢）。首页卡片、日概览、预测落库、AI 提示词都经 `slots=` 参数从它读——dashboard/prediction 的测试用精确 fetchone 序列驱动，带游标的函数不准在内部自查槽位。AI 识别时间规则：**用户明确说了时刻 → 原样保留；没说 → 才落槽位默认时刻**。突发记录走 `type='临时'` + `ad_hoc=True`（一天可多条、真实时刻不改写；AI/MCP/批量导入无此标记时同日同类型重复保护照旧）。**动态血糖仪开关**（`user_profiles.cgm_enabled`，首页槽位卡结论行旁）：开=常显灰色「⌛ CGM 自动回填 / 待 CGM 回填 N」徽章、不再催手动录入（CGM 导入本就自动归槽），关=缺测标红「未测 N」提醒录入；**已过点未测的统计在服务端**（`today_completion.missed`，dashboard_service 与 day_overview 同口径），首屏 Jinja 与 JS 刷新都显示。boot `cgmEnabled` 下发，切换即存即刷新（`POST /api/user/cgm`）。编辑器保存成功后整页刷新；`addSlotRow` 有等加载保护（弱网下抢先点添加不渲染空选项行）。`tests/test_glucose_slots.py` / `test_adhoc_glucose.py` / `test_parser_explicit_time.py` 卡住这些口径
- **达标率空数据 = None，不是 0**（2026-11-24）：`get_dashboard_stats` 与 `/api/health_stats` 在近 7 天无血糖记录时返回 `compliance=None`，前端显示「近7天暂无血糖数据」而不是伪装成真实的「达标率 0%」；消费方不得把 None 当 0 参与计算或展示，新增消费点必须先判空
- **语音录入走蚂蚁百灵 ASR**（2026-11-24，不再用浏览器 Web Speech API——Chrome 要连 Google 服务器国内不可用）：前端采 PCM 自封 WAV → `POST /api/chat/speech_to_text` → `ai_client.call_speech_to_text`。**双路设计：主路 `Ming-3.0-audio-flash` 逐字转写（chat 接口传音频，数字直接出阿拉伯数字），失败/空输出自动降级 `Ming-3.0-asr-tiny` 官方 transcriptions 接口**（实测四组案例 flash 保真度与格式更好、费用更低；药名类生僻词两家都会错，靠识别后人工确认兜底）。上游只收 **wav/mp3、≤10MB、≤30 秒**（前端自动截断）；录音依赖 `getUserMedia`，仅 HTTPS/本机可用，非安全上下文按钮会提前解释。上游 API 前有反爬 WAF：**短时间高频调用会 403 HTML 临时限流，冷却约几分钟（反复触发会延长），家庭日常用量碰不到**，代码已识别并返回 429+准确提示。key 在 `.env` 的 `ANTLING_API_KEY`（转售平台另配 `ANTLING_BASE_URL`），两个模型名均可配（`ANTLING_TRANSCRIBE_MODEL`/`ANTLING_ASR_MODEL`），未配置 key 时路由返回 503。`tests/test_speech_to_text.py` 卡住双路降级与路由行为
- **默认头像唯一清单是 `utils/avatars.py`**：人物/动物各 9 个，文件在 `static/avatars/defaults/`；空头像按用户 ID 固定回退，主动选择写 `app_users.avatar`，已有上传图不可被回退覆盖。新增默认头像必须同步 SVG、清单和测试；`.gitignore` 与 `.dockerignore` 只给 `defaults/` 开例外，用户上传文件仍忽略
- **Garmin 必须按用户隔离**：绑定关系存 `garmin_bindings`，token 只存 `.garmin_tokens/user_<id>/`，同步按当前用户写库；定时任务遍历全部绑定，不能再由 `GARMIN_EMAIL` 决定是否启动。老全局配置只作兼容，由服务器环境管理，网页解绑前须先移除旧配置，防止自动绑回
- Frontend badge logic (`getBadgeForRate()`) must stay in sync: Python in `settings.py`, JS in `index.html`
- Glucose targets vary by type (fasting/post-1h/post-2h/pre-sleep/post-exercise) — see `settings.py` `GLUCOSE_TARGETS`
- Adding new data dimensions to `records` requires a new `ALTER TABLE` migration in `init_db()`
- `.env` stores API keys, `user_config.json` stores user profiles — both gitignored
- SQLite `date('now')` uses UTC — use `date('now', 'localtime')` when comparing against local timestamps
- **本地调试端口被抢的「假乱码」**（2026-10-28、2026-10-30 各中一次）：Kimi 桌面等外部程序会抢占 `127.0.0.1:5001`（macOS SO_REUSEPORT 共存分流），应答时返回它缓存的未渲染模板快照。症状：页面满屏 `{{ brand.app_name }}` / `{% if %}`、标题变成原始 `{{ ... }}`、响应头没有 Werkzeug `Server`、**Flask 日志里没有该请求记录**——不是代码 bug，别去改模板。排查三连：`lsof -nP -i :5001` 看是否有 Kimi 之类无关进程 LISTEN；带随机参数 curl 一次再查 Flask 日志有没有记录；确认后换 `PORT=50xx` 重启应用并把浏览器切到新端口（登录 cookie 按 host 不区分端口，会话保留）
- **Kimi 右侧面板的「假空白」**（2026-10-30）：Kimi 内置浏览器面板会给页面注入来源不可追溯的隐藏样式（实测把 `#calendar` 算成 `display:none`，项目 CSS/JS/内联样式全部排查过均无来源），症状是每日复盘等区块空白，但系统浏览器（Safari/Chrome）完全正常——不是代码 bug，别去改应用。排查口径：页面里 `getComputedStyle(document.getElementById('calendar')).display` 为 none 且遍历 `document.styleSheets` 所有规则（含 @media）无匹配 → 用系统浏览器对照确认 → 定性为面板环境问题；临时验证可在页面里 `el.style.setProperty('display','block','important')`，刷新即失效
- Coverage pragma `# pragma: no cover` is used on code paths that cannot be traced by coverage.py (subprocess isolation in `app.py`)

## 环境差异（⚠️ 重要）

> 生产环境为家庭私有服务器，公网经 nginx → 容器，HTTPS 使用自签 CA。详细服务器地址、密钥位置、备份与故障处置只记录在本机运维手册中，**不进入 Git**；发版只走 `scripts/ops/deploy_app.sh`，别手打 rsync。原 Cloud Run + Cloud SQL 方案已弃用。

| 场景 | 数据库 | 触发条件 |
|------|--------|---------|
| 本地开发 / 生产 | SQLite（WAL 模式；具体路径由环境配置） | 无 `SUGAR_BEE_DATABASE_URL` |
| PostgreSQL 逃生舱 | PostgreSQL 17 | 有 `SUGAR_BEE_DATABASE_URL`；仅 `database is locked` 月度以上频发时启用，不是现役环境 |

**常见陷阱：**
- 现役生产与本地同为 SQLite，日常改 SQL 只需验证 SQLite 端；PG 分支（`sql_dialect.py`）只有逃生舱演练时才会跑到，改动后必须双端验证
- `_inline_params()` 只会在 PostgreSQL 模式下被调用（`_CompatCursor.execute`），SQLite 不走此路径
- `epoch_sql('?')` 在两种模式下都产生占位符（SQLite: `strftime('%s', ?)`，PG: `EXTRACT(EPOCH FROM ?::timestamp)`）
- `date_sql('timestamp')` 返回列表达式而非占位符（SQLite: `DATE(timestamp)`，PG: `timestamp::date`）
- 生产备份由服务器侧任务执行，应用内自动备份只影响本地
- 生产 SQLite 是 WAL 模式，备份/拷贝必须用 Online Backup API（`make_backup`），直拷活库会得到撕裂文件；旧产物 `glucose_auto_*` / `glucose_backup_*` 不可信。原理与五层定位见「数据备份分层（数据库层）」一节

## 数据备份分层（数据库层）

> 容器镜像另见下一节。这里只讲 `glucose.db` / `octop.db`。

### 什么是「快照」，为什么不能直接 cp

**快照 = 数据库在某一瞬间的完整、独立的副本。** 不是增量和差量：单独把 `glucose_snap_20261201.db` 拷到任何地方、用任何 SQLite 工具打开都能直接读，不依赖原库、不依赖 WAL/journal 文件。

实测（2026-12-01）：快照 8,822,784 字节 / 18 张表 / `records` 29,501 行，与实时库 `glucose.db` **逐项一致**。服务器上留 14 份共 133 MB。

**为什么不能用 `cp` / `shutil.copy2` 直接拷活库：**

生产库是 **WAL 模式**且持续被写入。拷贝动作会横穿写入过程、跨越事务边界，得到「前半段旧、后半段新」的自相矛盾文件——**撕裂副本**。它最危险的地方是**看起来完全正常**：文件能打开、表结构完整、`ls` 大小也合理，只有恢复时选中它才发现数据错乱。

这个坑真实发生过，`app.py` 里留着记录：

```
这里曾经有两个 threading.Timer 定时备份，都已摘除：
  1) auto_backup：用 shutil.copy2 直拷活库，产出"外观合法但可能撕裂"的副本，
     混在可信备份目录里 —— 恢复时选中即拿到坏库；
  2) periodic_gcs_backup：Cloud Run 时代遗产，Lighthouse 上未配 GCS 即静默跳过。
不要在这里加回任何自动备份定时器 —— 两个备份源 = 恢复时的判断题。
```

**唯一允许的做法是 SQLite Online Backup API**（`sqlite3 .backup` / `make_backup()`）。它在**事务边界上取一致视图**，只认那一个时刻的已提交状态：要么全有、要么全无，不掺半截事务。

> 推论：`backups/` 根目录下历史遗留的 `glucose_auto_*.db` / `glucose_before_*.db` 是旧实现产物，**不可信**，恢复时不要选它们。可信的只有 `glucose_snap_*.db`（宿主机 cron 产出）和 `from_lighthouse/` 下的副本（服务器侧快照拉回）。

### 五层定位（按「离你多远」排序）

| 层 | 内容 | 位置 | 频率 | 保留 | 能防什么 | 恢复耗时 |
|---|---|---|---|---|---|---|
| **L1** 本地快照 | `glucose_snap_*.db`（明文） | 服务器 `/opt/sugar_bee/app/backups/` | 每日 03:10 | 14 份 | 误删、改坏、退到当天 | 秒级 |
| **L2** 本机副本 | `glucose_YYYYMMDD.db`（明文） | Mac `~/Code/sugar_bee/backups/from_lighthouse/` | 每日 09:30 | 最近 7 份 + 60 天内周日归档 | **服务器整机故障** | 分钟级 |
| **L3** 智能体桶 | `.db.gz.enc` 密文 | `cos://<桶>/dbtransfer/sugarbee/` | 每日 03:30 | 90 份 | 整机丢失（**日**粒度）+ 异地 | 分钟级 |
| **L4** GitHub Releases | `.db.gz.enc` 密文 | `Golden0Voyager/sugar-bee` Releases | 每周日 03:20 | 12 份（约 3 个月） | 云服务欠费/下线 | 分钟级 |
| **L5** Octop 冷备 | `octop_*.db.gz.enc` 密文 | 服务器 `/opt/sugar_bee/octop_cold/` | 每日 03:25 | 14 份 | 凭据误删/升级搞坏（**无异地副本**） | 秒级 |

> 编号 2026-12-01 重排：新增 L2 本机副本层（`com.sugarbee.dbsync`，此前文档漏记），原 L2 GitHub → L4、原 L4 Octop → L5。

**L1 挡不住盘坏**——它和实时库在同一块盘上。这是为什么上面还有四层：**同机 → 异机 → 异地云 → 第三方托管**，覆盖的故障域逐级放大。健康数据不可重建，所以它是唯一做到四道防线的数据。

**L3 是 2026-11-30 补的**：在此之前"整机丢了 + 只想退到昨天"这个组合无解——L1 在同盘、L2 只到周。实测 8.4 MB 快照压到 **1.10 MB**（7.7x），上传 4.8 秒，每天一份一年才 380 MB。

**加密统一用 `/opt/sugar_bee/.backup_pass`**（gzip + AES-256-CBC + pbkdf2）。L3 与 L4 共用同一把密钥：**丢了它三份异地备份一起作废**，必须离线另存。桶里只放密文，桶密钥泄露也解不开健康数据。

**L5 的短板是有意为之**：`octop.db` 含微信 bot token、飞书 app_secret、`users.password_hash`、TOTP/WebAuthn 凭据，2026-11-12 明确决定不上任何公网位置。所以它只能防误删，防不了盘坏与整机丢失——**这是已知且被接受的缺口**，不要误以为它是异地备份。

**已知副作用：当天快照可能被覆盖。** `routes/api_admin.py` 的「下载备份」会调 `make_backup()` 在**原地重拍一份同名快照**，覆盖当天 03:10 那份。所以 `glucose_snap_YYYYMMDD.db` 的 mtime 是「最后一次被重拍的时间」，不是生成时间（实测 2026-12-01：日志记 03:10 生成 29,498 行，文件 mtime 11:28、29,501 行）。数据本身不损坏，但**当天 03:10 那个时间点会丢失**。判断某份快照的真实生成时间要看 `backups/` 与 `/var/log/sugar_bee_backup.log`，不要只看 mtime。

**脚本与 cron**（全在服务器 `/opt/sugar_bee/`）：

```
10 3 * * *     backup_host.sh          → L1
20 3 * * 0     backup_to_github.sh     → L4
25 3 * * *     backup_octop_cold.sh    → L5
30 3 * * *     backup_to_cos.sh        → L3
```

Mac 侧 `com.sugarbee.dbsync`（每日 09:30）→ L2，走 `scripts/sync_db_from_lighthouse.sh`。

### dev 库与快照的关系（本地测试该用哪个库）

**本地 `uv run python app.py` 默认读仓库根目录 `glucose.db`**（`core/config.py` 的 `get_db_name()`，`SUGAR_BEE_DB_PATH` 可覆盖）。**它不是自动同步的**——2026-12-01 实测它停在 2026-11-28，比服务器落后 3 天且**少 `garmin_sync_states` 表**；启动时 `utils/db.py` 会 `CREATE TABLE IF NOT EXISTS` 静默补一张空表，导致「本地测的 Garmin 行为 ≠ 线上」。

**全库对比结论（2026-12-01，本地 glucose.db vs 当日快照）**：`records` 本地是快照的**严格子集**（本地独有 0 行）；分叉日 **2026-10-30**（服务器当天批量导入 7,160 行 CGM 历史）；本地独有内容只有 8 条 2026-03-09 测试对话 + 5 条本地测试 Garmin 指标——**没有值得保进生产的本地数据**。

**因此没有也不需要「合并」逻辑**（全仓无 ATTACH/merge 实现）。正确做法是**基底替换**——`scripts/dev/use_latest_snapshot.sh`：

```bash
./scripts/dev/use_latest_snapshot.sh              # 生成 dev_snapshot.db，打印启动命令
./scripts/dev/use_latest_snapshot.sh --in-place   # 同时把 glucose.db 替换掉（旧库存档 backups/dev_glucose_*.db，留 5 份）

# 启动（推荐，不动默认库）：
SUGAR_BEE_DB_PATH=~/Code/sugar_bee/dev_snapshot.db PORT=5002 uv run python app.py
```

脚本会先做 `integrity_check` + 行数下界断言（坏快照不落地），且**复制而非直接指向备份**——应用启动的建表写操作会污染 `from_lighthouse/` 里的备份本体，这是设计成 `cp` 的原因。

> 已知代价：dev 库带真实 Garmin 绑定时，`app.py` 启动会同步跑 `auto_garmin_sync()`（连 Garmin API，默认超时 30s），**端口监听要等约 35 秒**——不是卡死，是「dev 像 prod」的代价（2026-12-01 实测）。

五个任务刻意错开时间，避免同时抢 IO。`backup_to_cos.sh` 上传后会**回读解密并比对 `records` 行数**——只报"上传成功"不算数，行数对得上才算。

## 镜像版本与回滚（容器层）

> 数据库已有五层备份（见上一节），**镜像层直到 2026-11-30 才补上异地副本**。
> 本节只讲镜像；数据库恢复见 `docs/RUNBOOK.md` §5。

### 本地回滚（已有，零成本）

`deploy_sugar_bee.sh` 每次部署前会 `docker tag` 出一份 `sugar-bee:prev-<时间戳>`，部署失败自动回滚，
成功后脚本会把手动回滚命令打印出来。**但旧 `prev-*` tag 从不清理**——每个是独立 1.76 GB 层，
40 G 系统盘在 10 次部署后就会被吃光。清理时机：确认新版稳定后，保留最近 3 个即可。

### 云端归档（异地副本）

工具：`~/Code/quant_data/bin/归档镜像到云端.command`

- 双击 → 交互菜单（归档 / 查进度 / 清理旧份）
- `--auto` → 定时模式，由 launchd `com.smartmoney.img-archive` 每月 1 号 11:40 调用（接在 quant 的 `cloud-backup` 11:00 之后，避开带宽争抢）
- **镜像去重**：同一镜像 ID（sha256 前 8 位）已归档过就跳过，否则每月定时会攒出一堆内容完全相同的 421 MB 对象

| 项 | 数值 |
|---|---|
| 压缩 | `docker save \| zstd -3` → 1.76 GB 压到 **421 MB**（4.3x） |
| 上传 | 约 **24 分钟**（限速 300 KB/s，避免占满带宽拖慢服务） |
| 恢复 | 约 **35 秒**（下行不限速） |
| 保留 | 最近 12 个（配额 12 GB，实际每份 421 MB，可用约 28 个） |

**为什么必须从服务器上传、不能从 Mac 传**：镜像是在服务器构建的；Mac 上重建需 `--platform linux/amd64`
走 QEMU 模拟，`pip install` 会慢 3-5 倍，且系统库版本可能与生产不一致——产出不一定是能跑的那个。

**服务器零密钥**：上传使用 Mac 端生成的**预签名 PUT 链接**，服务器不落任何 AK/SK。

修复方式见 `docs/RUNBOOK.md`「镜像回滚」一节。
