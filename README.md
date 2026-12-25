<div align="center">
  <img src="static/icons/bee-icon-512.png" width="96" alt="Sugar Bee 图标">
</div>

<h1 align="center">Sugar Bee · 蜜蜂健康</h1>

<p align="center">
  <strong>面向家庭的健康记录与慢病管理应用</strong><br>
  用一个中文网页，帮家人记录血糖、血压、体重、运动、饮食和用药，<br>
  并通过趋势、日历和 AI 辅助分析理解长期变化。
</p>

<p align="center">
  <a href="https://github.com/Golden0Voyager/sugar-bee/actions/workflows/ci.yml">
    <img src="https://github.com/Golden0Voyager/sugar-bee/actions/workflows/ci.yml/badge.svg" alt="CI">
  </a>
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white" alt="Docker">
  <img src="https://img.shields.io/badge/MCP-ready-6b7280" alt="MCP">
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-MIT-2ea44f" alt="MIT License">
  </a>
</p>

<p align="center">
  <a href="#功能一览">功能一览</a> ·
  <a href="#界面预览">界面预览</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#配置说明">配置说明</a> ·
  <a href="#文档导航">文档导航</a>
</p>

<p align="center">
  <img src="docs/assets/readme-home.png" alt="Sugar Bee 首页：今日概览、血糖槽位与今日记录" width="100%">
</p>

> [!WARNING]
> Sugar Bee 是健康记录工具，不提供医疗诊断。AI 分析和血糖预测只能作为参考，不能替代医生判断或治疗建议。

## 功能一览

| 方向 | 功能 |
| --- | --- |
| 🩸 **健康记录** | 血糖、血压、体重、运动、饮食、用药、骨密度和体检指标 |
| 📈 **血糖管理** | 自定义测量时间点、达标统计、趋势图、月历、临时记录和预测误差回顾 |
| 📝 **多种录入方式** | 表单、自然语言、语音、照片或 PDF 报告、表格批量导入 |
| 🤖 **智能辅助** | 多供应商 AI 自动降级、健康问答、报告解读和可关闭的血糖预测 |
| 🏠 **家庭使用** | 账号密码登录、家庭成员切换、按用户隔离数据、自定义应用名称与功能模块 |
| 👵 **适老化界面** | 大字号、清晰状态色、较大的触控区域和移动端布局 |
| ⌚ **外部数据** | 可选 Garmin 同步、Apple Health 同步和 CGM 表格导入 |
| 🔌 **自动化集成** | 提供只读分析和写入两类 MCP Server，供支持的 Agent 调用 |

> **血糖测量槽位**：默认提供 6 个测量槽位。每位用户可以修改名称、类别和时间，也可以决定是否参与 AI 预测；删除或停用的槽位不会继续生成预测。

## 界面预览

| 趋势分析 | 每日复盘 |
| :---: | :---: |
| [<img src="docs/assets/readme-charts.png" alt="血糖、血压与体重趋势" width="100%">](docs/assets/readme-charts.png) | [<img src="docs/assets/readme-calendar.png" alt="每日复盘日历" width="100%">](docs/assets/readme-calendar.png) |

<sub>截图使用演示数据，点击图片可查看原图。</sub>

## 快速开始

### 环境要求

| 依赖 | 说明 |
| --- | --- |
| Python | **3.12 或更高版本** |
| [uv](https://docs.astral.sh/uv/) | 用于安装依赖和运行项目 |
| Docker | 可选，用于容器化运行 |

### 本地运行

```bash
# 1. 获取代码
git clone https://github.com/Golden0Voyager/sugar-bee.git
cd sugar-bee

# 2. 安装依赖
uv pip install -r requirements.txt

# 3. 创建本地配置；真实密钥不会提交到 Git
cp .env.example .env

# 4. 生成 Flask 会话签名密钥，把输出写入 .env 的 SECRET_KEY
uv run python -c "import secrets; print(secrets.token_urlsafe(48))"

# 5. 启动开发服务
uv run python app.py
```

启动后打开 <http://127.0.0.1:5001>。

首次进入后，按页面引导设置应用名称、使用场景和需要的功能模块。不配置 AI 密钥也可以手动记录；AI 录入、语音转写等对应功能会不可用或提示完成配置。

### Docker 运行

```bash
cp .env.example .env
# 填写 SECRET_KEY 后启动
docker compose up --build -d
```

容器默认只监听 `127.0.0.1:5000`。数据库、备份、头像和 Garmin 令牌通过目录挂载持久化。公网访问应另行配置反向代理、HTTPS 和安全 Cookie，不要直接暴露 Flask 或容器端口。

## 配置说明

完整配置模板见 [`.env.example`](.env.example)。常用配置如下：

| 配置项 | 是否必需 | 用途 |
| --- | --- | --- |
| `SECRET_KEY` | 是 | Flask 会话签名；生产环境必须使用独立随机值 |
| `SUGAR_BEE_DB_PATH` | 否 | 覆盖本地 SQLite 数据库路径，默认是 `glucose.db` |
| `INTERN_API_KEY` 等 AI 密钥 | 否 | 自然语言、图像、报告和聊天等 AI 功能 |
| `ANTLING_API_KEY` | 否 | 蚂蚁百灵语音转写 |
| `AGENT_API_TOKEN` | 否 | 内部 API 与 MCP 写入鉴权；留空时相关入口保持关闭 |
| `GARMIN_EMAIL` 等 | 否 | Garmin 集成；也可以由用户在网页中自行绑定 |
| `TZ` | 否 | 业务时区，默认 `Asia/Shanghai` |

> **不要提交本地数据**：`.env`、数据库、用户上传文件和 Garmin 令牌均属于本地数据，不应提交到仓库。

## 数据与备份

- 本地默认使用 SQLite，数据库文件为 `glucose.db`。
- 多用户业务数据统一保存在 `records` 等表中，查询按用户隔离。
- 生产环境使用定时快照和健康检查，具体保留策略以本机运维手册为准。
- **不要直接复制正在写入的 SQLite 数据库。** 生产备份与恢复必须使用 SQLite Online Backup 流程，避免得到不完整副本。

## 测试与质量

```bash
# 全量测试
uv run python -m pytest tests/ -q

# 查看覆盖率
uv run python -m pytest tests/ --cov --cov-report=term-missing

# Python 代码规范检查
uv run ruff check .

# 前端脚本语法检查
node --check static/js/app.js
```

CI 会在推送到主分支或提交 PR 时运行测试、Python 语法检查和 Docker 构建。修改功能时应同时补充或更新回归测试。

## 生产发版

现有生产环境的唯一发版入口是 `scripts/ops/deploy_app.sh`：

```bash
# 先查看同步范围，不连接服务器
scripts/ops/deploy_app.sh --dry-run

# 确认主分支已合并后执行
scripts/ops/deploy_app.sh
```

脚本会排除数据库、备份、密钥和用户文件，比对发版前后的线上数据库指纹，重建镜像与容器，并执行健康检查。服务器地址、备份、恢复和故障处理记录在本机运维手册中，不进入公开仓库。

## 项目结构

```text
sugar-bee/
├── app.py                  # Flask 应用入口与后台任务
├── routes/                 # 登录、记录、健康、预测、报告等 HTTP 路由
├── services/               # 仪表盘、预测、Garmin 等业务逻辑
├── templates/index.html    # 单页应用模板
├── static/                 # 前端 JavaScript、CSS 和静态资源
├── glucose_slots.py        # 血糖测量槽位的唯一来源
├── ai_client.py            # AI、视觉和语音识别调用层
├── utils/db.py             # 数据库连接、建表与迁移
├── mcp_adapter/            # MCP 只读分析与写入服务
├── scripts/ops/            # 发版和运维脚本
└── tests/                  # 自动化测试
```

技术栈：Flask、SQLite、Jinja2、Bootstrap 5、Chart.js、FullCalendar、OpenAI 兼容接口、pytest 和 Docker。

## 文档导航

| 文档 | 用途 |
| --- | --- |
| 本机运维手册（不进入 Git） | 生产自检、发版、备份、恢复与故障处理 |
| [`mcp_adapter/README.md`](mcp_adapter/README.md) | MCP 与内部 API 接入方式 |
| [`AGENTS.md`](AGENTS.md) | 项目约定、架构要点和常见陷阱 |
| [`docs/feature-backlog.md`](docs/feature-backlog.md) | 已确认但尚未排期的功能想法 |
| [`docs/260616-DEV_NOTES.md`](docs/260616-DEV_NOTES.md) | 历史开发记录，仅作背景参考 |

## 贡献与安全边界

欢迎通过 PR 提交改进。请保持改动聚焦，运行相关测试，并避免提交真实健康数据、密钥、令牌或用户文件。

本项目目前按家庭自用场景维护。部署到公网前，应设置高强度 `SECRET_KEY`、为账号设置密码、启用 HTTPS，并妥善保护服务器和备份。自签证书只有在设备正确安装并信任后，才能消除浏览器警告。

## License

本项目采用 [MIT License](LICENSE)。

<p align="center">
  <sub>Created and maintained by <strong>Haining Yu</strong></sub>
</p>
