"""当前用户最近 7 个自然日的健康简报，纯本地统计，不调用 AI。"""
import re
from datetime import date, datetime, timedelta

import branding
import settings
from services.health_service import _expected_doses_for_plan
from user_manager import UserManager
from utils.timezone import today as app_today

_EXERCISE_TYPES = {'跑步', '运动', '走路', '骑行', '游泳', '健身'}


def _day(value):
    return str(value or '')[:10]


def _average(values):
    values = [float(v) for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _rounded(value, digits=1):
    return round(value, digits) if value is not None else None


def _delta(current, previous):
    if current is None or previous is None:
        return None
    return _rounded(current - previous)


def _duration_minutes(raw):
    """兼容 30min、1h 20min、90 分钟、HH:MM:SS 和历史纯数字时长。"""
    if raw is None:
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    text = str(raw).strip().lower()
    if not text:
        return 0
    if re.fullmatch(r'\d+(?::\d+){1,2}', text):
        parts = [int(p) for p in text.split(':')]
        if len(parts) == 3:
            return parts[0] * 60 + parts[1] + int(parts[2] >= 30)
        return parts[0] + int(parts[1] >= 30)
    hours = re.search(r'(\d+(?:\.\d+)?)\s*(?:h|hr|小时)', text)
    minutes = re.search(r'(\d+(?:\.\d+)?)\s*(?:min|m|分钟)', text)
    seconds = re.search(r'(\d+(?:\.\d+)?)\s*(?:s|秒)', text)
    if hours or minutes or seconds:
        total = (float(hours.group(1)) * 60 if hours else 0)
        total += float(minutes.group(1)) if minutes else 0
        total += float(seconds.group(1)) / 60 if seconds else 0
        return max(0, round(total))
    match = re.search(r'\d+', text)
    return int(match.group()) if match else 0


def _category(row):
    """records 行归入一个统计维度，避免体重、血压被算成血糖。"""
    _, record_type, _, _, systolic, _, _, _, weight, _, distance, _, calories, medication = row
    record_type = (record_type or '').strip()
    if systolic and systolic > 0:
        return 'blood_pressure'
    if weight and weight > 0:
        return 'weight'
    if record_type in _EXERCISE_TYPES or (distance and distance > 0):
        return 'exercise'
    if medication:
        return 'medication'
    if calories and calories > 0:
        return 'diet'
    if row[0] and row[0] > 0:
        return 'glucose'
    return 'other'


def _glucose_summary(rows):
    valid = [r for r in rows if r[0] and 1 <= float(r[0]) <= 30]
    manual = [r for r in valid if (r[1] or '').strip() != 'CGM']
    cgm = [r for r in valid if (r[1] or '').strip() == 'CGM']
    compliant = sum(bool(settings.check_glucose_compliance(float(r[0]), r[1] or '')['is_compliant']) for r in manual)
    return {
        'count': len(valid),
        'manual_count': len(manual),
        'cgm_count': len(cgm),
        'average': _rounded(_average([r[0] for r in valid])),
        'compliant_count': compliant,
        'compliance': round(compliant / len(manual) * 100) if manual else None,
    }


def _bp_summary(rows):
    systolic = _average([r[4] for r in rows if r[4]])
    diastolic = _average([r[5] for r in rows if r[5]])
    pulse = _average([r[6] for r in rows if r[6]])
    return {
        'count': len(rows),
        'average_systolic': _rounded(systolic, 0),
        'average_diastolic': _rounded(diastolic, 0),
        'average_pulse': _rounded(pulse, 0),
    }


def _exercise_summary(rows):
    durations = [_duration_minutes(r[11]) for r in rows]
    return {
        'count': len(rows),
        'minutes': sum(durations),
        'distance': _rounded(sum(float(r[10] or 0) for r in rows)),
        'active_days': len({_day(r[2]) for r in rows}),
    }


def _weight_summary(rows):
    ordered = sorted(rows, key=lambda r: str(r[2] or ''))
    latest = ordered[-1] if ordered else None
    return {
        'count': len(rows),
        'latest': _rounded(latest[8]) if latest else None,
        'bmi': _rounded(latest[9]) if latest else None,
        'latest_date': _day(latest[2]) if latest else None,
    }


def _sleep_summary(rows):
    sleeps = [r for r in rows if r[1] is not None]
    average_minutes = _average([r[1] for r in sleeps])
    scores = _average([r[2] for r in sleeps if r[2] is not None])
    return {
        'nights': len(sleeps),
        'average_minutes': _rounded(average_minutes, 0),
        'average_hours': _rounded(average_minutes / 60) if average_minutes is not None else None,
        'average_score': _rounded(scores, 0),
        'short_nights': sum(r[1] < 360 for r in sleeps),
    }


def _attention(completeness, current, previous):
    notes = []
    if completeness['recorded_days'] == 0:
        return ['这 7 天还没有记录，暂时无法判断变化；先从一个常用项目开始记录。']
    if completeness['recorded_days'] < 3:
        notes.append(f"本周只有 {completeness['recorded_days']} 天有记录，趋势仅供参考，建议先补足记录。")

    glucose = current.get('glucose')
    old_glucose = previous.get('glucose')
    if glucose and old_glucose:
        new_rate, old_rate = glucose['compliance'], old_glucose['compliance']
        if new_rate is not None and old_rate is not None and new_rate - old_rate <= -10:
            notes.append(f"血糖达标率较前 7 天下降 {old_rate - new_rate} 个百分点，可回看饮食、运动和用药记录。")
        elif glucose['count'] and new_rate is None:
            notes.append('本周只有 CGM 读数，未计算手工测量的分类型达标率。')

    bp, old_bp = current.get('blood_pressure'), previous.get('blood_pressure')
    if bp and old_bp and bp['average_systolic'] is not None and old_bp['average_systolic'] is not None:
        change = bp['average_systolic'] - old_bp['average_systolic']
        if abs(change) >= 5:
            notes.append(f"平均收缩压较前 7 天{'上升' if change > 0 else '下降'} {abs(change):.0f} mmHg，可继续观察。")

    medication = current.get('medication')
    if medication and medication['expected'] and medication['taken'] < medication['expected']:
        notes.append(f"用药计划应服 {medication['expected']} 次，已标记服用 {medication['taken']} 次；未标记不等于漏服，可补核记录。")

    exercise, old_exercise = current.get('exercise'), previous.get('exercise')
    if exercise and old_exercise and exercise['count'] == 0 and old_exercise['count'] > 0:
        notes.append('本周没有运动记录，上一周有运动；如只是忘记记录，可补录后再看。')

    sleep, old_sleep = current.get('sleep'), previous.get('sleep')
    if sleep and old_sleep and sleep['average_minutes'] is not None and old_sleep['average_minutes'] is not None:
        change = sleep['average_minutes'] - old_sleep['average_minutes']
        if abs(change) >= 30:
            notes.append(f"平均睡眠较前 7 天{'增加' if change > 0 else '减少'} {abs(change) / 60:.1f} 小时。")

    weight, old_weight = current.get('weight'), previous.get('weight')
    if weight and old_weight and weight['latest'] is not None and old_weight['latest'] is not None:
        change = weight['latest'] - old_weight['latest']
        if abs(change) >= 1:
            notes.append(f"最近体重较前 7 天末{'增加' if change > 0 else '下降'} {abs(change):.1f} kg，可结合饮食和运动记录观察。")

    if not notes:
        notes.append('已有记录与前 7 天相比没有触发关注条件；这不代表所有指标都正常。')
    return notes[:5]


def build_weekly_summary(db, user_id, end_date=None):
    """汇总本人本周及前 7 天；空模块列表按历史约定表示全部启用。"""
    if end_date is None:
        end_date = app_today()
    elif isinstance(end_date, str):
        end_date = date.fromisoformat(end_date)
    elif isinstance(end_date, datetime):
        end_date = end_date.date()
    start = end_date - timedelta(days=6)
    previous_start = end_date - timedelta(days=13)
    previous_end = start - timedelta(days=1)
    next_day = end_date + timedelta(days=1)

    user = UserManager().get_user(user_id)
    if not user:
        raise ValueError('用户不存在')
    modules = user.get('enabled_modules') or list(branding.ALL_MODULES)
    enabled = set(modules)

    c = db.cursor()
    c.execute("""
        SELECT value, type, timestamp, is_predicted, systolic_pressure,
               diastolic_pressure, pulse_rate, spo2, weight, bmi,
               distance, duration, calories, medication_name
        FROM records
        WHERE user_id = ? AND timestamp >= ? AND timestamp < ?
        ORDER BY timestamp
    """, (user_id, previous_start.isoformat(), next_day.isoformat()))
    record_rows = [r for r in c.fetchall() if not r[3]]

    c.execute("""
        SELECT mp.id, mp.medication_name, mp.dosage, mp.dose_quantity, mp.dose_unit,
               mp.times_per_day, mp.timing_notes, mp.category, mp.start_date,
               mp.med_type, mp.frequency, mp.frequency_detail, mp.end_date
        FROM medication_plans mp
        WHERE mp.user_id = ? AND mp.is_active = 1
        ORDER BY mp.id
    """, (user_id,))
    raw_plans = c.fetchall()
    # 复用首页的固定位置口径：名称、剂量、单次量、单位、每日次数、备注、类别、
    # 开始日、类型、频率、频率细节、结束日。
    plans = [(p[1], p[2], p[3], p[4], p[5], p[6], p[7], p[8], p[9], p[10], p[11], p[12]) for p in raw_plans]
    plan_ids = [p[0] for p in raw_plans]
    logs = []
    if plan_ids:
        placeholders = ','.join('?' for _ in plan_ids)
        c.execute(f"""
            SELECT plan_id, log_date, taken FROM medication_logs
            WHERE user_id = ? AND log_date >= ? AND log_date <= ?
              AND plan_id IN ({placeholders})
        """, (user_id, previous_start.isoformat(), end_date.isoformat(), *plan_ids))
        logs = c.fetchall()

    c.execute("""
        SELECT date, sleep_minutes, sleep_score FROM garmin_daily_metrics
        WHERE user_id = ? AND date >= ? AND date <= ? ORDER BY date
    """, (user_id, previous_start.isoformat(), end_date.isoformat()))
    sleep_rows = c.fetchall()

    def in_period(row, period_start, period_end):
        return period_start.isoformat() <= _day(row[2]) <= period_end.isoformat()

    def build_period(period_start, period_end):
        rows = [r for r in record_rows if in_period(r, period_start, period_end)]
        grouped = {name: [] for name in ('glucose', 'blood_pressure', 'exercise', 'weight', 'diet', 'medication', 'other')}
        for row in rows:
            grouped[_category(row)].append(row)
        period_logs = [r for r in logs if period_start.isoformat() <= _day(r[1]) <= period_end.isoformat()]
        period_sleep = [r for r in sleep_rows if period_start.isoformat() <= _day(r[0]) <= period_end.isoformat()]

        result = {}
        if 'glucose' in enabled:
            result['glucose'] = _glucose_summary(grouped['glucose'])
        if 'blood_pressure' in enabled:
            result['blood_pressure'] = _bp_summary(grouped['blood_pressure'])
        if 'exercise' in enabled:
            result['exercise'] = _exercise_summary(grouped['exercise'])
        if 'weight' in enabled:
            result['weight'] = _weight_summary(grouped['weight'])
        if 'medication' in enabled:
            expected = sum(_expected_doses_for_plan(p, period_end, 7) for p in plans)
            taken = sum(int(bool(r[2])) for r in period_logs)
            result['medication'] = {
                'plan_count': len(plans),
                'expected': expected,
                'taken': taken,
                'rate': min(100, round(taken / expected * 100)) if expected else None,
            }
        result['sleep'] = _sleep_summary(period_sleep)
        recorded_days = {_day(r[2]) for r in rows if _category(r) in enabled}
        if 'medication' in enabled:
            recorded_days.update(_day(r[1]) for r in period_logs)
        recorded_days.update(_day(r[0]) for r in period_sleep if r[1] is not None)
        return result, recorded_days

    current, current_days = build_period(start, end_date)
    previous, previous_days = build_period(previous_start, previous_end)
    completeness = {
        'recorded_days': len(current_days),
        'total_days': 7,
        'rate': round(len(current_days) / 7 * 100),
        'previous_recorded_days': len(previous_days),
    }
    return {
        'user': {'id': user_id, 'display_name': user.get('display_name') or user.get('name') or '本人'},
        'period': {'start': start.isoformat(), 'end': end_date.isoformat(), 'days': 7},
        'previous_period': {'start': previous_start.isoformat(), 'end': previous_end.isoformat(), 'days': 7},
        'modules': modules,
        'completeness': completeness,
        'sections': current,
        'previous_sections': previous,
        'attention': _attention(completeness, current, previous),
        'disclaimer': '本简报仅整理已有记录，不作诊断；没有记录不代表指标正常。用药或就诊问题请咨询医生。',
    }
