# 功能迭代备忘（Feature Backlog）

> 记录已确认要做、但还没排期的功能想法。立项时从这里取，做完就划掉。

---

## 1. 用户自定义槽位（预测 + 前端显示） ✅ 已完成 2026-11-24

**提出**：2026-10-31｜**落地**：2026-11-24（含「其他时间随手记」扩展）

**落地情况**：

- 槽位唯一来源 `glucose_slots.py`：每用户存 `user_profiles.glucose_slots`（JSON 数组，空/坏 = 默认 6 个，2026-11-25 运动后移出出厂默认）；槽位 = {key, type, name, time, icon, emoji, predict, aliases}，类别只能从 `GLUCOSE_SLOT_TYPES` 标准词里选（决定达标标准），最多 12 个；
- 设置页编辑器（`userSettingsModal` 内「血糖测量时间点」）：增删改名称/类别/时刻/是否参与预测，保存走 `/api/user/slots` GET/POST，成功后整页刷新生效；
- 首页卡片、日概览、预测落库时间、AI 提示词全部跟着用户槽位走（`services/` 与路由经 `slots=` 参数接收，不再硬编码 07:15）；槽位保存与显示按时刻升序，新增的自动插进时间线；
- AI 识别时间规则：**用户明确说了时刻 → 原样保留；没说 → 才落槽位默认时刻**（`glucose_parser.py` 提示词第 1 条 + `test_parser_explicit_time.py` 锁住）；
- 突发临时情况：首页卡片「＋ 其他时间测了？记一笔」→ 存 `type='临时'`、`ad_hoc=True` 一天可多条、真实时刻不改写；长按槽位快速录入与 AI 识别预览里的时间都可改；
- 历史数据不动：旧记录的中文 type 标签仍是查询口径，槽位匹配同时兼容历史变体标签（如 `早餐后2小时(11:00)`）。

**遗留（不阻塞）**：生产库 294 条空腹记录里 291 条历史时间戳已丢失（07:15），无法回溯，之后的录入不再改写。

<details>
<summary>立项时的原始记录（2026-10-31，存档）</summary>

**当时现状**：系统内置 7 个固定槽位（`settings.DAILY_ROUTINE`）散落多处硬编码：`glucose_parser.py` 自然语言录入会改写口述时刻（2026-10-31 核实：生产库 294 条空腹记录 290 条时间戳是 07:15）；`services/prediction_service.py` 预测硬编码 07:15；`services/dashboard_service.py` / `routes/api_dashboard.py` / `routes/api_prediction.py` 的槽位匹配各自为政。

**需求**：槽位数量、名称、时刻全部可自定义；自然语言录入优先保留口述真实时刻；前端设置页加编辑器；旧数据 type 体系不变。

**关联**：data-quality 核实记录见 2026-10-31 会话（119 组重复中 86 组是空腹槽位冲突造成的假重复）。

</details>
