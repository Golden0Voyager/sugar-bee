import base64
import contextlib
import io
import traceback

import pandas as pd
from flask import Blueprint, jsonify, redirect, request, send_file, url_for

import settings
from glucose_parser import parse_glucose_input, split_by_emoji
from services import link_prediction_to_real_record
from user_manager import UserManager
from utils.auth import login_or_token_required, login_required
from utils.db import get_db
from utils.responses import api_error, api_success
from utils.sql_dialect import date_format_sql, interval_sql
from utils.timezone import timestamp_str as app_timestamp_str
from utils.timezone import today as app_today

user_manager = UserManager()
bp_records = Blueprint('records', __name__)


def _is_truthy(value) -> bool:
    """Interpret common API truthy values without changing existing payload shape."""
    if isinstance(value, str):
        return value.strip().lower() in {'1', 'true', 'yes', 'on'}
    return bool(value)


def _optional_float(value):
    """可选数值字段(体成分)归一化:None/空串保持 None,其余转 float,转不动也回 None。

    form 分支拿到的是字符串,直接参与范围比较会 TypeError,而校验函数绝不能抛异常。
    """
    if value is None or value == '':
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _sync_profile_weight_from_latest(db, user_id):
    """把个人设置体重同步为该用户时间最新的一条实际体重记录。

    体重档案会影响 BMI/BMR 与基础代谢等计算，因此必须是「最新测量值」，
    不能被补录的历史记录反向覆盖。没有任何体重记录时不改动用户手填档案。
    """
    if not user_id:
        return
    try:
        c = db.cursor()
        c.execute("""
            SELECT weight FROM records
            WHERE user_id = ? AND weight IS NOT NULL AND weight > 0
            ORDER BY timestamp DESC
            LIMIT 1
        """, (user_id,))
        row = c.fetchone()
        if row and row[0] is not None:
            user_manager.update_user_profile_partial(user_id, {'weight': float(row[0])})
    except Exception:
        # 档案同步失败不能回滚真实测量记录。
        pass


# 保留操作词黑名单:这些「动作词」绝不是合法记录类型。2026-10-28 事故——AI 助手
# 没有删除工具,把「删除刚才那条」伪装成 type='delete' 的记录写入,数值校验只看范围,
# 垃圾数据直接落库。类型必须在写入前做硬校验。
RESERVED_RECORD_TYPES = frozenset({
    'delete', 'remove', 'update', 'del', 'drop', 'clear',
    'none', 'null', 'test', '测试',
})


def _invalid_record_type(r_type) -> str | None:
    """记录类型硬校验:返回错误信息,None 表示合法。与 writer MCP 的同名函数保持一致。"""
    if not isinstance(r_type, str) or not r_type.strip():
        return "记录类型不能为空"
    if r_type.strip().lower() in RESERVED_RECORD_TYPES:
        return f"'{r_type}' 是保留操作词,不是合法记录类型"
    if len(r_type) > 20:
        return f"记录类型过长({len(r_type)} 字符,上限 20)"
    return None


def _validate_record_data(r: dict) -> list[str]:
    """校验单条记录的数据范围，返回警告信息列表（空列表表示无警告）。"""
    warnings: list[str] = []
    r.get('type', '')

    # 血压校验
    systolic = r.get('systolic_pressure')
    diastolic = r.get('diastolic_pressure')
    if systolic and diastolic:
        if systolic < 60 or systolic > 250:
            warnings.append(f"收缩压 {systolic} 超出正常范围（60-250）")
        if diastolic < 40 or diastolic > 180:
            warnings.append(f"舒张压 {diastolic} 超出正常范围（40-180）")
        if systolic <= diastolic:
            warnings.append(f"收缩压（{systolic}）不应小于等于舒张压（{diastolic}）")

    # 血氧校验
    spo2 = r.get('spo2')
    if spo2 is not None and (spo2 < 90 or spo2 > 100):
        warnings.append(f"血氧饱和度 {spo2}% 超出正常范围（90-100%），可能被误填")

    # 脉搏/心率校验
    pulse = r.get('pulse_rate')
    if pulse is not None and (pulse < 30 or pulse > 220):
        warnings.append(f"脉搏 {pulse} 超出正常范围（30-220）")

    # 血糖校验（仅血糖记录）
    value = r.get('value')
    if value and value > 0 and not systolic and not r.get('weight') and (value < 1.0 or value > 33.3):
        warnings.append(f"血糖值 {value} 超出正常范围（1.0-33.3 mmol/L）")

    # 体重校验
    weight = r.get('weight')
    if weight and weight > 0 and (weight < 20.0 or weight > 300.0):
        warnings.append(f"体重 {weight} 超出正常范围（20-300 kg）")

    # 体成分校验(字段名随 BODY_COMP_FIELDS 走,缺失/None 不产警告)
    body_comp_ranges = {
        'body_fat_rate': ('体脂率', 3, 60),
        'body_fat_mass': ('体脂量', 0.5, 100),
        'muscle_mass': ('肌肉量', 1, 100),
        'skeletal_muscle_mass': ('骨骼肌量', 0.5, 60),
        'protein_mass': ('蛋白量', 0.5, 30),
        'visceral_fat': ('内脏脂肪', 1, 30),
        'basal_metabolism': ('基础代谢', 500, 4000),
    }
    for field in settings.BODY_COMP_FIELDS:
        value = r.get(field)
        if value is None:
            continue
        bounds = body_comp_ranges.get(field)
        if bounds is None:
            # 字段进了 BODY_COMP_FIELDS 但这里没有区间 -> 降级为「不警告」,
            # 绝不能让每次写记录都 500
            continue
        label, low, high = bounds
        if value < low or value > high:
            warnings.append(f"{label} {value} 超出正常范围({low}-{high})")

    return warnings

def get_user_stats(db, user_id=None):
    if not user_id:
        return {}
    stats = {}
    try:
        c = db.cursor()
        # 1. Avg Fasting (Last 30 days)
        c.execute(f"""
            SELECT AVG(value) FROM records
            WHERE user_id = ?
            AND type LIKE '%空腹%'
            AND type NOT LIKE '%血压%'
            AND systolic_pressure IS NULL
            AND is_predicted = 0
            AND timestamp > {interval_sql(30)}
        """, (user_id,))
        row = c.fetchone()
        stats['avg_fasting'] = round(row[0], 1) if row and row[0] else '未知'

        # 2. Avg Post-meal (Last 30 days)
        c.execute(f"""
            SELECT AVG(value) FROM records
            WHERE user_id = ?
            AND type LIKE '%餐后%'
            AND type NOT LIKE '%血压%'
            AND systolic_pressure IS NULL
            AND is_predicted = 0
            AND timestamp > {interval_sql(30)}
        """, (user_id,))
        row = c.fetchone()
        stats['avg_postmeal'] = round(row[0], 1) if row and row[0] else '未知'

        # 3. Last record
        c.execute("""SELECT value, type FROM records
            WHERE user_id = ? AND is_predicted = 0
            AND value > 0 AND systolic_pressure IS NULL
            AND type NOT LIKE '%血压%'
            AND type NOT IN ('跑步', '运动', '体重记录', '体重')
            ORDER BY timestamp DESC LIMIT 1""", (user_id,))
        row = c.fetchone()
        if row:
            stats['last_value'] = row[0]
            stats['last_type'] = row[1]
        else:
            stats['last_value'] = '未知'
            stats['last_type'] = ''

    except Exception as e:
        print(f"Stats error: {e}")
    return stats

@bp_records.route('/add', methods=['POST'])
@login_or_token_required
def add_record():
    try:
        # Support both form data and JSON
        if request.is_json:
            data = request.json
            value = data.get('value', 0)
            unit = data.get('unit', 'mmol/L')
            r_type = data.get('type')
            notes = data.get('notes', '')
            timestamp = data.get('timestamp')
            calories = data.get('calories', 0)
            diet_analysis = data.get('diet_analysis', '')
            is_predicted = data.get('is_predicted', 0)
            upsert = data.get('upsert', False)
            # 「其他时间」随手记的血糖（前端 _adhoc 入口）：同一天可以有多条「临时」记录，
            # 不走「同类型同日只许一条」的重复检查。只给这个入口用，AI 解析 / MCP / 批量导入仍严格。
            ad_hoc = data.get('ad_hoc', False)
            distance = data.get('distance')
            duration = data.get('duration')
            heart_rate = data.get('heart_rate')
            systolic_pressure = data.get('systolic_pressure')
            diastolic_pressure = data.get('diastolic_pressure')
            pulse_rate = data.get('pulse_rate')
            spo2 = data.get('spo2')
            carbs_grams = data.get('carbs_grams')
            gi_value = data.get('gi_value')
            weight = data.get('weight')
            bmi = data.get('bmi')
            vo2max = data.get('vo2max')
            max_heart_rate = data.get('max_heart_rate')
            steps = data.get('steps')
            pace = data.get('pace')
            max_pace = data.get('max_pace')
            cadence = data.get('cadence')
            # 体成分 7 项(Task 1 已加列),字段清单以 settings.BODY_COMP_FIELDS 为唯一来源
            body_comp = {field: data.get(field) for field in settings.BODY_COMP_FIELDS}
        else:
            value = request.form.get('value')
            unit = request.form.get('unit')
            r_type = request.form.get('type')
            notes = request.form.get('notes')
            timestamp = request.form.get('timestamp')

            # Validation
            if value is None or value == '':
                return "Value is required", 400

            # Optional fields
            calories = request.form.get('calories', 0)
            diet_analysis = request.form.get('diet_analysis', '')
            is_predicted = request.form.get('is_predicted', 0)
            upsert = request.form.get('upsert', False)
            ad_hoc = request.form.get('ad_hoc', False)
            distance = request.form.get('distance')
            duration = request.form.get('duration')
            heart_rate = request.form.get('heart_rate')
            systolic_pressure = request.form.get('systolic_pressure')
            diastolic_pressure = request.form.get('diastolic_pressure')
            pulse_rate = request.form.get('pulse_rate')
            spo2 = request.form.get('spo2')
            carbs_grams = request.form.get('carbs_grams')
            gi_value = request.form.get('gi_value')
            weight = request.form.get('weight')
            bmi = request.form.get('bmi')
            vo2max = request.form.get('vo2max')
            max_heart_rate = request.form.get('max_heart_rate')
            steps = request.form.get('steps')
            pace = request.form.get('pace')
            max_pace = request.form.get('max_pace')
            cadence = request.form.get('cadence')
            body_comp = {field: request.form.get(field) for field in settings.BODY_COMP_FIELDS}

        # 体成分:JSON 给数值、form 给字符串,统一成 float/None 再交给校验与 INSERT
        body_comp = {field: _optional_float(v) for field, v in body_comp.items()}

        # 类型硬校验:拒绝 delete/update 这类保留操作词(历史事故:AI 伪造删除记录)
        type_error = _invalid_record_type(r_type)
        if type_error:
            if request.is_json:
                return api_error(type_error, status_code=400, error_type="invalid_type")
            return type_error, 400

        # 使用当前 session 用户，不轻信前端传入的 user_id
        current_user_id = user_manager.get_current_user_id()
        if not current_user_id:
            if request.is_json:
                return api_error("未登录或会话已过期", status_code=401)
            return redirect(url_for('auth.login'))

        if weight and not bmi:
            with contextlib.suppress(ValueError, TypeError):
                bmi = settings.calculate_bmi(float(weight), user_id=current_user_id)

        # Handle empty timestamp (default to now)
        if not timestamp:
            timestamp = app_timestamp_str()

        if 'T' in timestamp:
            timestamp = timestamp.replace('T', ' ')
            if len(timestamp) == 16: # Missing seconds
                timestamp += ':00'

        db = get_db()
        c = db.cursor()

        # === 重复记录检测 ===
        dup = None
        if systolic_pressure and diastolic_pressure:
            # 血压：同用户、同数值、3 分钟内
            c.execute("""SELECT id, timestamp, systolic_pressure, diastolic_pressure, pulse_rate
                FROM records WHERE user_id = ? AND systolic_pressure = ? AND diastolic_pressure = ?
                AND timestamp BETWEEN datetime(?, '-3 minutes') AND datetime(?, '+3 minutes')
                LIMIT 1""",
                (current_user_id, systolic_pressure, diastolic_pressure, timestamp, timestamp))
            dup = c.fetchone()
            if dup:
                return api_error(
                    f"3 分钟内已有相同血压记录 (ID: {dup['id']}, 时间: {dup['timestamp']})",
                    status_code=409, error_type="duplicate",
                )
        elif weight:
            # 体重：同用户、同数值、3 分钟内
            c.execute("""SELECT id, timestamp, weight
                FROM records WHERE user_id = ? AND weight = ?
                AND timestamp BETWEEN datetime(?, '-3 minutes') AND datetime(?, '+3 minutes')
                LIMIT 1""",
                (current_user_id, weight, timestamp, timestamp))
            dup = c.fetchone()
            if dup:
                return api_error(
                    f"3 分钟内已有相同体重记录 (ID: {dup['id']}, 时间: {dup['timestamp']})",
                    status_code=409, error_type="duplicate",
                )
        elif (value and float(value) > 0 and not _is_truthy(is_predicted)
              and not (r_type == '临时' and _is_truthy(ad_hoc))):
            # 血糖：同用户、同类型、同一天；只有「临时 + ad_hoc」的随手记录可跳过
            c.execute("""SELECT id, timestamp, value
                FROM records WHERE user_id = ? AND type = ? AND date(timestamp) = date(?)
                AND is_predicted = 0 AND value > 0 AND systolic_pressure IS NULL AND weight IS NULL
                LIMIT 1""",
                (current_user_id, r_type, timestamp))
            dup = c.fetchone()
            if dup:
                if _is_truthy(upsert):
                    payload_dict = {
                        'type': r_type, 'value': value, 'systolic_pressure': systolic_pressure,
                        'diastolic_pressure': diastolic_pressure, 'pulse_rate': pulse_rate,
                        'spo2': spo2, 'weight': weight, 'heart_rate': heart_rate,
                    }
                    warnings = _validate_record_data(payload_dict)

                    c.execute("""
                        UPDATE records
                        SET value = ?, unit = ?, type = ?, notes = ?, timestamp = ?,
                            calories = ?, diet_analysis = ?, is_predicted = 0,
                            carbs_grams = ?, gi_value = ?
                        WHERE id = ?
                    """, (
                        value, unit, r_type, notes, timestamp,
                        calories, diet_analysis, carbs_grams, gi_value,
                        dup['id'],
                    ))

                    try:
                        numeric_value = float(value) if value else 0
                        if numeric_value > 0 and r_type:
                            timestamp_str = str(timestamp) if timestamp else ""
                            record_date = timestamp_str[:10]
                            link_prediction_to_real_record(
                                db, dup['id'], current_user_id,
                                record_date, r_type, numeric_value, timestamp,
                            )
                            c.execute("""
                                UPDATE records
                                SET prediction_error = ? - value
                                WHERE user_id = ? AND verified_by_real_id = ? AND is_predicted = 1
                            """, (numeric_value, current_user_id, dup['id']))
                    except (ValueError, TypeError) as e:
                        print(f"Warning: Could not link prediction for record {dup['id']}: {e}")

                    db.commit()
                    resp_data = {"id": dup['id'], "updated": True}
                    if warnings:
                        resp_data["warnings"] = warnings
                    return api_success(data=resp_data, message="Record updated successfully")

                return api_error(
                    f"今日已有「{r_type}」记录 (ID: {dup['id']}, 值: {dup['value']}, 时间: {dup['timestamp']})",
                    status_code=409, error_type="duplicate",
                )

        # 数据范围校验（允许写入，但收集警告）
        payload_dict = {
            'type': r_type, 'value': value, 'systolic_pressure': systolic_pressure,
            'diastolic_pressure': diastolic_pressure, 'pulse_rate': pulse_rate,
            'spo2': spo2, 'weight': weight, 'heart_rate': heart_rate,
            **body_comp,
        }
        warnings = _validate_record_data(payload_dict)

        c.execute("""INSERT INTO records
                     (user_id, value, unit, type, notes, timestamp, calories, diet_analysis, is_predicted,
                      distance, duration, heart_rate, systolic_pressure, diastolic_pressure, pulse_rate,
                      carbs_grams, gi_value, weight, bmi, spo2, vo2max, max_heart_rate, steps,
                      pace, max_pace, cadence,
                      body_fat_rate, body_fat_mass, muscle_mass, skeletal_muscle_mass,
                      protein_mass, visceral_fat, basal_metabolism)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                             ?, ?, ?, ?, ?, ?, ?)
                     RETURNING id""",
                  (current_user_id, value, unit, r_type, notes, timestamp, calories, diet_analysis, is_predicted,
                   distance, duration, heart_rate, systolic_pressure, diastolic_pressure, pulse_rate,
                   carbs_grams, gi_value, weight, bmi, spo2, vo2max, max_heart_rate, steps,
                   pace, max_pace, cadence,
                   body_comp['body_fat_rate'], body_comp['body_fat_mass'], body_comp['muscle_mass'],
                   body_comp['skeletal_muscle_mass'], body_comp['protein_mass'],
                   body_comp['visceral_fat'], body_comp['basal_metabolism']))

        real_record_id = c.lastrowid

        db.commit()

        if weight:
            _sync_profile_weight_from_latest(db, current_user_id)

        # 在 commit 之后链接预测记录，避免 SQL 错误导致事务回滚
        try:
            numeric_value = float(value) if value else 0
            if not is_predicted and numeric_value > 0 and r_type:
                timestamp_str = str(timestamp) if timestamp else ""
                record_date = timestamp_str[:10]
                link_prediction_to_real_record(db, real_record_id, current_user_id, record_date, r_type, numeric_value, timestamp)
        except (ValueError, TypeError) as e:
            print(f"Warning: Could not link prediction for record {real_record_id}: {e}")

        if request.is_json:
            resp_data = {"id": real_record_id}
            if warnings:
                resp_data["warnings"] = warnings
            return api_success(data=resp_data, message="Record added successfully")
        return redirect(url_for('index'))
    except Exception as e:
        if request.is_json:
            return api_error(str(e), status_code=500, error_type="add_record_error")
        return f"Error adding record: {e}", 500

@bp_records.route('/parse_ai', methods=['POST'])
@login_or_token_required
def parse_ai():
    try:
        data = request.json
        text = data.get('text', '')
        images_b64 = data.get('images', [])
        mime_type = data.get('mime_type', 'image/jpeg')

        images_data = []
        if images_b64:
            for img_b64 in images_b64:
                image_data = base64.b64decode(img_b64.split(',')[-1])
                images_data.append(image_data)

        db = get_db()
        current_user_id = user_manager.get_current_user_id()

        # 检测是否含 emoji 用户标记
        has_emoji = any(e in text for e in settings.EMOJI_USER_MAP)

        if has_emoji:
            # 多用户模式：按 emoji 拆分，每段独立解析
            segments = split_by_emoji(text)
            results = []
            for seg in segments:
                uid = seg['user_id'] or current_user_id
                history_context = get_user_stats(db, uid)
                seg_results = parse_glucose_input(
                    seg['text'], history_context, images_data, mime_type, user_id=uid
                )
                for r in seg_results:
                    r['user_id'] = uid
                results.extend(seg_results)
        else:
            # 单用户模式（向后兼容）
            history_context = get_user_stats(db, current_user_id)
            results = parse_glucose_input(text, history_context, images_data, mime_type, user_id=current_user_id)

        try:
            c = db.cursor()
            for record in results:
                uid = record.get('user_id', current_user_id)
                if record.get('value') and record.get('value') > 0 and record.get('datetime'):
                    timestamp = record.get('datetime')
                    c.execute("""
                        SELECT value, notes FROM records
                        WHERE user_id = ?
                        AND {} = {}
                        AND is_predicted = 1
                        AND value > 0
                        AND systolic_pressure IS NULL
                        ORDER BY created_at DESC LIMIT 1
                    """.format(date_format_sql('timestamp', '%Y-%m-%d %H:%M'), date_format_sql('?', '%Y-%m-%d %H:%M')), (uid, timestamp))
                    existing_prediction = c.fetchone()
                    if existing_prediction:
                        record['predicted_value'] = existing_prediction[0]
                        record['prediction_source'] = 'database'
                    else:
                        record['prediction_source'] = 'ai_realtime'
        except Exception as e:
            print(f"Error matching predictions: {e}")

        return jsonify(results)
    except Exception as e:
        traceback.print_exc()
        return api_error(str(e), status_code=500, error_type="parse_ai_error")

@bp_records.route('/batch_add', methods=['POST'])
@login_or_token_required
def batch_add():
    try:
        data = request.json.get('records')
        conflict_resolution = request.json.get('conflict_resolution', 'ask')
        if not data:
            return api_error("No data provided")

        db = get_db()
        c = db.cursor()
        # 使用当前 session 用户，不轻信前端传入的 user_id；单条记录可带 user_id（多用户 emoji 模式）
        current_user_id = user_manager.get_current_user_id()
        if not current_user_id:
            return api_error("未登录或会话已过期", status_code=401)

        # Phase 1: Conflict Detection
        conflicts = []
        for idx, r in enumerate(data):
            if 'value' not in r or 'type' not in r:
                continue
            record_uid = r.get('user_id') or current_user_id
            is_pred = r.get('is_predicted', False)
            timestamp = r.get('datetime')

            if not timestamp or is_pred:
                continue

            existing = None
            if r.get('systolic_pressure') and r.get('diastolic_pressure'):
                # 血压：同用户、同数值、3 分钟内
                c.execute("""SELECT id, systolic_pressure, diastolic_pressure, timestamp FROM records
                    WHERE user_id = ? AND systolic_pressure = ? AND diastolic_pressure = ?
                    AND timestamp BETWEEN datetime(?, '-3 minutes') AND datetime(?, '+3 minutes')
                    LIMIT 1""",
                    (record_uid, r['systolic_pressure'], r['diastolic_pressure'], timestamp, timestamp))
                existing = c.fetchone()
            elif r.get('weight') and r['weight'] > 0:
                # 体重：同用户、同数值、3 分钟内
                c.execute("""SELECT id, weight, timestamp FROM records
                    WHERE user_id = ? AND weight = ?
                    AND timestamp BETWEEN datetime(?, '-3 minutes') AND datetime(?, '+3 minutes')
                    LIMIT 1""",
                    (record_uid, r['weight'], timestamp, timestamp))
                existing = c.fetchone()
            elif r.get('value', 0) > 0:
                # 血糖：同用户、同类型、同一天
                c.execute("""SELECT id, value, type, timestamp, notes FROM records
                    WHERE user_id = ? AND type = ? AND date(timestamp) = date(?)
                    AND is_predicted = 0 AND value > 0 AND systolic_pressure IS NULL AND weight IS NULL
                    LIMIT 1""",
                    (record_uid, r['type'], timestamp))
                existing = c.fetchone()

            if existing:
                conflicts.append({'index': idx, 'new_record': r, 'existing_record': dict(existing)})

        if conflicts and conflict_resolution == 'ask':
            return jsonify({'status': 'conflict', 'message': f'发现 {len(conflicts)} 条冲突', 'conflicts': conflicts, 'total_records': len(data)})

        # Phase 2: Validate + Insert
        inserted_records = []
        all_warnings: list[str] = []
        rejected: list[dict] = []
        weight_sync_user_ids: set[int] = set()
        for r in data:
            if 'value' not in r or 'type' not in r:
                continue
            record_uid = r.get('user_id') or current_user_id
            is_pred = 1 if r.get('is_predicted', False) else 0
            timestamp = r.get('datetime')
            r_type = r['type']

            # 类型硬校验:保留操作词直接拒收,不再落库(历史事故:AI 伪造 type='delete')
            type_error = _invalid_record_type(r_type)
            if type_error:
                rejected.append({'type': r_type, 'datetime': timestamp, 'reason': type_error})
                continue

            # 数据范围校验（允许写入，但收集警告）
            # 体成分先归一化成 float/None 再校验与落库(字符串直接比较会 TypeError)
            body_comp = {field: _optional_float(r.get(field)) for field in settings.BODY_COMP_FIELDS}
            warnings = _validate_record_data({**r, **body_comp})
            if warnings:
                label = r.get('type', '未知记录')
                all_warnings.append(f"[{label}] " + "; ".join(warnings))

            if timestamp:
                if is_pred:
                    c.execute("DELETE FROM records WHERE user_id = ? AND {} = {} AND type = ? AND is_predicted = 1".format(date_format_sql('timestamp', '%Y-%m-%d %H:%M'), date_format_sql('?', '%Y-%m-%d %H:%M')), (record_uid, timestamp, r_type))
                elif conflict_resolution == 'overwrite':
                    c.execute("DELETE FROM records WHERE user_id = ? AND {} = {} AND is_predicted = 0".format(date_format_sql('timestamp', '%Y-%m-%d %H:%M'), date_format_sql('?', '%Y-%m-%d %H:%M')), (record_uid, timestamp))
                elif conflict_resolution == 'skip':
                    continue

            # Cleanup pressure/weight
            systolic = r.get('systolic_pressure') or None
            diastolic = r.get('diastolic_pressure') or None
            weight = r.get('weight')
            bmi = r.get('bmi')
            if weight and not bmi:
                with contextlib.suppress(Exception):
                    bmi = settings.calculate_bmi(float(weight), user_id=record_uid)

            c.execute("""INSERT INTO records (user_id, value, unit, type, notes, timestamp, calories, diet_analysis, is_predicted,
                                            distance, duration, heart_rate, max_heart_rate, systolic_pressure, diastolic_pressure,
                                            pulse_rate, weight, bmi, medication_name, steps, pace, max_pace, cadence, vo2max,
                                            spo2, carbs_grams, gi_value,
                                            body_fat_rate, body_fat_mass, muscle_mass, skeletal_muscle_mass,
                                            protein_mass, visceral_fat, basal_metabolism)
                          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                                  ?, ?, ?, ?, ?, ?, ?)
                          RETURNING id""",
                       (record_uid, r['value'], r.get('unit', 'mmol/L'), r_type, r.get('notes', ''), timestamp,
                        r.get('calories', 0), r.get('diet_analysis', ''), is_pred, r.get('distance'), r.get('duration'),
                        r.get('heart_rate'), r.get('max_heart_rate'), systolic, diastolic,
                        r.get('pulse_rate'), weight, bmi, r.get('medication_name'), r.get('steps'),
                        r.get('pace'), r.get('max_pace'), r.get('cadence'), r.get('vo2max'),
                        r.get('spo2'), r.get('carbs_grams'), r.get('gi_value'),
                        body_comp['body_fat_rate'], body_comp['body_fat_mass'], body_comp['muscle_mass'],
                        body_comp['skeletal_muscle_mass'], body_comp['protein_mass'],
                        body_comp['visceral_fat'], body_comp['basal_metabolism']))
            inserted_records.append({'id': c.lastrowid, 'is_pred': is_pred, 'value': r['value'], 'datetime': timestamp, 'type': r_type})
            if weight and weight > 0:
                weight_sync_user_ids.add(record_uid)

        db.commit()
        for uid in weight_sync_user_ids:
            _sync_profile_weight_from_latest(db, uid)
        response_data = {"inserted": len(inserted_records)}
        if all_warnings:
            response_data["warnings"] = all_warnings
        if rejected:
            response_data["rejected"] = rejected
        return api_success(data=response_data, message="Batch add successful")
    except Exception as e:
        traceback.print_exc()
        return api_error(str(e), status_code=500)

@bp_records.route('/delete/<int:id>', methods=['POST'])
@login_required
def delete(id):
    try:
        db = get_db()
        c = db.cursor()
        current_user_id = user_manager.get_current_user_id()
        c.execute("DELETE FROM records WHERE id = ? AND user_id = ?", (id, current_user_id))
        db.commit()
        _sync_profile_weight_from_latest(db, current_user_id)
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return api_success(message="Record deleted")
        return redirect(url_for('index'))
    except Exception as e:
        return api_error(str(e), status_code=500)

@bp_records.route('/record/<int:id>')
@login_required
def get_record(id):
    try:
        db = get_db()
        c = db.cursor()
        current_user_id = user_manager.get_current_user_id()
        c.execute("SELECT * FROM records WHERE id = ? AND user_id = ?", (id, current_user_id))
        row = c.fetchone()
        return jsonify(dict(row)) if row else (jsonify({"error": "Not found"}), 404)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@bp_records.route('/update/<int:id>', methods=['POST'])
@login_required
def update_record(id):
    try:
        data = request.json
        db = get_db()
        current_user_id = user_manager.get_current_user_id()
        c = db.cursor()
        c.execute("""UPDATE records SET
                     value=?, unit=?, type=?, notes=?, timestamp=?, calories=?, diet_analysis=?,
                     distance=?, duration=?, heart_rate=?, systolic_pressure=?, diastolic_pressure=?,
                     pulse_rate=?, carbs_grams=?, gi_value=?, weight=?, bmi=?, spo2=?,
                     vo2max=?, max_heart_rate=?, steps=?, pace=?, max_pace=?, cadence=?
                     WHERE id=? AND user_id=?""",
                  (data.get('value'), data.get('unit'), data.get('type'), data.get('notes'), data.get('timestamp'),
                   data.get('calories'), data.get('diet_analysis'),
                   data.get('distance'), data.get('duration'), data.get('heart_rate'),
                   data.get('systolic_pressure'), data.get('diastolic_pressure'),
                   data.get('pulse_rate'), data.get('carbs_grams'), data.get('gi_value'),
                   data.get('weight'), data.get('bmi'), data.get('spo2'),
                   data.get('vo2max'), data.get('max_heart_rate'), data.get('steps'),
                   data.get('pace'), data.get('max_pace'), data.get('cadence'),
                   id, current_user_id))
        db.commit()
        _sync_profile_weight_from_latest(db, current_user_id)
        return api_success(message="Updated")
    except Exception as e:
        return api_error(str(e), status_code=500)

@bp_records.route('/export')
@login_required
def export():
    try:
        db = get_db()
        current_user_id = user_manager.get_current_user_id()
        c = db.cursor()
        c.execute("SELECT * FROM records WHERE user_id = ? ORDER BY timestamp DESC", (current_user_id,))
        columns = [desc[0] for desc in c.description]
        rows = c.fetchall()
        df = pd.DataFrame(rows, columns=columns)
        buffer = io.BytesIO()
        df.to_csv(buffer, index=False, encoding='utf-8-sig')
        buffer.seek(0)
        return send_file(buffer, as_attachment=True, download_name=f"health_records_{app_today().strftime('%Y%m%d')}.csv", mimetype='text/csv')
    except Exception as e:
        print(f"Export error: {e}")
        return "导出失败，请稍后再试", 500

TIMESTAMP_COLUMNS = (
    'timestamp', '时间', '血糖时间', '测量时间', 'datetime', '日期时间', 'Date Time', 'Time',
)
VALUE_COLUMNS = (
    'value', '血糖值', '血糖值 mmol/L', '数值', '血糖', 'Glucose', 'CGM值', 'mg/dL', 'mmol/L',
)
TYPE_COLUMNS = ('type', '类型', '测量类型')
NOTE_COLUMNS = ('notes', '备注', '说明')


def _find_import_column(columns: list[str], aliases: tuple[str, ...]) -> str | None:
    """按白名单找到第一个匹配的列名，支持列名首尾有多余空格。"""
    normalized = {str(column).strip(): str(column).strip() for column in columns}
    for alias in aliases:
        if alias in normalized:
            return alias
    return None


def _normalize_import_timestamp(value) -> str | None:
    """把导入文件中的时间统一成 records.timestamp 使用的格式。"""
    if pd.isna(value):
        return None
    parsed = pd.to_datetime(value, errors='coerce')
    if pd.isna(parsed):
        return None
    return parsed.strftime('%Y-%m-%d %H:%M:%S')


def _normalize_import_value(value) -> float | None:
    """把设备导出的数字文本统一为 float；空值和无法解析的值都不是合法血糖。"""
    if pd.isna(value):
        return None
    try:
        return float(str(value).strip().replace(',', ''))
    except (TypeError, ValueError):
        return None


def _normalize_import_text(value) -> str | None:
    if pd.isna(value):
        return None
    text = str(value).strip()
    return text or None


@bp_records.route('/import', methods=['POST'])
@login_required
def import_csv():
    try:
        file = request.files.get('file')
        if not file:
            return api_error("No file")
        df = (
            pd.read_csv(file, encoding='utf-8-sig')
            if file.filename.lower().endswith('.csv')
            else pd.read_excel(file)
        )

        timestamp_column = _find_import_column(list(df.columns), TIMESTAMP_COLUMNS)
        value_column = _find_import_column(list(df.columns), VALUE_COLUMNS)
        detected_columns = ', '.join(str(column) for column in df.columns)
        if not timestamp_column or not value_column:
            return api_error(
                f"无法识别时间列或血糖值列（检测到：{detected_columns or '无列名'}），"
                "请检查导出文件格式",
                status_code=400,
                error_type="invalid_columns",
            )

        is_cgm = request.form.get('mode', 'normal').strip().lower() == 'cgm'
        source_unit = request.form.get('unit', 'mmol/L').strip().lower()
        convert_to_mmol = source_unit == 'mg/dl'
        type_column = None if is_cgm else _find_import_column(list(df.columns), TYPE_COLUMNS)
        note_column = _find_import_column(list(df.columns), NOTE_COLUMNS)
        if not is_cgm and not type_column:
            return api_error(
                f"普通模式需要测量类型列（检测到：{detected_columns}）",
                status_code=400,
                error_type="invalid_columns",
            )

        db = get_db()
        c = db.cursor()
        current_user_id = user_manager.get_current_user_id()
        imported = 0
        skipped = 0
        for _, row in df.iterrows():
            timestamp = _normalize_import_timestamp(row[timestamp_column])
            value = _normalize_import_value(row[value_column])
            if not timestamp or value is None or value <= 0:
                skipped += 1
                continue
            if convert_to_mmol:
                value = round(value / 18.0, 2)

            record_type = 'CGM' if is_cgm else _normalize_import_text(row[type_column])
            if not record_type or _invalid_record_type(record_type):
                skipped += 1
                continue
            if _validate_record_data({'value': value, 'type': record_type}):
                skipped += 1
                continue

            c.execute(
                "SELECT id FROM records WHERE user_id=? AND value=? AND type=? AND timestamp=?",
                (current_user_id, value, record_type, timestamp),
            )
            if c.fetchone():
                skipped += 1
                continue

            notes = (_normalize_import_text(row[note_column]) if note_column else None) or ''
            c.execute(
                "INSERT INTO records (user_id, value, unit, type, notes, timestamp) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (current_user_id, value, 'mmol/L', record_type, notes, timestamp),
            )
            imported += 1
        db.commit()
        msg = f"导入 {imported} 条"
        if skipped:
            msg += f"，跳过 {skipped} 条无效或重复数据"
        return api_success(data={"imported": imported, "skipped": skipped}, message=msg)
    except Exception as e:
        return api_error(str(e), status_code=500)


@bp_records.route('/preview_import', methods=['POST'])
@login_required
def preview_import():
    """预览导入文件内容，返回前几行数据和列名"""
    try:
        if 'file' not in request.files:
            return api_error("没有上传文件", error_type="upload_error")

        file = request.files['file']
        if file.filename == '':
            return api_error("没有选择文件", error_type="upload_error")

        if file.filename.endswith(('.xlsx', '.xls')):
            df = pd.read_excel(file, nrows=10)
        else:
            df = pd.read_csv(file, encoding='utf-8-sig', nrows=10)

        return api_success(data={
            "columns": list(df.columns),
            "rows": df.fillna('').to_dict('records'),
            "total_preview": len(df)
        })
    except Exception as e:
        return api_error(str(e), status_code=500, error_type="preview_error")
