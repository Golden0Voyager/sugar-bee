import datetime
import json
import re

import glucose_slots
import settings
from services.health_service import compact_med_summary, parse_recommendations_from_report
from settings import BODY_COMP_CORE, BODY_COMP_FIELDS
from user_manager import UserManager
from utils.timezone import now as app_now


def get_dashboard_stats(db, user_id, slots=None):
    """获取仪表盘所需的所有统计数据"""
    c = db.cursor()
    today = app_now()
    seven_days_ago = (today - datetime.timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S')
    today_str = today.strftime('%Y-%m-%d')
    today_start = today_str + ' 00:00:00'
    today_end = today_str + ' 23:59:59'
    weekday_name = today.strftime('%A')
    day_of_month = today.day

    # 血糖模块未启用的用户跳过血糖专项统计（前端也不渲染这些卡片，避免白查）
    glucose_on = UserManager().is_module_enabled(user_id, 'glucose')

    # === 1. 基础统计 ===
    c.execute("SELECT COUNT(*) FROM records WHERE user_id = ?", (user_id,))
    total_records = c.fetchone()[0]

    # === 2. 血糖统计（7天） ===
    glucose_stats = (None, None, None, None)
    max_glucose_detail = {'timestamp': '', 'type': ''}
    min_glucose_detail = {'timestamp': '', 'type': ''}
    if glucose_on:
        c.execute("""
            SELECT
                AVG(CASE WHEN (type LIKE '%空腹%' AND type NOT LIKE '%血压%') THEN value END) as avg_fasting,
                AVG(CASE WHEN type LIKE '%餐后2小时%' THEN value END) as avg_post2h,
                MAX(value) as max_glucose,
                MIN(value) as min_glucose
            FROM records
            WHERE user_id = ? AND value > 0 AND is_predicted = 0
            AND systolic_pressure IS NULL AND timestamp > ?
        """, (user_id, seven_days_ago))
        glucose_stats = c.fetchone()

        if glucose_stats[2]:
            c.execute("""SELECT timestamp, type FROM records
                WHERE user_id = ? AND value = ? AND value > 0 AND is_predicted = 0
                AND systolic_pressure IS NULL AND timestamp > ?
                ORDER BY timestamp DESC LIMIT 1""",
                (user_id, glucose_stats[2], seven_days_ago))
            row = c.fetchone()
            if row:
                max_glucose_detail = {'timestamp': row[0], 'type': row[1]}
        if glucose_stats[3]:
            c.execute("""SELECT timestamp, type FROM records
                WHERE user_id = ? AND value = ? AND value > 0 AND is_predicted = 0
                AND systolic_pressure IS NULL AND timestamp > ?
                ORDER BY timestamp ASC LIMIT 1""",
                (user_id, glucose_stats[3], seven_days_ago))
            row = c.fetchone()
            if row:
                min_glucose_detail = {'timestamp': row[0], 'type': row[1]}

    # === 3. 运动统计（7天） ===
    # 运动类型口径与 timeline_service / prediction_service 一致（6 类），
    # 只算 跑步/运动 会把健身（力量训练）等室内运动整类漏掉
    _exercise_types = "('跑步', '运动', '走路', '骑行', '游泳', '健身')"
    c.execute(f"""
        SELECT
            SUM(distance) as total_distance,
            SUM(CASE WHEN type IN {_exercise_types} AND calories > 0 THEN calories END) as total_cal,
            AVG(CASE WHEN heart_rate IS NOT NULL AND (type = '跑步' OR type = '运动') THEN heart_rate END) as avg_hr,
            COUNT(DISTINCT DATE(timestamp)) as exercise_count
        FROM records
        WHERE user_id = ? AND timestamp > ?
        AND (distance > 0 OR type IN {_exercise_types})
    """, (user_id, seven_days_ago))
    exercise_stats = c.fetchone()

    # VO2max
    c.execute("""SELECT vo2max, timestamp FROM records
        WHERE user_id = ? AND vo2max IS NOT NULL AND vo2max > 0
        ORDER BY timestamp DESC LIMIT 1""", (user_id,))
    vo2max_row = c.fetchone()
    latest_vo2max = vo2max_row[0] if vo2max_row else None
    latest_vo2max_date = vo2max_row[1] if vo2max_row else None
    prev_vo2max = None
    if vo2max_row:
        c.execute("""SELECT vo2max FROM records
            WHERE user_id = ? AND vo2max IS NOT NULL AND vo2max > 0
            AND timestamp < ? ORDER BY timestamp DESC LIMIT 1""", (user_id, vo2max_row[1]))
        pv = c.fetchone()
        if pv:
            prev_vo2max = pv[0]

    # === 4. 血压统计（7天） ===
    c.execute("""
        SELECT
            AVG(systolic_pressure) as avg_sys,
            AVG(diastolic_pressure) as avg_dia,
            COUNT(*) as bp_count,
            MAX(systolic_pressure) as max_sys,
            MAX(diastolic_pressure) as max_dia,
            MIN(systolic_pressure) as min_sys,
            MIN(diastolic_pressure) as min_dia
        FROM records
        WHERE user_id = ? AND systolic_pressure IS NOT NULL
        AND systolic_pressure > 0 AND diastolic_pressure > 0
        AND timestamp > ?
    """, (user_id, seven_days_ago))
    bp_stats = c.fetchone()

    bp_max_date = bp_min_date = '-'
    bp_max_timestamp = ''
    bp_min_timestamp = ''
    if bp_stats[3]:
        c.execute("SELECT timestamp FROM records WHERE user_id = ? AND systolic_pressure = ? AND timestamp > ? AND systolic_pressure IS NOT NULL LIMIT 1",
                  (user_id, bp_stats[3], seven_days_ago))
        row = c.fetchone()
        if row:
            bp_max_timestamp = row[0]
            bp_max_date = row[0][:10]
    if bp_stats[5]:
        c.execute("SELECT timestamp FROM records WHERE user_id = ? AND systolic_pressure = ? AND timestamp > ? AND systolic_pressure IS NOT NULL LIMIT 1",
                  (user_id, bp_stats[5], seven_days_ago))
        row = c.fetchone()
        if row:
            bp_min_timestamp = row[0]
            bp_min_date = row[0][:10]

    # === 5. 体重/BMI ===
    c.execute("""
        SELECT weight, bmi, timestamp FROM records
        WHERE user_id = ? AND weight IS NOT NULL AND weight > 0
        ORDER BY timestamp DESC LIMIT 1
    """, (user_id,))
    latest_weight_row = c.fetchone()
    latest_weight = latest_weight_row[0] if latest_weight_row else None
    latest_bmi_raw = latest_weight_row[1] if latest_weight_row else None
    latest_weight_date = latest_weight_row[2] if latest_weight_row else None

    c.execute("""
        SELECT AVG(weight) FROM records
        WHERE user_id = ? AND weight IS NOT NULL AND weight > 0 AND timestamp > ?
    """, (user_id, seven_days_ago))
    avg_weight_7d = c.fetchone()[0]

    # 7天体重变化
    weight_change_cutoff = seven_days_ago
    weight_change_default = None
    if latest_weight:
        c.execute("""SELECT weight FROM records WHERE user_id = ? AND weight IS NOT NULL AND weight > 0
            AND timestamp <= ? ORDER BY timestamp DESC LIMIT 1""", (user_id, weight_change_cutoff))
        old_weight_row = c.fetchone()
        if old_weight_row:
            weight_change_default = round(latest_weight - old_weight_row[0], 1)

    user_config = UserManager().get_user_config(user_id)
    latest_bmi = settings.calculate_bmi(latest_weight, user_config.get('height')) if latest_weight else (round(latest_bmi_raw, 1) if latest_bmi_raw else None)
    bmi_category = settings.get_bmi_category(latest_bmi)

    # === 5b. 体成分统计(逐字段取最新) ===
    # 一次按时间倒序扫描:每个字段取第一个非空值,较新的不完整记录不得抹掉更早的值。
    # 用 db.execute 而不是共享的 cursor c:get_dashboard_stats 被大量测试用精确的
    # fetchone/fetchall side_effect 序列驱动,走 c 多一次 fetchall 会把序列整体错位。
    # db.execute 在 SQLite 与 PostgreSQL 两个连接包装器上都可用,返回的游标自带 fetchall。
    bc_fields = BODY_COMP_FIELDS
    bc_select = ", ".join(bc_fields)
    bc_where = " OR ".join(f"{f} IS NOT NULL" for f in bc_fields)
    body_comp_rows = db.execute(f"""
        SELECT timestamp, {bc_select} FROM records
        WHERE user_id = ? AND ({bc_where})
        ORDER BY timestamp DESC
    """, (user_id,)).fetchall()
    body_comp_latest = dict.fromkeys(bc_fields)
    body_comp_timestamp = None
    for row in body_comp_rows:
        if body_comp_timestamp is None:
            body_comp_timestamp = row[0]
        for i, field in enumerate(bc_fields):
            if body_comp_latest[field] is None and row[i + 1] is not None:
                body_comp_latest[field] = row[i + 1]
    has_body_comp = any(body_comp_latest[f] is not None for f in BODY_COMP_CORE)
    gender = user_config.get('gender') or 'male'
    age = user_config.get('age')  # get_user_config 已按生日月/日修正
    statuses = {}
    if body_comp_latest['body_fat_rate'] is not None:
        statuses['body_fat_rate'] = settings.get_body_fat_category(body_comp_latest['body_fat_rate'], gender, age)
    if body_comp_latest['visceral_fat'] is not None:
        statuses['visceral_fat'] = settings.get_visceral_fat_category(body_comp_latest['visceral_fat'])
    if body_comp_latest['muscle_mass'] is not None:
        statuses['muscle_mass'] = settings.get_muscle_mass_category(body_comp_latest['muscle_mass'], latest_weight, gender)
    body_comp = {
        'has_data': has_body_comp,
        'latest': {**body_comp_latest, 'timestamp': body_comp_timestamp},
        'statuses': statuses,
        'thresholds': {
            'body_fat_rate_max': settings.get_body_fat_upper_bound(gender, age),
            'visceral_fat_max': settings.VISCERAL_FAT_MAX,
            # 用未取整的 latest_weight 算(0.70 × 70.45 = 49.315 → 49.3)
            'muscle_mass_min_kg': round(settings.get_muscle_mass_ratio_min(gender) * latest_weight, 1) if latest_weight else None,
        },
    }

    # 今日体重（全部记录）
    c.execute("""SELECT weight, bmi, timestamp FROM records
        WHERE user_id = ? AND timestamp BETWEEN ? AND ? AND weight IS NOT NULL AND weight > 0
        ORDER BY timestamp DESC""", (user_id, today_start, today_end))
    today_weight_rows = c.fetchall()
    today_weights = []
    for row in today_weight_rows:
        today_weights.append({
            'weight': row[0],
            'bmi': row[1],
            'bmi_category': settings.get_bmi_category(row[1]),
            'time': row[2].split(' ')[1][:5] if ' ' in row[2] else ''
        })
    today_weight = today_weights[0] if today_weights else None

    # === 6. 达标率（血糖模块未启用则跳过查询） ===
    recent_glucose = []
    if glucose_on:
        c.execute("""
            SELECT value, type FROM records
            WHERE user_id = ? AND timestamp > ? AND value > 0 AND is_predicted = 0 AND systolic_pressure IS NULL
        """, (user_id, seven_days_ago))
        recent_glucose = c.fetchall()
    total_glucose = len(recent_glucose)
    ok_count = sum(1 for row in recent_glucose if settings.check_glucose_compliance(row[0], row[1] or '')['is_compliant'])
    # 空数据返回 None（而非 0%）：前端把「无数据」显示成「达标率 0%」会让老人以为控制变差了
    compliance = int(ok_count / total_glucose * 100) if total_glucose > 0 else None

    # === 7. 今日概览 ===
    # 槽位由调用方传入（app.py 从用户档案解析）；测试/未传时用默认 6 个。
    # 不在这里查库：测试用 MagicMock 游标 + fetchall.side_effect 精确序列，多一条查询就错位。
    today_schedule = slots or glucose_slots.default_slots()

    c.execute("""
        SELECT value, type, timestamp, is_predicted
        FROM records WHERE user_id = ? AND timestamp BETWEEN ? AND ?
        AND value > 0 AND systolic_pressure IS NULL
        ORDER BY timestamp ASC, is_predicted ASC
    """, (user_id, today_start, today_end))
    today_records = c.fetchall()

    today_overview = []
    for slot in today_schedule:
        slot_data = {
            'key': slot['key'], 'name': slot['name'], 'time': slot['time'], 'icon': slot['icon'],
            'emoji': slot.get('emoji') or '🩸', 'type': slot['type'],
            'value': None, 'is_predicted': False, 'status': 'pending', 'compliance': None
        }
        measured_match = predicted_match = None
        for record in today_records:
            rt = record['type'] or ''
            record_time = record['timestamp'].split(' ')[1][:5] if ' ' in record['timestamp'] else ''
            rh = -1
            if record_time and ':' in record_time:
                try:
                    rh = int(record_time.split(':')[0])
                except Exception:
                    rh = -1
            is_pred = record['is_predicted']
            matched = glucose_slots.match_slot(slot, rt, rh)

            if matched:
                if not is_pred and measured_match is None:
                    measured_match = record
                elif is_pred and predicted_match is None:
                    predicted_match = record

        # CGM 匹配：仅采用距槽位 5 分钟内最近的读数
        cgm_match = None
        cgm_min_diff = float('inf')
        slot_target_minutes = int(slot['time'].split(':')[0]) * 60 + int(slot['time'].split(':')[1])
        for record in today_records:
            if (record['type'] or '') != 'CGM':
                continue
            record_time = record['timestamp'].split(' ')[1][:5] if ' ' in record['timestamp'] else ''
            if not record_time or ':' not in record_time:
                continue
            try:
                parts = record_time.split(':')
                r_minutes = int(parts[0]) * 60 + int(parts[1])
            except (ValueError, IndexError):
                continue
            diff = abs(r_minutes - slot_target_minutes)
            if diff < cgm_min_diff and diff <= 5:
                cgm_min_diff = diff
                cgm_match = record

        if cgm_match:
            slot_data['value'] = cgm_match['value']
            slot_data['status'] = 'measured'
            slot_data['cgm'] = True
            result = settings.check_glucose_compliance(cgm_match['value'], glucose_slots.cgm_compliance_type(slot))
            slot_data['compliance'] = result['level']
            slot_data['target'] = result['target']
        elif measured_match:
            slot_data['value'] = measured_match['value']
            slot_data['status'] = 'measured'
            slot_data['measured_at'] = (measured_match['timestamp'] or '')[11:16]
            result = settings.check_glucose_compliance(measured_match['value'], measured_match['type'])
            slot_data['compliance'] = result['level']
            slot_data['target'] = result['target']
        elif predicted_match:
            slot_data['value'] = predicted_match['value']
            slot_data['is_predicted'] = True
            slot_data['status'] = 'predicted'
            result = settings.check_glucose_compliance(predicted_match['value'], predicted_match['type'])
            slot_data['compliance'] = result['level']
            slot_data['target'] = result['target']

        today_overview.append(slot_data)

    # === 7b. 今日实测达标率（复用今日记录，仅实测 is_predicted=0，预测值不计入）===
    # 注：today_records 为 sqlite3.Row（生产）/ dict（测试），均支持按列名访问
    today_glucose_rows = [r for r in today_records if r['is_predicted'] == 0]
    today_glucose_total = len(today_glucose_rows)
    today_ok_count = sum(1 for r in today_glucose_rows if settings.check_glucose_compliance(r['value'], r['type'] or '')['is_compliant'])
    today_compliance = int(today_ok_count / today_glucose_total * 100) if today_glucose_total > 0 else None

    measured_count = sum(1 for s in today_overview if s['status'] == 'measured')
    predicted_count = sum(1 for s in today_overview if s['status'] == 'predicted')
    # 已过点未测：待测槽位中时刻已过的（供首页「未测 / 待 CGM 回填」徽章，与 day_overview 同口径）
    now_minutes = today.hour * 60 + today.minute
    missed_count = sum(
        1 for s in today_overview
        if s['status'] == 'pending'
        and glucose_slots.to_minutes(s.get('time')) is not None
        and glucose_slots.to_minutes(s.get('time')) <= now_minutes
    )
    today_completion = {
        'measured': measured_count,
        'predicted': predicted_count,
        'total': len(today_schedule),
        'missed': missed_count,
        'percentage': int(measured_count / len(today_schedule) * 100)
    }

    # === 8. 今日运动（全部记录）===
    c.execute("""
        SELECT type, distance, calories, duration, heart_rate, pace, max_pace, cadence, vo2max, max_heart_rate, steps, timestamp,
               total_sets, total_reps, training_load, intensity_minutes, te_aerobic, te_anaerobic,
               elevation_gain, notes
        FROM records WHERE user_id = ? AND timestamp BETWEEN ? AND ?
        AND (type IN ('运动','跑步','走路','骑行','游泳','健身') OR type LIKE '%跑%' OR type LIKE '%走%' OR type LIKE '%骑%')
        ORDER BY timestamp DESC, vo2max DESC
    """, (user_id, today_start, today_end))
    today_ex_rows = c.fetchall()
    today_exercises = []
    for row in today_ex_rows:
        ex = {k: row[k] for k in ['type','distance','calories','duration','heart_rate','pace','max_pace','cadence','vo2max','max_heart_rate','steps']}
        # 训练负荷/爬升/原始活动名：老库或测试假数据可能没有这些列，缺失时按 None 处理
        for k in ('total_sets','total_reps','training_load','intensity_minutes','te_aerobic','te_anaerobic',
                  'elevation_gain','notes'):
            try:
                ex[k] = row[k]
            except (KeyError, IndexError):
                ex[k] = None
        ex['time'] = row['timestamp'].split(' ')[1][:5] if ' ' in row['timestamp'] else ''
        today_exercises.append(ex)
    today_exercise = today_exercises[0] if today_exercises else None

    # === 9. 今日血压（全部记录）===
    c.execute("""
        SELECT systolic_pressure, diastolic_pressure, pulse_rate, spo2, timestamp
        FROM records WHERE user_id = ? AND timestamp BETWEEN ? AND ?
        AND systolic_pressure IS NOT NULL ORDER BY timestamp DESC
    """, (user_id, today_start, today_end))
    today_bp_rows = c.fetchall()
    today_bps = []
    for row in today_bp_rows:
        today_bps.append({
            'systolic': row['systolic_pressure'],
            'diastolic': row['diastolic_pressure'],
            'heart_rate': row['pulse_rate'],
            'spo2': row['spo2'],
            'time': row['timestamp'].split(' ')[1][:5] if ' ' in row['timestamp'] else ''
        })
    today_bp = today_bps[0] if today_bps else None

    # === 10. 用药情况 ===
    c.execute("""
        SELECT id, medication_name, dosage, dose_quantity, dose_unit, times_per_day, timing_notes,
               frequency, frequency_detail, start_date, category, med_type
        FROM medication_plans WHERE user_id = ? AND is_active = 1
        AND (start_date IS NULL OR start_date <= ?)
        AND (end_date IS NULL OR end_date >= ?)
        ORDER BY
            CASE WHEN frequency = 'daily' THEN 0 ELSE 1 END,
            CASE WHEN timing_notes LIKE '%早%' OR timing_notes LIKE '%晨%' THEN 0
                 WHEN timing_notes LIKE '%午%' OR timing_notes LIKE '%中%' THEN 1
                 WHEN timing_notes LIKE '%晚%' OR timing_notes LIKE '%餐后%' THEN 2
                 WHEN timing_notes LIKE '%睡%' OR timing_notes LIKE '%夜%' THEN 3
                 ELSE 4 END,
            medication_name ASC
    """, (user_id, today_str, today_str))
    all_meds = c.fetchall()

    active_medications = []
    today_med_plans = []
    for row in all_meds:
        freq = row['frequency'] or 'daily'
        freq_detail = row['frequency_detail'] or ''
        include = False
        if freq == 'daily':
            include = True
        elif freq == 'every_n_days' and freq_detail:
            try:
                n = int(freq_detail)
                plan_start = datetime.datetime.strptime(row['start_date'] or today_str, '%Y-%m-%d').date()
                include = ((today.date() - plan_start).days % n == 0)
            except (ValueError, TypeError):
                include = True
        elif freq == 'weekdays':
            include = weekday_name not in ('Saturday', 'Sunday')
        elif freq == 'weekly':
            include = weekday_name == freq_detail if freq_detail else weekday_name == 'Monday'
        elif freq == 'biweekly' and freq_detail:
            plan_start = datetime.datetime.strptime(row['start_date'] or today_str, '%Y-%m-%d').date()
            weeks_diff = (today.date() - plan_start).days // 7
            include = (weekday_name == freq_detail) and (weeks_diff % 2 == 0)
        elif freq == 'monthly':
            try:
                allowed_days = [int(d.strip()) for d in freq_detail.split(',')]
                include = day_of_month in allowed_days
            except (ValueError, AttributeError):
                include = day_of_month == 1
        else:
            include = True

        if include:
            dq = row['dose_quantity'] or '1'
            du = row['dose_unit'] or '片'
            dosage_display = row['dosage']
            if dosage_display:
                dosage_display = f"{dosage_display} ×{dq}{du}" if dq != '1' else dosage_display
            active_medications.append({
                'name': row['medication_name'], 'dosage': dosage_display,
                'dose_quantity': dq, 'dose_unit': du,
                'times': row['times_per_day'], 'timing': row['timing_notes'],
                'frequency': freq, 'frequency_detail': freq_detail,
                'category': row['category'] or 'long_term'
            })
            today_med_plans.append({
                'id': row['id'], 'name': row['medication_name'], 'dosage': dosage_display,
                'dose_quantity': dq, 'dose_unit': du,
                'times': row['times_per_day'], 'timing': row['timing_notes'],
                'frequency': freq, 'frequency_detail': freq_detail,
                'category': row['category'] or 'long_term',
                'med_type': row['med_type'] or ''
            })

    c.execute("SELECT plan_id, COUNT(*) as count FROM medication_logs WHERE user_id = ? AND log_date = ? GROUP BY plan_id",
              (user_id, today_str))
    taken_logs = {row['plan_id']: row['count'] for row in c.fetchall()}

    # 临时用药
    c.execute("""SELECT medication_name, notes, timestamp FROM records
        WHERE user_id = ? AND DATE(timestamp) = ?
        AND medication_name IS NOT NULL AND medication_name != '' ORDER BY timestamp ASC""", (user_id, today_str))
    temp_meds = []
    for r in c.fetchall():
        temp_meds.append({
            'name': r['medication_name'], 'notes': r['notes'],
            'time': r['timestamp'].split(' ')[1][:5] if ' ' in r['timestamp'] else ''
        })

    today_med_status = {
        'plans': today_med_plans,
        'taken_count': sum(taken_logs.values()) if taken_logs else 0,
        'total_required': sum(p['times'] for p in today_med_plans),
        'taken_details': taken_logs,
        'temp_medications': temp_meds
    }

    # === 11. 健康分析 ===
    c.execute("SELECT * FROM health_analyses WHERE user_id = ? ORDER BY created_at DESC LIMIT 1", (user_id,))
    latest_analysis_row = c.fetchone()
    latest_analysis = None
    if latest_analysis_row:
        latest_analysis = dict(latest_analysis_row)
        if latest_analysis.get('recommendations'):
            try:
                latest_analysis['recommendations'] = json.loads(latest_analysis['recommendations'])
            except (json.JSONDecodeError, TypeError, ValueError):
                latest_analysis['recommendations'] = []
        else:
            # 旧记录 recommendations 列是空串：从报告全文兜底解析（老报告没有结构化建议可用）
            latest_analysis['recommendations'] = parse_recommendations_from_report(
                latest_analysis.get('full_analysis') or '', limit=3)
        # 老记录的用药摘要可能还是整份用药清单原文（曾把卡片拉出上千像素），统一压成一行
        latest_analysis['medication_summary'] = compact_med_summary(latest_analysis.get('medication_summary') or '')
        # 老格式摘要的前缀与卡片上的维度标签重复（「血糖 平均血糖: …」），归一化掉
        latest_analysis['glucose_summary'] = (latest_analysis.get('glucose_summary') or '').replace('平均血糖: ', '平均 ', 1)
        latest_analysis['exercise_summary'] = re.sub(r'^运动(记录)?[:：]\s*', '', latest_analysis.get('exercise_summary') or '')
        score = latest_analysis.get('health_score')
        if score is None:
            # 模型没写「综合健康得分」时存的是 NULL,不要拿 0 分冒充
            latest_analysis['score_label'] = '未评分'
        elif score >= 90:
            latest_analysis['score_label'] = '优秀'
        elif score >= 80:
            latest_analysis['score_label'] = '良好'
        elif score >= 70:
            latest_analysis['score_label'] = '一般'
        elif score >= 60:
            latest_analysis['score_label'] = '需改善'
        else:
            latest_analysis['score_label'] = '需关注'
        days_val = latest_analysis.get('days') or 7
        latest_analysis['days_label'] = f'近{days_val}天'
        # 分析是否过期：生成日期距今超过 7 天时前端要降调呈现（避免旧分析配着空数据看起来像故障）
        try:
            _ad = str(latest_analysis.get('analysis_date') or '')[:10]
            latest_analysis['is_stale'] = bool(_ad) and (
                datetime.date.fromisoformat(_ad) <= (app_now() - datetime.timedelta(days=7)).date())
        except (ValueError, TypeError):
            latest_analysis['is_stale'] = False

    return {
        'total_records': total_records,
        'today_str': today_str,
        'user': user_config,
        'compliance': compliance,
        # None 时徽章仍需可序列化；前端只在 measured>0 且 compliance 非 None 时展示
        'compliance_badge': settings.get_badge_for_rate(compliance if compliance is not None else 0),
        'today_compliance': today_compliance,
        'today_compliance_badge': settings.get_badge_for_rate(today_compliance) if today_compliance is not None else None,
        'glucose_targets': settings.GLUCOSE_TARGETS,
        'badge_system': settings.BADGE_SYSTEM,

        # 今日概览
        'today_overview': today_overview,
        'today_completion': today_completion,
        'today_exercise': today_exercise,
        'today_bp': today_bp,
        'today_weight': today_weight,
        'today_exercises': today_exercises,
        'today_bps': today_bps,
        'today_weights': today_weights,
        'today_med_status': today_med_status,

        # 血糖统计（7天）
        'avg_fasting_7d': round(glucose_stats[0], 1) if glucose_stats[0] else 0,
        'avg_post2h_7d': round(glucose_stats[1], 1) if glucose_stats[1] else 0,
        'max_glucose_7d': round(glucose_stats[2], 1) if glucose_stats[2] else 0,
        'min_glucose_7d': round(glucose_stats[3], 1) if glucose_stats[3] else 0,
        'max_glucose_detail': max_glucose_detail,
        'min_glucose_detail': min_glucose_detail,

        # 运动统计（7天）
        'total_distance_7d': round(exercise_stats[0], 1) if exercise_stats[0] else 0,
        'total_exercise_cal_7d': int(exercise_stats[1]) if exercise_stats[1] else 0,
        'avg_heart_rate_7d': round(exercise_stats[2]) if exercise_stats[2] else 0,
        'exercise_count_7d': exercise_stats[3] or 0,
        'latest_vo2max': latest_vo2max,
        'latest_vo2max_date': latest_vo2max_date,
        'prev_vo2max': prev_vo2max,

        # 血压统计（7天）
        'avg_systolic_7d': round(bp_stats[0]) if bp_stats[0] else 0,
        'avg_diastolic_7d': round(bp_stats[1]) if bp_stats[1] else 0,
        'bp_count_7d': bp_stats[2] if bp_stats[2] else 0,
        'bp_max_sys': bp_stats[3] if bp_stats[3] else 0,
        'bp_max_dia': bp_stats[4] if bp_stats[4] else 0,
        'bp_max_date': bp_max_date,
        'bp_max_timestamp': bp_max_timestamp,
        'bp_min_sys': bp_stats[5] if bp_stats[5] else 0,
        'bp_min_dia': bp_stats[6] if bp_stats[6] else 0,
        'bp_min_date': bp_min_date,
        'bp_min_timestamp': bp_min_timestamp,

        # 用药
        'active_medications': active_medications,

        # 体重/BMI
        'latest_weight': round(latest_weight, 1) if latest_weight else None,
        'latest_bmi': round(latest_bmi, 1) if latest_bmi else None,
        'latest_weight_date': latest_weight_date,
        'avg_weight_7d': round(avg_weight_7d, 1) if avg_weight_7d else None,
        'weight_change_default': weight_change_default,
        'bmi_category': bmi_category,
        'target_weight': user_config.get('target_weight'),

        # 体成分
        'body_comp': body_comp,

        # 健康分析
        'latest_analysis': latest_analysis,
    }
