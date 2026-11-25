import contextlib
import datetime
import json
import re
import traceback

import glucose_slots
import settings
from ai_client import AI_AVAILABLE, call_ai
from utils.sql_dialect import date_sql, epoch_sql
from utils.timezone import now as app_now
from utils.timezone import today_str as app_today_str


def link_prediction_to_real_record(db, real_record_id, user_id, record_date, record_type, real_value, record_timestamp=None):
    """
    关联预测记录到真实记录，计算预测误差
    """
    if not settings.is_valid_glucose(real_value):
        print(f"WARNING: Invalid glucose value {real_value}, skipping prediction link")
        return None

    # CGM 是连续监测设备回传的数据，不是用户手动实测——不能让预测认领它，
    # 否则预测准确率统计会被 CGM 污染（曾出现预测关联到 CGM 记录的错配）
    if record_type and 'CGM' in record_type:
        return None

    try:
        c = db.cursor()
        record_hour = None
        if record_timestamp:
            try:
                if ' ' in record_timestamp:
                    time_part = record_timestamp.split(' ')[1]
                    record_hour = int(time_part.split(':')[0])
            except (ValueError, IndexError):
                pass

        if '空腹' in record_type and '血压' not in record_type:
            type_condition = "type IN ('空腹', '早空腹') OR (type LIKE '%空腹%' AND type NOT LIKE '%血压%')"
        elif '餐后1小时' in record_type:
            type_condition = "type LIKE '%餐后1小时%'"
        elif '早餐后' in record_type:
            type_condition = "type LIKE '%早餐后%'"
        elif '午餐后' in record_type:
            type_condition = "type LIKE '%午餐后%'"
        elif '晚餐后' in record_type:
            type_condition = "type LIKE '%晚餐后%'"
        elif '餐后2小时' in record_type or '餐后' in record_type:
            if record_hour is not None:
                if 10 <= record_hour < 13:
                    type_condition = "(type LIKE '%早餐后%' OR (type LIKE '%餐后%' AND type NOT LIKE '%午餐%' AND type NOT LIKE '%晚餐%' AND type NOT LIKE '%1小时%'))"
                elif 13 <= record_hour < 17:
                    type_condition = "(type LIKE '%午餐后%' OR type = '餐后2小时')"
                elif 17 <= record_hour < 23:
                    type_condition = "(type LIKE '%晚餐后%')"
                else:
                    type_condition = "type LIKE '%餐后%' AND type NOT LIKE '%1小时%'"
            else:
                type_condition = "type LIKE '%餐后%' AND type NOT LIKE '%1小时%'"
        elif '餐前' in record_type:
            type_condition = "type LIKE '%餐前%'"
        elif '睡前' in record_type:
            type_condition = "type LIKE '%睡前%'"
        else:
            type_condition = "type LIKE ? AND type NOT LIKE '%血压%'"

        if record_timestamp:
            try:
                c.execute("""
                    SELECT id, value, timestamp FROM records
                    WHERE user_id = ? AND {} = ? AND ({})
                    AND is_predicted = 1 AND verified_by_real_id IS NULL AND value > 0 AND systolic_pressure IS NULL
                    ORDER BY ABS({} - {})
                """.format(date_sql('timestamp'), type_condition, epoch_sql('timestamp'), epoch_sql('?')),
                    (user_id, record_date) + (f'%{record_type}%', record_timestamp) if '?' in type_condition
                    else (user_id, record_date, record_timestamp))
            except Exception:
                return None
        else:
            try:
                c.execute(f"""
                    SELECT id, value FROM records
                    WHERE user_id = ? AND {date_sql('timestamp')} = ? AND ({type_condition})
                    AND is_predicted = 1 AND verified_by_real_id IS NULL AND value > 0 AND systolic_pressure IS NULL
                    ORDER BY timestamp ASC
                """, (user_id, record_date, f'%{record_type}%') if '?' in type_condition
                    else (user_id, record_date))
            except Exception:
                return None
        # 同一槽位可能堆了多条预测（历史遗留），一条实测要全部认领，
        # 否则没被认领的预测仍会和实测并排显示成重复
        predictions = c.fetchall()
        if not predictions:
            return None
        first_pred = predictions[0]
        for pred in predictions:
            pred_id = pred[0]
            pred_value = pred[1]
            error = real_value - pred_value
            c.execute("""
                UPDATE records SET verified_by_real_id = ?, prediction_error = ?
                WHERE id = ?
            """, (real_record_id, error, pred_id))
        return {'predicted_value': first_pred[1], 'error': real_value - first_pred[1]}
    except Exception as e:
        print(f"ERROR in link_prediction_to_real_record: {e}")
        return None


def glucose_module_enabled(c, user_id):
    """判断该用户是否开启了血糖模块。

    ``enabled_modules`` 为空表示「全部启用」（历史兼容），此时返回 True。
    血糖预测只服务于血糖模块——非血糖用户既没有血糖数据，也不该在时间线上
    凭空出现一条 AI 编出来的血糖值。

    只有在**能确认**配置里明确不含 glucose 时才返回 False；读不到、格式不认识
    一律放行，避免因为一处配置异常把真正的血糖用户也挡住。
    """
    try:
        c.execute('SELECT enabled_modules FROM user_profiles WHERE user_id = ?', (user_id,))
        row = c.fetchone()
    except Exception:
        # 表/字段不存在时按「全部启用」处理，保持旧行为
        return True
    if not row:
        return True
    raw = row[0]
    if not raw:
        return True
    try:
        modules = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return True
    if not isinstance(modules, (list, tuple)):
        return True
    if not modules:
        return True
    return 'glucose' in modules


def predict_morning_fpg(db, user_id=1, slots=None):
    """
    自动预测当天早晨空腹血糖 (FPG)
    基于前一天综合数据：血糖波动、饮食热量、能量平衡、近期趋势、用药情况

    调用方必须先确认血糖模块已开启（用 :func:`glucose_module_enabled`）。
    所有真实入口（首页后台任务、/trigger_prediction、backfill）都已校验；
    这里不再重复查库，避免和调用方的查询混在一起。

    ``slots`` 是用户的作息表（调用方解析好传入）；不传 = 默认 6 个，空腹预测落在 07:15。
    明确传入的作息表没有空腹槽位时不预测，不能拿其他槽位的时间冒充空腹时间。
    这里不自己查库：测试用 fetchone.side_effect 精确序列驱动，多一条查询就错位。
    """
    if not AI_AVAILABLE:
        return None
    if slots is not None:
        fpg_slot = glucose_slots.fasting_slot(slots)
        if (not fpg_slot or not fpg_slot.get('predict', True)
                or (fpg_slot.get('type') != '空腹' and fpg_slot.get('key') != 'fasting')):
            return None
        fpg_time = fpg_slot.get('time') or '07:15'
    else:
        fpg_time = glucose_slots.fasting_time(None)
    try:
        now = app_now()
        today_str = now.strftime('%Y-%m-%d')
        c = db.cursor()

        # 1. 检查今天是否已有预测
        c.execute("""
            SELECT id FROM records
            WHERE user_id = ? AND DATE(timestamp) = ?
            AND (type IN ('空腹', '早空腹') OR (type LIKE '%空腹%' AND type NOT LIKE '%血压%'))
            AND is_predicted = 1 AND value > 0
        """, (user_id, today_str,))
        if c.fetchone():
            return

        yesterday = now - datetime.timedelta(days=1)
        yesterday_str = yesterday.strftime('%Y-%m-%d')

        # 2. 昨日血糖数据
        c.execute("""SELECT value, type, timestamp FROM records
            WHERE user_id = ? AND DATE(timestamp) = ? AND value > 0
            AND is_predicted = 0 AND systolic_pressure IS NULL
            ORDER BY timestamp ASC""", (user_id, yesterday_str,))
        yesterday_glucose = c.fetchall()

        # 3. 昨日饮食热量
        c.execute("""SELECT type, calories, timestamp, carbs_grams, gi_value FROM records
            WHERE user_id = ? AND DATE(timestamp) = ? AND calories > 0""", (user_id, yesterday_str,))
        yesterday_calories = c.fetchall()

        cal_in = sum(row[1] for row in yesterday_calories if row[0] not in ['跑步', '运动', '走路', '骑行', '游泳', '健身'])
        cal_out_exercise = sum(row[1] for row in yesterday_calories if row[0] in ['跑步', '运动', '走路', '骑行', '游泳', '健身'])

        user_config = settings.load_config(user_id)
        default_meals = user_config.get('default_meals', {})

        has_breakfast = has_lunch = has_dinner = False
        total_carbs = 0.0
        gi_values = []

        for row in yesterday_calories:
            record_type = row[0] or ''
            timestamp = row[2] or ''
            if row[3] is not None:
                with contextlib.suppress(ValueError, TypeError):
                    total_carbs += float(row[3])
            if row[4] is not None:
                gi_values.append(row[4])
            hour = int(timestamp.split(' ')[1].split(':')[0]) if timestamp and ' ' in timestamp else 0
            if '早餐' in record_type or (6 <= hour < 10):
                has_breakfast = True
            elif '午餐' in record_type or (11 <= hour < 14):
                has_lunch = True
            elif '晚餐' in record_type or (17 <= hour < 21):
                has_dinner = True

        meal_flags = {'breakfast': has_breakfast, 'lunch': has_lunch, 'dinner': has_dinner}
        default_cal = 0
        for meal, config in default_meals.items():
            if not meal_flags.get(meal, False) and config.get('enabled', True):
                default_cal += config.get('calories', 300 if meal == 'breakfast' else 500)
                with contextlib.suppress(ValueError, TypeError):
                    total_carbs += float(config.get('carbs_grams', 45 if meal == 'breakfast' else 75))
                if config.get('gi_value'):
                    gi_values.append(config.get('gi_value'))
        cal_in += default_cal

        avg_gi = sum(gi_values) / len(gi_values) if gi_values else None
        user_bmr = settings.calculate_bmr(user_id)
        net_calories = cal_in - (user_bmr + cal_out_exercise)

        # 4. 近7天空腹血糖趋势（排除血压）
        seven_days_ago = (now - datetime.timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S')
        c.execute("""SELECT value, timestamp FROM records
            WHERE user_id = ? AND (type IN ('空腹', '早空腹') OR (type LIKE '%空腹%' AND type NOT LIKE '%血压%'))
            AND value > 0 AND is_predicted = 0 AND systolic_pressure IS NULL
            AND timestamp > ?
            ORDER BY timestamp DESC""", (user_id, seven_days_ago))
        recent_fpg = c.fetchall()

        # 5. 历史预测反馈
        fourteen_days_ago = (now - datetime.timedelta(days=14)).strftime('%Y-%m-%d %H:%M:%S')
        c.execute("""
            SELECT p.value AS predicted, r.value AS actual, p.prediction_error, r.timestamp AS actual_time
            FROM records p JOIN records r ON p.verified_by_real_id = r.id
            WHERE p.user_id = ? AND p.is_predicted = 1 AND p.prediction_error IS NOT NULL
            AND p.type LIKE '%空腹%' AND p.type NOT LIKE '%血压%'
            AND r.timestamp > ?
            ORDER BY r.timestamp DESC""", (user_id, fourteen_days_ago))
        prediction_history = c.fetchall()

        # 6. 当前用药
        c.execute("""SELECT medication_name, dosage, dose_quantity, dose_unit, times_per_day, timing_notes
            FROM medication_plans WHERE user_id = ? AND is_active = 1""", (user_id,))
        medications = c.fetchall()

        # === 构建详细 prompt ===
        # 昨日血糖
        if yesterday_glucose:
            glucose_values = [row[0] for row in yesterday_glucose]
            evening_glucose = glucose_values[-1]
            glucose_summary = f"""前一天血糖数据（{yesterday_str}）：
- 测量次数: {len(yesterday_glucose)}
- 最高值: {max(glucose_values)} mmol/L，最低值: {min(glucose_values)} mmol/L
- 波动幅度: {max(glucose_values) - min(glucose_values):.1f} mmol/L
- 晚间最后一次: {evening_glucose} mmol/L ({yesterday_glucose[-1][1]})
- 详细: {', '.join([f'{r[0]} mmol/L ({r[1]})' for r in yesterday_glucose])}"""
        else:
            glucose_summary = "前一天无血糖记录"

        # 近期 FPG 趋势
        if recent_fpg:
            fpg_values = [row[0] for row in recent_fpg]
            avg_fpg = sum(fpg_values) / len(fpg_values)
            recent_trend = "上升" if fpg_values[0] > fpg_values[-1] else "下降" if fpg_values[0] < fpg_values[-1] else "稳定"
            fpg_trend_summary = f"""近7天空腹血糖趋势：
- 平均值: {avg_fpg:.1f} mmol/L，最近一次: {fpg_values[0]:.1f} mmol/L
- 趋势: {recent_trend}
- 历史: {', '.join([f'{v:.1f}' for v in fpg_values])}"""
        else:
            fpg_trend_summary = "近期无空腹血糖记录"

        # 能量平衡
        energy_summary = f"""前一天能量平衡（{yesterday_str}）：
- 饮食摄入: {cal_in} kcal{f' (含默认补足 {default_cal} kcal)' if default_cal > 0 else ''}
- 运动消耗: {cal_out_exercise} kcal，基础代谢: {user_bmr} kcal
- 净能量: {net_calories:+d} kcal ({'能量盈余' if net_calories > 0 else '能量缺口'})"""

        # 营养
        if total_carbs > 0 or gi_values:
            avg_gi_str = f'{avg_gi:.0f}' if avg_gi else '未知'
            nutrition_summary = f"前一天营养：总碳水 {total_carbs:.0f}g，平均GI {avg_gi_str}"
        else:
            nutrition_summary = ""

        # 预测反馈
        prediction_feedback = ""
        if prediction_history:
            errors = [r[2] for r in prediction_history]
            avg_error = sum(errors) / len(errors)
            avg_abs_error = sum(abs(e) for e in errors) / len(errors)
            bias_direction = "偏高" if avg_error > 0.2 else ("偏低" if avg_error < -0.2 else "无明显偏差")
            pairs = '\n'.join([f"  - {r[3].split(' ')[0]}: 预测 {r[0]:.1f} → 实际 {r[1]:.1f}（误差 {r[2]:+.1f}）" for r in prediction_history[:7]])
            prediction_feedback = f"""历史预测反馈（近14天，{len(prediction_history)}次）：
- 平均绝对误差: {avg_abs_error:.2f} mmol/L，系统性偏差: {bias_direction}（{avg_error:+.2f}）
{pairs}
⚠️ 请根据上述偏差校准预测。"""

        # 用药
        if medications:
            med_lines = []
            for med in medications:
                line = f"- {med[0]}"
                if med[1]:
                    line += f" {med[1]}"
                line += f"，{med[4]}次/天"
                if med[5]:
                    line += f"，{med[5]}"
                med_lines.append(line)
            med_summary = "当前用药：\n" + '\n'.join(med_lines)
        else:
            med_summary = "当前无用药"

        user_profile = settings.get_ai_system_prompt(user_id)

        prompt = f"""你是一个专业的糖尿病健康管理顾问。基于用户前一天的综合数据，预测今天早晨的空腹血糖值。

{user_profile}

{glucose_summary}

{fpg_trend_summary}

{energy_summary}

{nutrition_summary}

{prediction_feedback}

{med_summary}

预测任务：预测今天（{today_str}）早晨 {fpg_time} 的空腹血糖值（合理范围 3.5-10.0 mmol/L）。

请返回JSON（不要包含 markdown 格式）：
{{"predicted_value": float, "reasoning": "string (1-2句话)"}}"""

        raw_text = call_ai(prompt)
        match = re.search(r'\{[\s\S]*\}', raw_text)
        if not match:
            return

        result = json.loads(match.group(0))
        pred_v = result.get('predicted_value')
        if not settings.is_valid_prediction(pred_v, 'fasting'):
            return

        c.execute("DELETE FROM records WHERE user_id = ? AND DATE(timestamp) = ? AND (type IN ('空腹', '早空腹') OR (type LIKE '%空腹%' AND type NOT LIKE '%血压%')) AND is_predicted = 1", (user_id, today_str))
        c.execute("INSERT INTO records (user_id, value, unit, type, notes, timestamp, calories, diet_analysis, is_predicted) VALUES (?, ?, 'mmol/L', '空腹', ?, ?, 0, '', 1)",
                  (user_id, pred_v, f"AI预测: {result.get('reasoning')}", f"{today_str} {fpg_time}:00"))
        db.commit()
        print(f"✓ FPG 预测: {pred_v} mmol/L ({today_str})")

    except Exception as e:
        print(f"ERROR in predict_morning_fpg: {e}")
        traceback.print_exc()


def predict_post_exercise_glucose(db, user_id=1, target_date=None, force_update=False, slots=None):
    """运动后血糖预测。调用方必须先确认血糖模块已开启。

    ``slots`` 是用户的作息表；不传 = 默认 6 个。作息表没有运动后槽位时不预测。
    """
    if not AI_AVAILABLE:
        return None
    if target_date is None:
        target_date = app_today_str()
    exercise_slot = glucose_slots.exercise_slot(slots or glucose_slots.default_slots())
    if exercise_slot is None or not exercise_slot.get('predict', True):
        return None
    exercise_time = exercise_slot['time']
    try:
        c = db.cursor()
        c.execute("SELECT id, is_predicted FROM records WHERE user_id = ? AND DATE(timestamp) = ? AND type = '运动后' AND value > 0", (user_id, target_date))
        existing = c.fetchone()
        if existing and (not existing[1] or not force_update):
            return None

        c.execute("SELECT value FROM records WHERE user_id = ? AND DATE(timestamp) = ? AND (type IN ('空腹', '早空腹') OR (type LIKE '%空腹%' AND type NOT LIKE '%血压%')) AND is_predicted = 0 AND value > 0 AND systolic_pressure IS NULL LIMIT 1", (user_id, target_date))
        fpg = c.fetchone()
        if not fpg:
            return None

        c.execute("SELECT distance, duration, heart_rate, calories, timestamp FROM records WHERE user_id = ? AND DATE(timestamp) = ? AND (type IN ('跑步', '运动') OR distance > 0) ORDER BY timestamp DESC LIMIT 1", (user_id, target_date))
        ex = c.fetchone()
        if not ex:
            return None

        prompt = f"""预测运动后血糖。日期: {target_date}。空腹血糖: {fpg[0]} mmol/L。
运动数据: 距离 {ex[0]}km, 时长 {ex[1]}, 心率 {ex[2]}bpm, 消耗 {ex[3]}kcal。
返回JSON：{{"predicted_value": float, "reasoning": "string"}}"""

        raw_text = call_ai(prompt)
        match = re.search(r'\{[\s\S]*\}', raw_text)
        if match:
            result = json.loads(match.group(0))
            pred_v = result.get('predicted_value')
            if settings.is_valid_prediction(pred_v, 'post_exercise'):
                # 先删该日全部旧预测再插入：历史版本可能堆过多条同槽预测，
                # 只 UPDATE 第一条的话其余永远晾在库里重复显示
                c.execute("DELETE FROM records WHERE user_id = ? AND DATE(timestamp) = ? AND type = '运动后' AND is_predicted = 1", (user_id, target_date))
                c.execute("INSERT INTO records (user_id, value, unit, type, notes, timestamp, is_predicted) VALUES (?, ?, 'mmol/L', '运动后', ?, ?, 1)", (user_id, pred_v, f"AI预测: {result.get('reasoning')}", f"{target_date} {exercise_time}:00"))
                db.commit()
                return pred_v
    except Exception as e:
        traceback.print_exc()
        if '429' in str(e):
            raise e
    return None


def backfill_post_exercise_predictions(db, user_id=1, days=30, slots=None):
    """批量回溯补全过去 N 天的运动后血糖预测（``slots`` 为用户作息表，不传 = 默认）"""
    results = {'success': 0, 'skipped': 0, 'error': 0}
    try:
        # 血糖模块没开就不要回溯——否则会给非血糖用户补出一堆假血糖
        if not glucose_module_enabled(db.cursor(), user_id):
            results['skipped'] = days
            return results
        now = app_now()
        for i in range(days):
            target_date = (now - datetime.timedelta(days=i)).strftime('%Y-%m-%d')
            try:
                pred = predict_post_exercise_glucose(db, user_id, target_date=target_date, slots=slots)
                if pred:
                    results['success'] += 1
                else:
                    results['skipped'] += 1
            except Exception as e:
                print(f"Backfill error for {target_date}: {e}")
                results['error'] += 1
        return results
    except Exception:
        traceback.print_exc()
        return results


SLOT_HISTORY_DAYS = 30

# 通用「餐后」记录（历史数据里常只写“餐后2小时”）按小时归到具体餐次
_SLOT_HOUR_WINDOWS = {
    '早餐后2小时': (8, 12),
    '午餐后2小时': (12, 17),
    '晚餐后2小时': (18, 21),
}


def _slot_for_hour(timestamp):
    """把通用餐后记录按测量时间归到早/午/晚餐槽位，无法判断时返回 None。"""
    try:
        hour = int(str(timestamp).split(' ')[1].split(':')[0])
    except (IndexError, ValueError):
        return None
    for slot, (lo, hi) in _SLOT_HOUR_WINDOWS.items():
        if lo <= hour < hi:
            return slot
    return None


def summarize_slot_history(cursor, user_id, target_date, slot_types, days=SLOT_HISTORY_DAYS):
    """统计各时间槽在近 N 天的个人实测分布，用于校准 AI 预测。

    返回 {type: {'n', 'avg', 'min', 'max', 'last'}}，无样本的时间槽不出现。
    只统计实测值（is_predicted = 0），避免预测值反过来强化自己。
    除精确匹配时间槽外，也收纳只写了「餐后2小时」的历史记录（按小时归餐次），
    否则模型会漏掉用户真实出现过的餐后高峰。
    """
    if not slot_types:
        return {}
    try:
        since = (datetime.datetime.strptime(target_date, '%Y-%m-%d')
                 - datetime.timedelta(days=days)).strftime('%Y-%m-%d')
    except (TypeError, ValueError):
        return {}

    placeholders = ','.join('?' * len(slot_types))
    cursor.execute(
        "SELECT type, value, timestamp FROM records "
        "WHERE user_id = ? AND value > 0 AND is_predicted = 0 "
        f"AND (type IN ({placeholders}) OR type LIKE '%餐后%') "
        "AND DATE(timestamp) >= ? AND DATE(timestamp) < ? "
        "ORDER BY timestamp ASC",
        [user_id] + list(slot_types) + [since, target_date])

    buckets = {slot_type: [] for slot_type in slot_types}
    for rtype, value, timestamp in cursor.fetchall() or []:
        if rtype in buckets:
            slot = rtype
        elif rtype in ('餐后', '餐后2小时'):
            slot = _slot_for_hour(timestamp)
        else:
            slot = None
        if slot in buckets:
            buckets[slot].append(value)

    summary = {}
    for slot_type, values in buckets.items():
        if not values:
            continue
        summary[slot_type] = {
            'n': len(values),
            'avg': round(sum(values) / len(values), 1),
            'min': round(min(values), 1),
            'max': round(max(values), 1),
            'last': round(values[-1], 1),
        }
    return summary


def predict_remaining_glucose_slots(db, user_id=1, target_date=None, force_update=False, slots=None):
    """预测今日剩余时间点血糖。调用方必须先确认血糖模块已开启。

    ``slots`` 是用户的作息表；不传 = 默认 6 个。
    """
    if not AI_AVAILABLE:
        return []
    if target_date is None:
        target_date = app_today_str()
    try:
        c = db.cursor()
        # 查找今日已有实测数据
        c.execute("""SELECT value, type, timestamp FROM records
            WHERE user_id = ? AND DATE(timestamp) = ? AND value > 0
            AND is_predicted = 0 AND systolic_pressure IS NULL
            ORDER BY timestamp ASC""", (user_id, target_date))
        measured = c.fetchall()
        if not measured:
            return 'no_measured'

        # 定义所有时间槽：用户作息表里参与预测的槽位（空腹/运动后由各自的预测函数处理）
        all_slots = glucose_slots.prediction_slots(slots or glucose_slots.default_slots())

        # 找出缺失的槽位（只看实测记录，已有预测的可以覆盖）
        c.execute("""SELECT type FROM records
            WHERE user_id = ? AND DATE(timestamp) = ? AND value > 0
            AND is_predicted = 0 AND systolic_pressure IS NULL""",
            (user_id, target_date))
        measured_types = {row[0] for row in c.fetchall()}

        missing_slots = []
        for slot in all_slots:
            if not force_update and slot['type'] in measured_types:
                continue
            missing_slots.append(slot)

        if not missing_slots:
            return 'all_measured'

        # 非强制更新时，若缺失槽位均已被旧预测占位，则无需重复生成
        if not force_update:
            slot_types = [s['type'] for s in missing_slots]
            placeholders = ','.join('?' * len(slot_types))
            c.execute(
                "SELECT COUNT(DISTINCT type) FROM records "
                "WHERE user_id = ? AND DATE(timestamp) = ? AND value > 0 "
                f"AND is_predicted = 1 AND type IN ({placeholders})",
                [user_id, target_date] + slot_types)
            if c.fetchone()[0] == len(slot_types):
                return 'all_predicted'

        # 个人历史分布：让模型锚定本人实测区间，而不是向人群均值回归
        slot_history = summarize_slot_history(
            c, user_id, target_date, [s['type'] for s in missing_slots])

        measured_str = ', '.join([f"{r[0]} mmol/L ({r[1]})" for r in measured])
        missing_str = ', '.join([s['type'] for s in missing_slots])

        history_lines = []
        for slot in missing_slots:
            h = slot_history.get(slot['type'])
            if not h:
                continue
            history_lines.append(
                f"- {slot['type']}: 近{SLOT_HISTORY_DAYS}天实测 {h['n']} 次，"
                f"均值 {h['avg']}，区间 {h['min']}-{h['max']}，最近一次 {h['last']}")
        history_str = '\n'.join(history_lines) if history_lines else '- 暂无同时间点历史实测'

        prompt = f"""基于今日已测数据 + 个人历史分布预测剩余时间点的血糖值。
日期: {target_date}
已测数据: {measured_str}
个人历史（同一时间点，仅实测值）:
{history_str}
需预测: {missing_str}

要求：
1. 以上述个人历史区间为主要依据，不要向人群均值回归。
2. 若某时间点的个人历史峰值明显高于均值（例如餐后曾冲到 11 以上），预测值应偏向该点的历史高位，而不是均值。
3. 若某时间点没有个人历史，按该时点的一般规律估算（餐后2小时较餐前升高约 2.0-2.5，睡前较晚餐后2小时回落 0.5-0.8），不要用今日偏低值简单外推。
4. 再结合今日已测数据的走势、今日饮食与运动情况做修正。

返回JSON数组（不要 markdown）：
[{{"type": "时间点类型", "value": float, "reasoning": "string"}}]"""

        raw_text = call_ai(prompt)
        match = re.search(r'\[[\s\S]*\]', raw_text)
        if not match:
            return []

        predictions = json.loads(match.group(0))
        results = []
        for pred in predictions:
            pred_type = pred.get('type', '')
            pred_value = pred.get('value')
            if not pred_value or pred_value < 2.0 or pred_value > 30.0:
                continue

            # 找对应时间
            slot_time = None
            for slot in missing_slots:
                if slot['type'] == pred_type:
                    slot_time = slot['time']
                    break
            if not slot_time:
                continue

            if not force_update:
                c.execute("SELECT id FROM records WHERE user_id = ? AND DATE(timestamp) = ? AND type = ? AND is_predicted = 1",
                          (user_id, target_date, pred_type))
                if c.fetchone():
                    continue

            c.execute("DELETE FROM records WHERE user_id = ? AND DATE(timestamp) = ? AND type = ? AND is_predicted = 1",
                      (user_id, target_date, pred_type))
            c.execute("INSERT INTO records (user_id, value, unit, type, notes, timestamp, is_predicted) VALUES (?, ?, 'mmol/L', ?, ?, ?, 1)",
                      (user_id, pred_value, pred_type, f"AI预测: {pred.get('reasoning', '')}", f"{target_date} {slot_time}"))
            results.append(pred)

        if results:
            db.commit()
        return results
    except Exception:
        traceback.print_exc()
    return []


def check_daily_data_complete(db, user_id=1, target_date=None):
    if target_date is None:
        target_date = app_today_str()
    try:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM records WHERE user_id = ? AND DATE(timestamp) = ? AND value > 0 AND type NOT IN ('跑步', '运动') AND type NOT LIKE '%血压%' AND systolic_pressure IS NULL", (user_id, target_date))
        has_g = c.fetchone()[0] > 0
        c.execute("SELECT COUNT(*) FROM records WHERE user_id = ? AND DATE(timestamp) = ? AND systolic_pressure > 0", (user_id, target_date))
        has_bp = c.fetchone()[0] > 0
        c.execute("SELECT COUNT(*) FROM records WHERE user_id = ? AND DATE(timestamp) = ? AND (type IN ('跑步', '运动') OR distance > 0)", (user_id, target_date))
        has_ex = c.fetchone()[0] > 0
        return {'complete': has_g and has_bp and has_ex, 'has_glucose': has_g, 'has_blood_pressure': has_bp, 'has_exercise': has_ex}
    except Exception:
        return {'complete': False, 'has_glucose': False, 'has_blood_pressure': False, 'has_exercise': False}
