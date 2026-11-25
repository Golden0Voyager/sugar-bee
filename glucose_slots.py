"""
血糖测量作息表（槽位）—— 唯一来源。

一个槽位 = {key, type, name, time, icon, emoji, predict, aliases}
  key      稳定标识。默认 6 个固定不变；用户新增的用 c<8位hex>
  type     记录类型标签（records.type 的标准词）。达标范围、历史统计、槽位匹配
           都按它查，所以用户只能从 GLUCOSE_SLOT_TYPES 里选，不能自造
  name     显示名，用户可改
  time     HH:MM 默认时刻：AI 识别没说时间时的兜底、预测落库时间、首页卡片
  predict  是否参与 AI 预测
  aliases  匹配记录类型时的同义词（如 晚饭前 / 晚餐前）

存储：user_profiles.glucose_slots（JSON 数组）。空 / 缺 / 坏 = 默认 6 个。
默认 6 个按创始人父亲的实际作息定（2026-11-25 运动后移出出厂默认：它只在运动
的日子才有意义，运动后读数走「其他时间记一笔」/ CGM 自动覆盖；需要时编辑器可加回）。
每个账号可改成自己的。改动只影响之后的预测与显示，历史记录一个字不动。

消费方（都从这里读，不要再各写一份）：
  glucose_parser（提示词时间规则）、dashboard_service / api_dashboard（每日卡片）、
  prediction_service / api_prediction（预测时间点）、app.js（快速录入、趋势图 CGM 取点）。

为什么读用户的槽位不直接在 service 里查库：dashboard / prediction 的测试用
MagicMock 游标 + fetchall.side_effect 精确序列驱动，多一条查询会把序列整体错位。
所以带 db/cursor 的函数一律通过 ``slots=`` 参数接收，由调用方（app.py / 路由）先解析好。
"""
from __future__ import annotations

import copy
import json
import re
import uuid

MAX_SLOTS = 12
NAME_MAX_LEN = 12

# 记录类型标准词（与 glucose_parser 提示词里的「血糖测量类型」保持一致）
GLUCOSE_SLOT_TYPES = (
    '空腹', '餐前', '餐后1小时', '餐后2小时',
    '早餐后2小时', '午餐后2小时', '晚餐后2小时', '晚饭前', '睡前', '运动后',
)

# 泛称类型：匹配记录时只认完全相同，避免「餐后2小时」抢走「早餐后2小时」
_GENERIC_TYPES = {'餐后2小时', '餐后1小时', '餐前'}

# 槽位 → 图标（Bootstrap Icons / emoji），自定义槽位按类别取
_TYPE_ICON = {
    '空腹': ('sunrise', '🌅'), '餐前': ('clock', '⏰'), '运动后': ('bicycle', '🏃'),
    '餐后1小时': ('cup-hot', '☕'), '餐后2小时': ('cup-hot', '☕'),
    '早餐后2小时': ('cup-hot', '☕'), '午餐后2小时': ('sun', '🌞'),
    '晚餐后2小时': ('moon-stars', '🌙'), '晚饭前': ('clock', '🍽️'), '睡前': ('moon', '😴'),
}

DEFAULT_SLOTS = (
    {'key': 'fasting', 'type': '空腹', 'name': '空腹', 'time': '07:15',
     'icon': 'sunrise', 'emoji': '🌅', 'predict': True, 'aliases': ['早空腹']},
    {'key': 'post_breakfast', 'type': '早餐后2小时', 'name': '早餐后2h', 'time': '11:00',
     'icon': 'cup-hot', 'emoji': '☕', 'predict': True, 'aliases': ['早餐后']},
    {'key': 'post_lunch', 'type': '午餐后2小时', 'name': '午餐后2h', 'time': '14:30',
     'icon': 'sun', 'emoji': '🌞', 'predict': True, 'aliases': ['午餐后']},
    {'key': 'pre_dinner', 'type': '晚饭前', 'name': '晚饭前', 'time': '17:30',
     'icon': 'clock', 'emoji': '🍽️', 'predict': True, 'aliases': ['晚餐前']},
    {'key': 'post_dinner', 'type': '晚餐后2小时', 'name': '晚餐后2h', 'time': '20:00',
     'icon': 'moon-stars', 'emoji': '🌙', 'predict': True, 'aliases': ['晚餐后']},
    {'key': 'bedtime', 'type': '睡前', 'name': '睡前', 'time': '22:00',
     'icon': 'moon', 'emoji': '😴', 'predict': True, 'aliases': []},
)

# 类别 → 同义词：覆盖全部标准类别（含已移出出厂默认的运动后，
# 用户重新加回时也能认「早餐前」这类历史变体）。保存/读取时按类别恢复
TYPE_ALIASES = {
    '空腹': ('早空腹',),
    '运动后': ('早餐前',),
    '早餐后2小时': ('早餐后',),
    '午餐后2小时': ('午餐后',),
    '晚饭前': ('晚餐前',),
    '晚餐后2小时': ('晚餐后',),
}
DEFAULT_ALIASES_BY_TYPE = {s['type']: list(TYPE_ALIASES.get(s['type'], ())) for s in DEFAULT_SLOTS}

# 餐食记录的默认时刻（不是血糖槽位，但提示词里要一起给模型）
MEAL_TIME_RULES = (
    '         - "晨跑前" / "运动前吃的" -> 07:00（餐食记录）\n'
    '         - "早餐" -> 09:00（餐食记录）\n'
    '         - "午餐" -> 11:30（餐食记录）\n'
    '         - "晚餐" -> 18:00（餐食记录）'
)

# 泛称「餐后」「餐前」记录按小时归到默认槽位（与改动前的行为一致；自定义槽位不参与）
_GENERIC_POST_WINDOWS = {'post_breakfast': (10, 13), 'post_lunch': (13, 17), 'post_dinner': (19, 23)}
_GENERIC_PRE_WINDOWS = {'pre_dinner': (16, 19)}

# 预测状态页的匹配词（默认槽位；与改动前一致）
_PREDICTION_PATTERNS = {
    'fasting': ['空腹', '早空腹'],
    'post_exercise': ['运动后'],
    'post_breakfast': ['早餐后', '餐后2小时', '餐后1小时'],
    'post_lunch': ['午餐后'],
    'pre_dinner': ['晚饭前', '晚餐前', '餐前'],
    'post_dinner': ['晚餐后'],
    'bedtime': ['睡前'],
}

_TIME_RE = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')
_KEY_RE = re.compile(r'^[a-z][a-z0-9_]{0,31}$')


# ---------- 读取 ----------

def default_slots():
    """默认 6 个槽位的深拷贝（调用方可以随意改）。"""
    return copy.deepcopy(list(DEFAULT_SLOTS))


def slots_from_user(user):
    """从 user_manager.get_user() 返回的字典里取槽位；没有 / 格式坏 → 默认。永不抛异常。"""
    raw = (user or {}).get('glucose_slots') if isinstance(user, dict) else None
    if raw is None:
        return default_slots()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return default_slots()
    slots, _error = validate_slots(raw)
    return slots if slots else default_slots()


def get_slots(user_id):
    """按用户 ID 读取槽位（自己开连接，不走 Flask g / 业务游标）。任何失败都回落默认。"""
    if not user_id:
        return default_slots()
    try:
        from user_manager import UserManager
        return slots_from_user(UserManager().get_user(user_id))
    except Exception:  # noqa: BLE001 — 读不到作息表不该拖垮首页/预测，用默认即可
        return default_slots()


def to_minutes(time_str):
    """'HH:MM' → 当日分钟数；格式不对返回 None。"""
    m = _TIME_RE.match(time_str or '')
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def fasting_slot(slots):
    """空腹槽位（空腹预测用它的时间点）；没有就退回第一个槽位。"""
    for slot in slots:
        if slot.get('type') == '空腹' or slot.get('key') == 'fasting':
            return slot
    return slots[0] if slots else None


def fasting_time(slots):
    """空腹预测落库用的 'HH:MM'。"""
    slot = fasting_slot(slots or default_slots())
    return (slot or {}).get('time') or '07:15'


def exercise_slot(slots):
    """运动后槽位；没有返回 None。"""
    for slot in slots:
        if slot.get('type') == '运动后' or slot.get('key') == 'post_exercise':
            return slot
    return None


def prediction_slots(slots):
    """参与 AI 预测的槽位 → [{'type', 'time': 'HH:MM:SS'}]（空腹、运动后由各自的预测函数处理，排除）。"""
    result = []
    for slot in slots:
        if not slot.get('predict', True):
            continue
        if slot.get('type') in ('空腹', '运动后'):
            continue
        result.append({'type': slot['type'], 'time': f"{slot['time']}:00"})
    return result


# ---------- 校验 / 保存 ----------

def validate_slots(payload):
    """校验前端提交的槽位数组 → (slots, None) 或 (None, 错误信息)。

    规则：1~MAX_SLOTS 个；类别必须是标准词；时刻 HH:MM；名称 1~NAME_MAX_LEN 字；
    时刻不重复；类别不重复（同一类别两个时间点，匹配和预测都会打架）。
    新行没有 key 的由服务端分配。
    """
    if not isinstance(payload, list) or not payload:
        return None, '请至少保留一个测量时间点'
    if len(payload) > MAX_SLOTS:
        return None, f'最多 {MAX_SLOTS} 个时间点'

    slots, seen_keys, seen_times, seen_types = [], set(), {}, {}
    for item in payload:
        if not isinstance(item, dict):
            return None, '时间点格式不正确'
        slot_type = str(item.get('type') or '').strip()
        if slot_type not in GLUCOSE_SLOT_TYPES:
            return None, f'「{slot_type or "空"}」不是标准测量类别'
        time_str = str(item.get('time') or '').strip()
        if not _TIME_RE.match(time_str):
            return None, '时间格式应为 HH:MM'
        name = str(item.get('name') or '').strip()[:NAME_MAX_LEN]
        if not name:
            return None, '名称不能为空'
        key = str(item.get('key') or '').strip()
        if key and not _KEY_RE.match(key):
            key = ''
        if not key or key in seen_keys:
            key = f'c{uuid.uuid4().hex[:8]}'
        if time_str in seen_times:
            return None, f'「{name}」和「{seen_times[time_str]}」设在同一时刻 {time_str}'
        if slot_type in seen_types:
            return None, f'「{name}」和「{seen_types[slot_type]}」是同一类别，只能保留一个'
        seen_keys.add(key)
        seen_times[time_str] = name
        seen_types[slot_type] = name
        predict = item.get('predict', True)
        if not isinstance(predict, bool):
            return None, 'predict 必须是布尔值 true 或 false'
        icon, emoji = _TYPE_ICON.get(slot_type, ('clock', '⏰'))
        # 同义词按类别恢复（含重新加回的运动后），兼容历史变体标签
        slots.append({
            'key': key, 'type': slot_type, 'name': name, 'time': time_str,
            'icon': icon, 'emoji': emoji,
            'predict': predict,
            'aliases': list(TYPE_ALIASES.get(slot_type, ())),
        })
    # 按时刻升序保存与展示：新增槽位固定追加在表尾会让卡片顺序错乱，统一按一天的时间线走
    slots.sort(key=lambda s: s['time'])
    return slots, None


# ---------- 匹配（首页卡片 / 日概览共用） ----------

def _type_matches(slot, record_type):
    slot_type = slot.get('type') or ''
    if not slot_type:
        return False
    if slot_type in _GENERIC_TYPES:
        return record_type == slot_type
    if slot_type in record_type:
        return True
    return any(alias and alias in record_type for alias in slot.get('aliases') or [])


def match_slot(slot, record_type, record_hour):
    """一条记录是否属于这个槽位。

    具体类别（早餐后2小时…）按子串匹配；泛称「餐后」「餐前」只认完全相同，
    再归到槽位：默认槽位按小时窗口（10-13 早餐后 / 13-17 午餐后 / 16-19 晚饭前 /
    19-23 晚餐后，与改动前一致），自定义槽位按「离槽位时刻 90 分钟内 + 类别带前/后字」。
    """
    rt = record_type or ''
    if _type_matches(slot, rt):
        return True
    hour = record_hour if isinstance(record_hour, int) else -1
    if '餐后' in rt and not any(k in rt for k in ('早餐后', '午餐后', '晚餐后')):
        window = _GENERIC_POST_WINDOWS.get(slot.get('key'))
        if window:
            return window[0] <= hour < window[1]
        return _near_custom_slot(slot, hour, '后')
    if '餐前' in rt and not any(k in rt for k in ('早餐前', '午餐前', '晚餐前', '晚饭前')):
        window = _GENERIC_PRE_WINDOWS.get(slot.get('key'))
        if window:
            return window[0] <= hour < window[1]
        return _near_custom_slot(slot, hour, '前')
    return False


def _near_custom_slot(slot, record_hour, marker):
    """泛称记录与自定义槽位：类别带「前/后」字且记录时刻离槽位 90 分钟内。"""
    if marker not in (slot.get('type') or ''):
        return False
    target = to_minutes(slot.get('time'))
    if target is None or record_hour < 0:
        return False
    return abs(record_hour * 60 - target) <= 90


def prediction_patterns(slot):
    """预测状态页用来匹配今日记录的关键词列表。"""
    return list(_PREDICTION_PATTERNS.get(slot.get('key')) or [slot.get('type') or ''])


def cgm_compliance_type(slot):
    """CGM 读数归到槽位后，用哪个达标范围判断。

    口径（用户拍板 2026-11-25）：各槽位用自身类别标准——
    空腹/餐前/晚饭前 → 餐前（premeal，数值与 fasting 完全一致 4.4-7.0/6.1）；
    运动后 → 运动后（4.0-8.0，下限宽松避免运动后正常下降被误报低血糖）；
    睡前 → 睡前（5.0-8.0，夜间安全比餐后区间更有意义）；
    其余 → 餐后 2 小时。返回值必须是 get_glucose_target 能识别的标准词。
    """
    t = slot.get('type') or ''
    if t == '空腹':
        return '空腹'
    if t == '餐前' or t == '晚饭前' or slot.get('key') == 'pre_dinner':
        return '餐前'
    if t == '运动后':
        return '运动后'
    if t == '睡前':
        return '睡前'
    return '餐后2小时'


# ---------- 提示词 ----------

def routine_line(slots):
    """一行作息表：「- 07:15 空腹 | 08:45 运动后 | ...」"""
    return '- ' + ' | '.join(f"{s['time']} {s['type']}" for s in slots)


def time_rules_text(slots):
    """提示词里的「用户没说时间 → 按作息表」规则块。"""
    lines = []
    for slot in slots:
        words = ' / '.join(f'"{w}"' for w in [slot['type']] + list(slot.get('aliases') or []) if w)
        lines.append(f'         - {words} -> {slot["time"]}')
    return '\n'.join(lines + [MEAL_TIME_RULES])
