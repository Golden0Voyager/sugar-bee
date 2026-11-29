import contextlib
import json
import re
import traceback
from datetime import date as _date
from datetime import timedelta

import settings
from ai_client import AI_AVAILABLE, call_ai
from utils.sql_dialect import interval_sql
from utils.timezone import now as app_now

# 报告末尾的「综合健康得分」。模型常用 Markdown 加粗或全角冒号,正则要放宽;
# 抓不到时必须返回 None —— 编一个默认分会被用户当成模型给出的评价
_SCORE_RES = (
    re.compile(r'综合健康得分[*\s:：]*(\d+(?:\.\d+)?)'),
    re.compile(r'综合得分[*\s:：]*(\d+(?:\.\d+)?)'),
    re.compile(r'健康评分[*\s:：]*(\d+(?:\.\d+)?)'),
)
_BULLET_RE = re.compile(r'^\s*(?:[-•·]|\d+[.、])\s*')
_HEADING_RE = re.compile(r'^#{1,6}\s')


def _short_time(ts):
    """'2024-06-01 07:15:00' → '06-01 07:15'，喂给 AI 看得懂的最短时刻。"""
    s = str(ts or '')
    return s[5:16] if len(s) >= 16 else s


def _expected_doses_for_plan(plan, today, days):
    """按方案开始/结束日期与频率计算窗口内应服次数，口径对齐首页用药卡。"""
    if days <= 0:
        return 0
    try:
        times_per_day = max(0, int(plan[4] or 1))
    except (TypeError, ValueError):
        times_per_day = 1
    if not times_per_day:
        return 0

    frequency = (plan[9] if len(plan) > 9 else None) or 'daily'
    frequency_detail = (plan[10] if len(plan) > 10 else None) or ''
    window_start = today - timedelta(days=days - 1)

    def parse_day(raw, fallback):
        try:
            return _date.fromisoformat(str(raw)[:10]) if raw else fallback
        except (TypeError, ValueError):
            return fallback

    plan_start = parse_day(plan[7], window_start)
    plan_end = parse_day(plan[11] if len(plan) > 11 else None, today)
    start = max(window_start, plan_start)
    end = min(today, plan_end)
    if start > end:
        return 0

    try:
        every_n = max(1, int(frequency_detail)) if frequency_detail else 1
    except (TypeError, ValueError):
        every_n = 1
    try:
        month_days = {int(d.strip()) for d in frequency_detail.split(',') if d.strip()}
    except (TypeError, ValueError):
        month_days = {1}

    scheduled_days = 0
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        elapsed = (day - plan_start).days
        if frequency == 'every_n_days':
            include = elapsed % every_n == 0
        elif frequency == 'weekdays':
            include = day.weekday() < 5
        elif frequency == 'weekly':
            include = day.strftime('%A') == (frequency_detail or 'Monday')
        elif frequency == 'biweekly' and frequency_detail:
            include = (day.strftime('%A') == frequency_detail
                       and (elapsed // 7) % 2 == 0)
        elif frequency == 'monthly':
            include = day.day in (month_days or {1})
        else:
            # daily 及历史未知频率，与首页一样按每天处理
            include = True
        scheduled_days += int(include)
    return scheduled_days * times_per_day


def _extract_health_score(text):
    """按优先级从报告里抓健康得分；抓不到返回 None——绝不默认填分。"""
    for pattern in _SCORE_RES:
        match = pattern.search(text or '')
        if match:
            return max(0, min(100, int(round(float(match.group(1))))))
    return None


def parse_recommendations_from_report(text, limit=5):
    """
    从报告全文解析改进建议条目。
    优先取标题含「建议」章节下的列表项；整篇没有就用全文的列表项。
    生成时入库用；读取旧记录（recommendations 列全是空串）时也靠它兜底。
    """
    in_section = False
    section_items = []
    all_items = []
    for raw in (text or '').splitlines():
        line = raw.strip()
        if _HEADING_RE.match(line):
            in_section = '建议' in line
            continue
        if not _BULLET_RE.match(line):
            continue
        item = _BULLET_RE.sub('', line).strip().replace('**', '').strip()
        if not item:
            continue
        all_items.append(item)
        if in_section:
            section_items.append(item)
    chosen = section_items or all_items
    return chosen[:limit]


def compact_med_summary(text):
    """
    把老版本存进卡片「用药评估」格的整份用药清单原文压成一行（历史 bug：
    十几条药名+服法原文在紫底小字格里拉出上千像素）。新版生成时直接存
    紧凑摘要，这个函数只兜底老记录。
    """
    s = (text or '').strip()
    if not s or len(s) <= 60:
        return s
    parts = [p.strip() for p in re.split('[;；]', s) if p.strip()]
    items = [p for p in parts if '依从' not in p and p not in ('用药', '用药:', '用药：')]
    adherence = next((p for p in parts if '依从' in p), '')
    label = f"在用 {len(items)} 项"
    return f"{label} · {adherence}" if adherence else label


def _long_term_baseline_bullets(c, user_id):
    """最近一次体检异常项和同日全部骨密度部位，作为历史基线喂给 AI。

    这些低频检查不受日常统计窗口限制。各自独立容错，避免旧库缺表或查询失败
    影响整份综合分析；旧测试的固定查询序列也不会因此错位。
    """
    bullets = []
    try:
        c.execute("""
            SELECT r.checkup_date, i.name, i.value, i.unit, i.ref_range, i.status
            FROM checkup_reports r
            JOIN checkup_items i ON i.report_id = r.id AND i.user_id = r.user_id
            WHERE r.user_id = ? AND i.status <> 'normal'
              AND r.id = (
                  SELECT id FROM checkup_reports WHERE user_id = ?
                  ORDER BY checkup_date DESC, id DESC LIMIT 1
              )
            ORDER BY i.id
        """, (user_id, user_id))
        rows = c.fetchall()
        if rows:
            checkup_date = str(rows[0][0] or '日期未知')[:10]
            bullets.append(f"最近体检（{checkup_date}）异常指标：")
            for row in rows[:20]:
                _, name, value, unit, ref_range, status = row
                detail = f"- {name or '未命名指标'}：{value or '未记录'}{unit or ''}"
                if ref_range:
                    detail += f"（参考范围 {ref_range}）"
                if status:
                    detail += f"，标记 {status}"
                bullets.append(detail)
            if len(rows) > 20:
                bullets.append(f"- 另有 {len(rows) - 20} 项异常未逐条列出")
    except Exception:
        pass

    try:
        c.execute("""
            SELECT measure_date, site, t_score, bmd
            FROM bone_density_records
            WHERE user_id = ? AND measure_date = (
                SELECT MAX(measure_date) FROM bone_density_records WHERE user_id = ?
            )
            ORDER BY id
        """, (user_id, user_id))
        rows = c.fetchall()
        if rows:
            from bone_density import grade_t

            measure_date = str(rows[0][0] or '日期未知')[:10]
            bullets.append(f"最近骨密度检查（{measure_date}，同日全部部位）：")
            for _, site, t_score, bmd in rows:
                detail = f"- {site or '未注明部位'}"
                grade = grade_t(t_score)
                if grade:
                    detail += f"：T 值 {float(t_score):.1f}，{grade['label']}"
                elif t_score not in (None, ''):
                    detail += f"：T 值 {t_score}"
                if bmd not in (None, ''):
                    detail += f"，BMD {bmd} g/cm²"
                bullets.append(detail)
    except Exception:
        pass
    return bullets


def generate_health_analysis(db, user_id=1, is_auto=False, days=7):
    """
    生成综合健康分析
    基于指定天数的血糖、血压、运动、饮食、用药数据，
    利用大模型生成个性化健康分析和建议
    """
    if not AI_AVAILABLE:
        return {"success": False, "error": "未配置 AI API Key", "error_type": "ai_unavailable"}

    try:
        now = app_now()
        today_str = now.strftime('%Y-%m-%d')

        if is_auto:
            c = db.cursor()
            c.execute("""
                SELECT id FROM health_analyses
                WHERE user_id = ?
                AND analysis_date = ?
                AND is_auto_generated = 1
            """, (user_id, today_str,))
            if c.fetchone():
                print("Today's auto analysis already exists, skipping...")
                return {"skipped": True, "message": "今日已生成分析"}

        c = db.cursor()

        # 1. 血糖数据
        c.execute(f"""
            SELECT r.value, r.type, r.timestamp, p.value AS predicted_value, p.prediction_error
            FROM records r
            LEFT JOIN records p ON p.verified_by_real_id = r.id AND p.is_predicted = 1
            WHERE r.user_id = ? AND r.value > 0 AND r.is_predicted = 0
            AND r.timestamp > {interval_sql(days)}
            AND r.type NOT IN ('跑步', '运动')
            AND r.type NOT LIKE '%血压%'
            AND r.systolic_pressure IS NULL
            ORDER BY r.timestamp DESC
        """, (user_id,))
        glucose_records = c.fetchall()

        # 2. 血压数据
        c.execute(f"""
            SELECT systolic_pressure, diastolic_pressure, pulse_rate, timestamp, spo2
            FROM records
            WHERE user_id = ? AND systolic_pressure > 0
            AND timestamp > {interval_sql(days)}
            ORDER BY timestamp DESC
        """, (user_id,))
        bp_records = c.fetchall()

        # 3. 运动数据
        c.execute(f"""
            SELECT distance, duration, heart_rate, max_heart_rate, calories, pace, cadence, steps, vo2max, timestamp
            FROM records
            WHERE user_id = ? AND (type IN ('跑步', '运动') OR distance > 0)
            AND timestamp > {interval_sql(days)}
            ORDER BY timestamp DESC
        """, (user_id,))
        exercise_records = c.fetchall()

        # 4. 饮食数据
        c.execute(f"""
            SELECT calories, carbs_grams, gi_value, diet_analysis, notes, type, timestamp
            FROM records
            WHERE user_id = ? AND calories > 0 AND type NOT IN ('跑步', '运动', '走路', '骑行', '游泳', '健身')
            AND timestamp > {interval_sql(days)}
            ORDER BY timestamp DESC
        """, (user_id,))
        diet_records = c.fetchall()  # noqa: F841

        # 5. 用药方案
        c.execute("""
            SELECT medication_name, dosage, dose_quantity, dose_unit, times_per_day, timing_notes,
                   category, start_date, med_type, frequency, frequency_detail, end_date
            FROM medication_plans
            WHERE user_id = ? AND is_active = 1
        """, (user_id,))
        medications = c.fetchall()

        # 5b. 临时用药
        c.execute(f"""
            SELECT medication_name, notes, timestamp
            FROM records
            WHERE user_id = ? AND medication_name IS NOT NULL AND medication_name != ''
            AND timestamp > {interval_sql(days)}
            ORDER BY timestamp DESC
        """, (user_id,))
        temp_med_records = c.fetchall()  # noqa: F841

        # 5c. 服药依从性：只统计仍纳入分母的当前方案，避免停药记录抬高依从率
        c.execute(f"""
            SELECT ml.plan_id, mp.medication_name, COUNT(*) as taken_count
            FROM medication_logs ml
            JOIN medication_plans mp ON ml.plan_id = mp.id
            WHERE ml.user_id = ? AND ml.log_date > {interval_sql(days)} AND ml.taken = 1
            AND mp.is_active = 1
            AND (mp.start_date IS NULL OR ml.log_date >= mp.start_date)
            AND (mp.end_date IS NULL OR ml.log_date <= mp.end_date)
            GROUP BY ml.plan_id, mp.medication_name
        """, (user_id,))
        adherence_records = c.fetchall()  # noqa: F841
        # 6. 体重数据
        c.execute(f"""
            SELECT weight, bmi, timestamp FROM records
            WHERE user_id = ? AND weight > 0 AND timestamp > {interval_sql(days)}
            ORDER BY timestamp DESC
        """, (user_id,))
        weight_records = c.fetchall()  # noqa: F841
        # —— 真实数据摘要：既喂给 AI，也决定首页卡片上的短句 —— #
        # 血糖：按测量类型算达标（口径与首页一致：settings.check_glucose_compliance）
        glucose_summary = ""
        glucose_bullets = []
        if glucose_records:
            valid_glucose = [r for r in glucose_records if r[0] and 1.0 <= r[0] <= 30.0]
            if valid_glucose:
                all_vals = [r[0] for r in valid_glucose]
                type_stats = {}
                cgm_vals = []
                pred_errs = []
                peak = low = None
                for r in valid_glucose:
                    v, rtype, ts = r[0], (r[1] or '').strip(), (r[2] or '')
                    if peak is None or v > peak[0]:
                        peak = (v, rtype, ts)
                    if low is None or v < low[0]:
                        low = (v, rtype, ts)
                    if rtype == 'CGM':
                        cgm_vals.append(v)
                        continue
                    st = type_stats.setdefault(rtype or '其他', [0, 0])
                    st[1] += 1
                    if settings.check_glucose_compliance(v, rtype)['is_compliant']:
                        st[0] += 1
                    if r[4] is not None:
                        pred_errs.append(abs(float(r[4])))
                total_meas = sum(s[1] for s in type_stats.values())
                ok_meas = sum(s[0] for s in type_stats.values())
                avg_glucose = sum(all_vals) / len(all_vals)
                glucose_summary = f"平均 {avg_glucose:.1f}"
                if total_meas:
                    rate = int(ok_meas / total_meas * 100)
                    glucose_summary += f" · 达标 {ok_meas}/{total_meas}（{rate}%）"
                peak_part = f"，最高 {peak[0]:.1f}（{peak[1] or '未知类型'} {_short_time(peak[2])}）" if peak else ""
                low_part = f"，最低 {low[0]:.1f}（{low[1] or '未知类型'} {_short_time(low[2])}）" if low else ""
                glucose_bullets.append(f"- 共 {len(valid_glucose)} 条实测：平均 {avg_glucose:.1f} mmol/L{peak_part}{low_part}")
                if total_meas:
                    parts = [f"{t} {s[0]}/{s[1]}" for t, s in type_stats.items()]
                    glucose_bullets.append(f"- 达标情况（口径与首页一致）：{'；'.join(parts)}；总体 {ok_meas}/{total_meas} 达标")
                if cgm_vals:
                    glucose_bullets.append(f"- CGM 自动读数 {len(cgm_vals)} 条，平均 {sum(cgm_vals)/len(cgm_vals):.1f} mmol/L（未计入上面按类型的达标统计）")
                if pred_errs:
                    glucose_bullets.append(f"- AI 预测已验证 {len(pred_errs)} 条，平均误差 {sum(pred_errs)/len(pred_errs):.1f} mmol/L")

        # 血压：均值 + 偏高次数 + 心率/血氧
        bp_summary = ""
        bp_bullets = []
        if bp_records:
            sys_vals = [r[0] for r in bp_records if r[0]]
            dia_vals = [r[1] for r in bp_records if r[1]]
            hr_vals = [r[2] for r in bp_records if r[2]]
            spo2_vals = [r[4] for r in bp_records if r[4]]
            if sys_vals and dia_vals:
                avg_sys = sum(sys_vals) / len(sys_vals)
                avg_dia = sum(dia_vals) / len(dia_vals)
                bp_summary = f"平均 {avg_sys:.0f}/{avg_dia:.0f} mmHg"
                high_sys = sum(1 for v in sys_vals if v >= 130)
                high_dia = sum(1 for v in dia_vals if v >= 85)
                line = f"- 共 {len(bp_records)} 次：平均 {avg_sys:.0f}/{avg_dia:.0f} mmHg"
                if high_sys:
                    line += f"，收缩压≥130 有 {high_sys} 次"
                if high_dia:
                    line += f"，舒张压≥85 有 {high_dia} 次"
                bp_bullets.append(line)
                if hr_vals:
                    bp_bullets.append(f"- 平均心率 {sum(hr_vals)/len(hr_vals):.0f} 次/分")
                if spo2_vals:
                    bp_bullets.append(f"- 平均血氧 {sum(spo2_vals)/len(spo2_vals):.0f}%")
            else:
                bp_bullets.append(f"- 有 {len(bp_records)} 条血压记录，但数值不完整")
        else:
            bp_bullets.append(f"- 近 {days} 天没有血压记录")

        # 运动：周均分钟数对照 WHO 150 分钟
        total_exercise_min = 0
        for r in exercise_records:
            dur = r[1]
            if dur and isinstance(dur, str):
                m = re.search(r'(\d+)', dur)
                if m:
                    total_exercise_min += int(m.group(1))
        exercise_summary = f"{len(exercise_records)} 次 · 共 {total_exercise_min} 分钟" if exercise_records else "无记录"
        exercise_bullets = []
        if exercise_records:
            total_dist = sum((r[0] or 0) for r in exercise_records)
            hr_vals = [r[2] for r in exercise_records if r[2]]
            max_hr_vals = [r[3] for r in exercise_records if r[3]]
            total_cal = sum((r[4] or 0) for r in exercise_records)
            total_steps = sum((r[7] or 0) for r in exercise_records)
            vo2_vals = [r[8] for r in exercise_records if r[8]]
            weekly_min = round(total_exercise_min / days * 7)
            line = f"- 共 {len(exercise_records)} 次，总时长 {total_exercise_min} 分钟（折合每周约 {weekly_min} 分钟，WHO 建议每周 150 分钟）"
            if total_dist:
                line += f"，总距离 {total_dist:.1f} km"
            if total_cal:
                line += f"，总消耗 {total_cal:.0f} kcal"
            exercise_bullets.append(line)
            if hr_vals:
                hr_line = f"- 运动心率平均 {sum(hr_vals)//len(hr_vals)}"
                if max_hr_vals:
                    hr_line += f"，最高 {max(max_hr_vals)}"
                exercise_bullets.append(hr_line)
            if total_steps:
                exercise_bullets.append(f"- 总步数 {total_steps}")
            if vo2_vals:
                exercise_bullets.append(f"- VO2max 范围 {min(vo2_vals):.1f}-{max(vo2_vals):.1f}")
        else:
            exercise_bullets.append(f"- 近 {days} 天没有运动记录")

        # 饮食
        diet_bullets = []
        if diet_records:
            gi_vals = [r[2] for r in diet_records if r[2]]
            # 日均必须先把同一天的多餐相加，再按有记录的天数平均。
            # 直接除以记录条数会把「日均」算成「平均每餐」，严重低估摄入。
            daily_diet = {}
            for r in diet_records:
                day_key = str(r[6] or '')[:10]
                if not day_key:
                    continue
                day = daily_diet.setdefault(day_key, {'calories': 0.0, 'carbs': 0.0, 'has_carbs': False})
                if r[0]:
                    day['calories'] += float(r[0])
                if r[1]:
                    day['carbs'] += float(r[1])
                    day['has_carbs'] = True
            days_with_diet = len(daily_diet)
            daily_calories = [d['calories'] for d in daily_diet.values() if d['calories']]
            daily_carbs = [d['carbs'] for d in daily_diet.values() if d['has_carbs']]
            line = f"- 记录 {days_with_diet} 天"
            if daily_calories:
                line += f"，日均摄入 {sum(daily_calories)/len(daily_calories):.0f} kcal"
            if daily_carbs:
                line += f"，日均碳水 {sum(daily_carbs)/len(daily_carbs):.1f} g"
            diet_bullets.append(line)
            if gi_vals:
                diet_bullets.append(f"- GI 范围 {min(gi_vals):.0f}-{max(gi_vals):.0f}")
        else:
            diet_bullets.append(f"- 近 {days} 天没有饮食记录")

        # 体重：最新值 + 期间变化
        weight_bullets = []
        if weight_records:
            latest_w = weight_records[0][0]
            latest_bmi = weight_records[0][1]
            line_parts = []
            if latest_w:
                line_parts.append(f"最新体重 {latest_w:.1f}kg")
            if latest_bmi:
                line_parts.append(f"BMI {latest_bmi:.1f}")
            if latest_w and len(weight_records) >= 2:
                earliest_w = weight_records[-1][0]
                if earliest_w:
                    delta = latest_w - earliest_w
                    if abs(delta) >= 0.05:
                        line_parts.append(f"期间{'上升' if delta > 0 else '下降'} {abs(delta):.1f} kg")
            weight_bullets.append("- " + "，".join(line_parts))
        else:
            weight_bullets.append(f"- 近 {days} 天没有体重记录")

        # 用药：卡片只存计数+依从率；完整清单只在喂给 AI 的摘要里
        med_lines = []
        for m in medications:
            name, dosage, dose_qty, dose_unit, times, timing, cat, start, mtype = m[:9]
            line = f"{name}"
            if dosage:
                line += f" {dosage}"
            if dose_qty and dose_unit:
                line += f" ({dose_qty}{dose_unit})"
            if times:
                line += f" 每日{times}次"
            if timing:
                line += f" {timing}"
            med_lines.append(line)
        med_summary = f"在用 {len(medications)} 项" if medications else "未登记用药"
        adherence_summary = ""
        adherence_expected = adherence_taken = 0
        if adherence_records and medications:
            adherence_expected = sum(_expected_doses_for_plan(m, now.date(), days) for m in medications)
            adherence_taken = sum(r[2] for r in adherence_records)
            if adherence_expected:
                rate = min(100, int(adherence_taken / adherence_expected * 100))
                adherence_summary = f"{rate}%"
                med_summary += f" · 依从 {rate}%"

        # 临时用药与近期新增处方：真正的「变量」（长期药/补剂是相对稳定的背景）
        window_start = (now.date() - timedelta(days=days)).isoformat()
        temp_med_bullets = []
        temp_med_count = 0
        for r in (temp_med_records or []):
            name = (r[0] or '').strip()
            if not name:
                continue
            temp_med_count += 1
            if temp_med_count <= 12:
                line = f"- {name}（{_short_time(r[2])}）"
                notes = (r[1] or '').strip()
                if notes:
                    line += f"：{notes[:60]}"
                temp_med_bullets.append(line)
        if temp_med_count > 12:
            temp_med_bullets.append(f"- （另有 {temp_med_count - 12} 次临时用药未逐条列出）")
        new_plan_bullets = []
        for m in medications:
            start = str(m[7] or '')[:10]
            if start and start >= window_start:
                new_plan_bullets.append(f"- {m[0]}（{m[1] or ''}），{start} 新增")
        if temp_med_count:
            med_summary += f" · 临时用药 {temp_med_count} 次"

        # —— 上一周期对比 + 用户背景：一条聚合 SQL，避免多次往返 —— #
        c.execute(f"""
            SELECT
                (SELECT gender FROM user_profiles WHERE user_id = ?) AS gender,
                (SELECT birth_year FROM user_profiles WHERE user_id = ?) AS birth_year,
                (SELECT COUNT(*) FROM records
                    WHERE user_id = ? AND value > 0 AND is_predicted = 0
                    AND systolic_pressure IS NULL
                    AND type NOT IN ('跑步', '运动') AND type NOT LIKE '%血压%'
                    AND timestamp > {interval_sql(days * 2)} AND timestamp <= {interval_sql(days)}) AS prev_glucose_count,
                (SELECT AVG(value) FROM records
                    WHERE user_id = ? AND value > 0 AND is_predicted = 0
                    AND systolic_pressure IS NULL
                    AND type NOT IN ('跑步', '运动') AND type NOT LIKE '%血压%'
                    AND timestamp > {interval_sql(days * 2)} AND timestamp <= {interval_sql(days)}) AS prev_glucose_avg,
                (SELECT COUNT(*) FROM records
                    WHERE user_id = ? AND systolic_pressure > 0
                    AND timestamp > {interval_sql(days * 2)} AND timestamp <= {interval_sql(days)}) AS prev_bp_count,
                (SELECT COUNT(*) FROM records
                    WHERE user_id = ? AND (type IN ('跑步', '运动') OR distance > 0)
                    AND timestamp > {interval_sql(days * 2)} AND timestamp <= {interval_sql(days)}) AS prev_exercise_count,
                (SELECT COUNT(*) FROM records
                    WHERE user_id = ? AND calories > 0
                    AND type NOT IN ('跑步', '运动', '走路', '骑行', '游泳', '健身')
                    AND timestamp > {interval_sql(days * 2)} AND timestamp <= {interval_sql(days)}) AS prev_diet_count
        """, (user_id,) * 7)
        prev_row = c.fetchone() or (None,) * 7
        gender, birth_year = prev_row[0], prev_row[1]
        prev_glucose_count, prev_glucose_avg = prev_row[2], prev_row[3]
        prev_bp_count, prev_exercise_count, prev_diet_count = prev_row[4], prev_row[5], prev_row[6]

        user_bullets = []
        if gender:
            user_bullets.append('男' if str(gender).lower().startswith('m') else '女')
        if birth_year:
            with contextlib.suppress(TypeError, ValueError):
                user_bullets.append(f"约 {now.year - int(birth_year)} 岁")
        prev_bullets = []
        if any(v for v in (prev_glucose_count, prev_bp_count, prev_exercise_count, prev_diet_count)):
            prev_line = (f"- 上一周期（前 {days} 天）：血糖 {prev_glucose_count or 0} 条"
                         + (f"（平均 {prev_glucose_avg:.1f} mmol/L）" if prev_glucose_avg else "")
                         + f"，血压 {prev_bp_count or 0} 次，运动 {prev_exercise_count or 0} 次，饮食 {prev_diet_count or 0} 条")
            prev_bullets.append(prev_line)
        else:
            prev_bullets.append(f"- 上一周期（前 {days} 天）没有记录，无法对比趋势")

        # Garmin 生理指标（绑定了手表且已同步才有）：窗口均值 vs 上一窗口均值，一条 SQL
        garmin_bullets = []
        prev_start = (now.date() - timedelta(days=days * 2)).isoformat()
        c.execute("""
            SELECT
                AVG(CASE WHEN date > ? THEN resting_hr END),
                AVG(CASE WHEN date > ? THEN hrv END),
                AVG(CASE WHEN date > ? THEN sleep_minutes END),
                AVG(CASE WHEN date > ? THEN stress_avg END),
                AVG(CASE WHEN date > ? THEN spo2_avg END),
                SUM(CASE WHEN date > ? AND sleep_minutes IS NOT NULL AND sleep_minutes < 360 THEN 1 ELSE 0 END),
                COUNT(CASE WHEN date > ? AND sleep_minutes IS NOT NULL THEN 1 END),
                AVG(CASE WHEN date > ? AND date <= ? THEN resting_hr END),
                AVG(CASE WHEN date > ? AND date <= ? THEN hrv END),
                AVG(CASE WHEN date > ? AND date <= ? THEN sleep_minutes END)
            FROM garmin_daily_metrics WHERE user_id = ?
        """, (window_start, window_start, window_start, window_start, window_start,
              window_start, window_start,
              prev_start, window_start, prev_start, window_start, prev_start, window_start,
              user_id))
        gm = c.fetchone() or (None,) * 10
        if any(v is not None for v in gm[:5]):
            cur_rhr, cur_hrv, cur_sleep, cur_stress, cur_spo2 = gm[0], gm[1], gm[2], gm[3], gm[4]
            short_nights, sleep_nights = gm[5] or 0, gm[6] or 0
            prev_rhr, prev_hrv, prev_sleep = gm[7], gm[8], gm[9]
            if cur_rhr is not None:
                line = f"- 静息心率：平均 {cur_rhr:.0f} 次/分"
                if prev_rhr is not None:
                    line += f"（上一周期 {prev_rhr:.0f}）"
                garmin_bullets.append(line)
            if cur_hrv is not None:
                line = f"- HRV（心率变异度）：平均 {cur_hrv:.0f} ms"
                if prev_hrv is not None:
                    trend = '上升' if cur_hrv > prev_hrv else ('下降' if cur_hrv < prev_hrv else '持平')
                    line += f"（上一周期 {prev_hrv:.0f}，{trend}）"
                garmin_bullets.append(line)
            if cur_sleep is not None:
                line = f"- 睡眠：平均 {cur_sleep / 60:.1f} 小时/晚"
                if sleep_nights:
                    line += f"，其中不足 6 小时的有 {int(short_nights)} 晚（共 {int(sleep_nights)} 晚）"
                if prev_sleep is not None:
                    line += f"（上一周期 {prev_sleep / 60:.1f} 小时/晚）"
                garmin_bullets.append(line)
            if cur_stress is not None:
                garmin_bullets.append(f"- 压力（手表估测）：日均值 {cur_stress:.0f}")
            if cur_spo2 is not None:
                garmin_bullets.append(f"- 血氧：平均 {cur_spo2:.0f}%")

        # 低频检查是历史基线，不属于上面的日常记录窗口；放在固定查询之后执行。
        baseline_bullets = _long_term_baseline_bullets(c, user_id)

        # AI 提示词：喂真实统计结果，要求固定骨架，禁止编造
        glucose_on = settings.is_glucose_module_enabled(user_id)
        adherence_line = f"- 服药依从性: {adherence_summary}（按计划应服 {adherence_expected} 次，实服 {adherence_taken} 次）" if adherence_summary else ""
        if glucose_on:
            role = "你是一位资深的糖尿病管理专家和全科医生。"
            data_sections = "\n".join([
                "## 1. 血糖数据",
                *glucose_bullets,
                "## 2. 血压",
                *bp_bullets,
                "## 3. 运动",
                *exercise_bullets,
                "## 4. 饮食",
                *diet_bullets,
                "## 5. 体重",
                *weight_bullets,
                "## 6. 用药（长期基线，相对稳定）",
                *(["- " + med for med in med_lines] or ["- 未登记任何用药"]),
                *([adherence_line] if adherence_line else []),
                "## 6b. 临时用药与近期新增（重点关注的变量）",
                *((temp_med_bullets + new_plan_bullets) or ["- 窗口内没有临时用药，也没有新加的处方"]),
                "## 7. 与上一周期对比",
                *prev_bullets,
                "## 8. 生理指标（Garmin 手表）",
                *(garmin_bullets or ["- 未绑定 Garmin 或无同步数据"]),
                *(["## 9. 体检与骨密度基线（最近一次，不受上述天数限制）", *baseline_bullets] if baseline_bullets else []),
                "## 10. 用户" if baseline_bullets else "## 9. 用户",
                *( ["- " + " · ".join(user_bullets)] if user_bullets else ["- 性别年龄未知"] ),
            ])
        else:
            # 非血糖用户：通用全科医生角色，章节按有数据的模块动态生成
            role = "你是一位资深的全科医生和健康管理专家。"
            available_sections = []
            if bp_records:
                available_sections.append(("血压", bp_bullets))
            if exercise_records:
                available_sections.append(("运动", exercise_bullets))
            if diet_records:
                available_sections.append(("饮食", diet_bullets))
            if weight_records:
                available_sections.append(("体重", weight_bullets))
            if medications or adherence_records:
                med_sec = ["- " + med for med in med_lines] + ([adherence_line] if adherence_line else [])
                variable_sec = temp_med_bullets + new_plan_bullets
                if variable_sec:
                    med_sec.append("临时用药与近期新增（重点）：")
                    med_sec.extend(variable_sec)
                available_sections.append(("用药", med_sec or [med_summary]))
            if any(v for v in (prev_glucose_count, prev_bp_count, prev_exercise_count, prev_diet_count)):
                available_sections.append(("与上一周期对比", prev_bullets))
            if garmin_bullets:
                available_sections.append(("生理指标（Garmin 手表）", garmin_bullets))
            if baseline_bullets:
                available_sections.append(("体检与骨密度基线（最近一次，不受上述天数限制）", baseline_bullets))
            numbered = []
            for i, (name, bullets) in enumerate(available_sections, start=1):
                numbered.append(f"## {i}. {name}")
                numbered.extend(bullets)
            data_sections = "\n".join(numbered) or "（近几天暂无已启用模块的健康记录）"

        prompt = f"""{role}下面是系统从用户本人记录里统计好的真实数据摘要（近 {days} 天）。写报告时严格遵守：
- 只依据这些数据下结论；没给出的信息不要编造；数据量很少时明确说「记录少，仅供参考」
- 不要写「我仔细审阅了您的全部记录」这类与事实不符的话——你只看到了下面这份摘要
- 长期用药只是背景；「临时用药与近期新增」才是要重点评估的变化——逐条看相互作用和是否需要复诊
- 体检与骨密度基线是更早的检查结果，只能说「既往／上次检查」，不得描述为近 {days} 天新发生，也不得自行下诊断
- 说人话：面向老年人，短句，不堆专业术语

{data_sections}

输出格式（严格遵守，只有以下四个小节）：
# 近{days}天综合健康分析
## 现状
（一句话，不超过 60 字）
## 分项评估
（只评估上面有数据的维度；每项「数值 + 一句人话点评」）
## 改进建议
（正好 3 条，每条以 "- " 开头，是一条具体、本周就能做的事，不说「注意休息」这类空话）
## 综合得分
综合健康得分: NN
得分理由:（一句话，说明分主要扣在哪、好在哪）"""

        ai_response = call_ai(prompt, task_type='report')

        # 去除 AI 返回的 ```markdown ... ``` 包裹
        ai_response = re.sub(r'^```(?:markdown|md)?\s*\n?', '', ai_response, flags=re.IGNORECASE)
        ai_response = re.sub(r'\n?```\s*$', '', ai_response)

        # 解析得分：多模式兜底，抓不到就存 NULL，不默认填分
        score = _extract_health_score(ai_response)
        # 解析建议条目入库（卡片「本次建议」直接展示；旧记录在读取侧用 parse_recommendations_from_report 兜底）
        recommendations = parse_recommendations_from_report(ai_response, limit=3)

        # 保存记录
        c.execute("""
            INSERT INTO health_analyses
            (analysis_date, health_score, glucose_summary, blood_pressure_summary, exercise_summary,
             medication_summary, recommendations, full_analysis, is_auto_generated, user_id, days)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (today_str, score, glucose_summary, bp_summary, exercise_summary, med_summary, json.dumps(recommendations, ensure_ascii=False), ai_response, 1 if is_auto else 0, user_id, days))
        db.commit()

        return {
            "success": True,
            "analysis_id": c.lastrowid,
            "result": ai_response,
            "score": score,
            "recommendations": recommendations
        }
    except Exception as e:
        traceback.print_exc()
        err_text = str(e).lower()
        error_type = 'analysis_failed'
        details = {}
        if '429' in err_text or 'quota' in err_text or 'rate limit' in err_text:
            error_type = 'quota_exceeded'
            # 尝试从错误信息中提取等待秒数
            wait_match = re.search(r'(\d+)\s*秒', str(e))
            if wait_match:
                details['retry_after'] = int(wait_match.group(1))
            else:
                details['retry_after'] = 60
        return {"success": False, "error": str(e), "error_type": error_type, "details": details}

def auto_trigger_health_analysis(db, user_id=1):
    """
    自动触发健康分析。
    """
    return generate_health_analysis(db, user_id, is_auto=True, days=7)
