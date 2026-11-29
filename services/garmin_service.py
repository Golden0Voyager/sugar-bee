"""
Garmin Connect 同步服务（多用户）

- 每个应用用户在设置页绑定自己的 Garmin 账号，绑定关系存 garmin_bindings 表
- Token 按用户分目录持久化：.garmin_tokens/user_<id>/garmin_tokens.json，互不覆盖
- 只存 token 不存密码；解绑只删本人的绑定与 token
- 老配置（GARMIN_USER_ID + 全局 garmin_tokens.json）自动登记为绑定，平滑迁移
- 同步按 external_id + source='garmin' + user_id 去重，数据只进本人账号
"""
import contextlib
import os
import time
import traceback
from datetime import date as _date
from datetime import timedelta

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

from services.gcs_sync import sync_file_from_gcs
from utils.db import get_raw_conn, put_raw_conn
from utils.timezone import today as app_today

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_DIR = os.environ.get('GARMIN_TOKEN_DIR', os.path.join(_PROJECT_ROOT, '.garmin_tokens'))
TOKEN_GCS_PATH = 'garmin_tokens/garmin_tokens.json'


def _ensure_token_from_gcs():
    """本地 Garmin token 缺失时，尝试从 GCS 恢复。"""
    token_file = os.path.join(TOKEN_DIR, 'garmin_tokens.json')
    if os.path.isfile(token_file):
        return True
    try:
        sync_file_from_gcs(TOKEN_GCS_PATH, token_file)
    except Exception as e:
        print(f'[Garmin] 从 GCS 恢复 token 失败: {e}')
        return False
    return os.path.isfile(token_file)


def _patch_garmin_timeout():
    """Monkey-patch garminconnect client 默认超时从 15s 到 30s。"""
    try:
        from garminconnect.client import Client
        orig_run_request = Client._run_request

        def _run_request_patched(self, method, path, **kwargs):
            if 'timeout' not in kwargs:
                kwargs['timeout'] = 30
            return orig_run_request(self, method, path, **kwargs)

        Client._run_request = _run_request_patched
        print('[Garmin] API 默认超时已调整为 30s')
    except Exception as e:
        print(f'[Garmin] 调整 API 超时时失败: {e}')


_patch_garmin_timeout()


# Garmin typeKey → 蜜蜂控糖 type 字符串（中文）
@contextlib.contextmanager
def _no_proxy():
    """临时清除代理环境变量，避免终端代理干扰 Garmin 直连。"""
    proxy_keys = [
        'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
        'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
    ]
    saved = {}
    for key in proxy_keys:
        if key in os.environ:
            saved[key] = os.environ.pop(key)
    try:
        yield
    finally:
        for key, value in saved.items():
            os.environ[key] = value


TYPE_MAP = {
    'running': '跑步',
    'treadmill_running': '跑步',
    'trail_running': '跑步',
    'walking': '走路',
    'hiking': '走路',
    'casual_walking': '走路',
    'cycling': '骑行',
    'road_biking': '骑行',
    'indoor_cycling': '骑行',
    'mountain_biking': '骑行',
    'swimming': '游泳',
    'lap_swimming': '游泳',
    'open_water_swimming': '游泳',
    'strength_training': '健身',
    'indoor_cardio': '健身',
    'fitness_equipment': '健身',
    'yoga': '健身',
}


def _legacy_user_id():
    """老配置：环境变量指定的单账户用户。未配置返回 0。"""
    return int(os.environ.get('GARMIN_USER_ID', 0) or 0)


def _legacy_token_file():
    return os.path.join(TOKEN_DIR, 'garmin_tokens.json')


def _user_token_dir(user_id):
    """每个用户独立的 token 目录，互不覆盖。"""
    return os.path.join(TOKEN_DIR, f'user_{int(user_id)}')


def _resolve_token_dir(user_id):
    """优先用该用户自己的 token；老配置用户回落到全局 token 文件。"""
    per_user = _user_token_dir(user_id)
    if os.path.isfile(os.path.join(per_user, 'garmin_tokens.json')):
        return per_user
    if int(user_id) == _legacy_user_id():
        return TOKEN_DIR
    return per_user


def get_binding(user_id):
    """查用户的 Garmin 绑定关系，未绑定返回 None。"""
    conn = get_raw_conn()
    try:
        c = conn.cursor()
        c.execute('SELECT user_id, email, is_cn FROM garmin_bindings WHERE user_id = ?', (int(user_id),))
        row = c.fetchone()
        if not row:
            return None
        return {'user_id': row['user_id'], 'email': row['email'], 'is_cn': bool(row['is_cn'])}
    finally:
        put_raw_conn(conn)


def list_bindings():
    """全部 Garmin 绑定，供定时同步遍历。"""
    conn = get_raw_conn()
    try:
        c = conn.cursor()
        c.execute('SELECT user_id, email, is_cn FROM garmin_bindings ORDER BY user_id')
        return [
            {'user_id': r['user_id'], 'email': r['email'], 'is_cn': bool(r['is_cn'])}
            for r in c.fetchall()
        ]
    finally:
        put_raw_conn(conn)


def has_garmin_binding(user_id):
    """是否可同步：有绑定记录，或命中老配置（GARMIN_USER_ID + GARMIN_EMAIL）。"""
    if get_binding(user_id):
        return True
    return int(user_id) == _legacy_user_id() and bool(os.environ.get('GARMIN_EMAIL'))


def _account_for(user_id):
    """取登录所需 email/is_cn：绑定记录优先，老配置回落环境变量。"""
    binding = get_binding(user_id)
    if binding:
        return binding
    if int(user_id) == _legacy_user_id() and os.environ.get('GARMIN_EMAIL'):
        return {
            'user_id': int(user_id),
            'email': os.environ['GARMIN_EMAIL'],
            'is_cn': os.environ.get('GARMIN_IS_CN', '').lower() in ('1', 'true', 'yes'),
        }
    return None


def ensure_legacy_binding():
    """老配置一次性登记进 garmin_bindings，token 仍用全局文件，无需重登。"""
    uid = _legacy_user_id()
    email = os.environ.get('GARMIN_EMAIL')
    if not uid or not email or get_binding(uid):
        return
    if not os.path.isfile(_legacy_token_file()):
        return
    _upsert_binding(uid, email, os.environ.get('GARMIN_IS_CN', '').lower() in ('1', 'true', 'yes'))


def _upsert_binding(user_id, email, is_cn):
    conn = get_raw_conn()
    try:
        c = conn.cursor()
        # DELETE + INSERT 两步写，SQLite / PostgreSQL 行为一致，不依赖方言 UPSERT
        c.execute('DELETE FROM garmin_bindings WHERE user_id = ?', (int(user_id),))
        c.execute('INSERT INTO garmin_bindings (user_id, email, is_cn) VALUES (?, ?, ?)',
                  (int(user_id), email, bool(is_cn)))
        conn.commit()
    finally:
        put_raw_conn(conn)


def bind_account(user_id, email, password, is_cn=False):
    """用 Garmin 账号密码登录并把 token 存到该用户自己的目录，只存 token 不存密码。"""
    token_dir = _user_token_dir(user_id)
    os.makedirs(token_dir, exist_ok=True)
    with _no_proxy():
        client = Garmin(email=email, password=password, is_cn=bool(is_cn))
        try:
            client.login(token_dir)
        except GarminConnectAuthenticationError as e:
            raise RuntimeError(
                f'Garmin 认证失败：请检查账号密码；若账号开了二次验证，'
                f'请改用命令行 garmin_login.py --user-id {int(user_id)} 完成绑定（{e}）'
            ) from e
        except Exception as e:
            raise RuntimeError(f'Garmin 登录失败：{e}') from e
    _upsert_binding(user_id, email, is_cn)
    return {'user_id': int(user_id), 'email': email, 'is_cn': bool(is_cn)}


def unbind_account(user_id):
    """解绑：删绑定记录和该用户的 token，不影响其他用户。

    老环境变量是部署级配置，网页解绑无法停用它；明确拒绝以免下次自动绑回。
    """
    if int(user_id) == _legacy_user_id() and os.environ.get('GARMIN_EMAIL'):
        raise RuntimeError('当前 Garmin 由服务器旧配置管理；请先在服务器移除旧配置，再解绑')
    import shutil
    conn = get_raw_conn()
    try:
        c = conn.cursor()
        c.execute('DELETE FROM garmin_bindings WHERE user_id = ?', (int(user_id),))
        conn.commit()
    finally:
        put_raw_conn(conn)
    shutil.rmtree(_user_token_dir(user_id), ignore_errors=True)


# 设置页滑块的可选档位（天），与前端保持一致
SYNC_DAY_OPTIONS = (30, 60, 90, 180, 210, 240)
DEFAULT_SYNC_DAYS = 30


def get_sync_days(user_id):
    """读取该用户的同步天数：未设置/非法值回落到 30，越界夹到 30~240 并就近吸附档位。"""
    try:
        from user_manager import UserManager  # 延迟导入，避免与 app 初始化循环依赖
        cfg = UserManager().get_user_config(user_id) or {}
        raw = cfg.get('garmin_sync_days')
        days = int(raw) if raw else DEFAULT_SYNC_DAYS
    except Exception:
        days = DEFAULT_SYNC_DAYS
    days = max(SYNC_DAY_OPTIONS[0], min(SYNC_DAY_OPTIONS[-1], days))
    return min(SYNC_DAY_OPTIONS, key=lambda x: abs(x - days))


def _deep_get(obj, key):
    """在任意嵌套的 dict/list 里找第一个匹配 key 的值；找不到返回 None。
    Garmin 各接口返回形状随库版本/账号区域有差异，用它做容错提取。"""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _deep_get(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _deep_get(v, key)
            if r is not None:
                return r
    return None


def _as_int(v):
    try:
        return int(round(float(v))) if v is not None else None
    except (TypeError, ValueError):
        return None


def _seconds_to_minutes(v):
    v = _as_int(v)
    return int(v // 60) if v is not None and v > 0 else None


@contextlib.contextmanager
def _ignore_metric_failure():
    """单个指标失败可跳过；限流必须立即中止，避免继续请求加重限流。"""
    try:
        yield
    except GarminConnectTooManyRequestsError:
        raise
    except Exception:
        pass


def _record_metrics_sync_status(user_id, status, error=None, *, attempt=False, success=False):
    """持久化同步结果；状态记录失败不能反过来中断 Garmin 数据同步。"""
    conn = None
    try:
        conn = get_raw_conn()
        c = conn.cursor()
        c.execute("""
            INSERT INTO garmin_sync_states
                (user_id, status, last_attempt_at, last_success_at, last_error, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP,
                    CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE NULL END, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                status=excluded.status,
                last_attempt_at=CASE WHEN ? THEN CURRENT_TIMESTAMP
                                     ELSE garmin_sync_states.last_attempt_at END,
                last_success_at=CASE WHEN ? THEN CURRENT_TIMESTAMP
                                     ELSE garmin_sync_states.last_success_at END,
                last_error=excluded.last_error,
                updated_at=CURRENT_TIMESTAMP
        """, (user_id, status, bool(success), str(error or '')[:300] or None,
              bool(attempt), bool(success)))
        conn.commit()
    except Exception:
        if conn:
            with contextlib.suppress(Exception):
                conn.rollback()
    finally:
        if conn:
            put_raw_conn(conn)


def sync_daily_metrics(user_id, days=14, backfill=False):
    """同步身体数据并记录结果，登录失败也会留下可展示的重试状态。"""
    _record_metrics_sync_status(user_id, 'syncing', attempt=True)
    try:
        return _sync_daily_metrics(user_id, days=days, backfill=backfill)
    except Exception as exc:
        _record_metrics_sync_status(user_id, 'failed', exc)
        raise


def _sync_daily_metrics(user_id, days=14, backfill=False):
    """拉取近 N 天 Garmin 每日生理指标并逐日 upsert。

    - 增量从最后已同步的一天重拉；backfill=True 时重拉完整窗口
    - 单个指标失败置 None，整天全败才计入 failed，不阻塞活动同步
    """
    with _no_proxy():
        client = _get_client(user_id)
    end_date = app_today()
    start_date = end_date - timedelta(days=days)

    conn = get_raw_conn()
    c = conn.cursor()
    try:
        c.execute("SELECT MAX(date) FROM garmin_daily_metrics WHERE user_id=?", (user_id,))
        row = c.fetchone()
        last_synced = row[0] if row else None
        if last_synced and not backfill:
            with contextlib.suppress(ValueError):
                last_day = _date.fromisoformat(str(last_synced)[:10])
                if last_day > start_date:
                    start_date = last_day

        synced = failed = 0
        day = start_date
        while day <= end_date:
            day_str = day.isoformat()
            if day_str == end_date.isoformat() and not os.environ.get('GARMIN_SYNC_TODAY'):
                day += timedelta(days=1)
                continue
            day_values = {}
            with _ignore_metric_failure():
                rhr_raw = client.get_rhr_day(day_str)
                rhr_list = _deep_get(rhr_raw, 'WELLNESS_RESTING_HEART_RATE')
                if isinstance(rhr_list, list):
                    item = next((x for x in rhr_list
                                 if isinstance(x, dict) and x.get('calendarDate') == day_str), None)
                    if item is None:
                        item = next((x for x in rhr_list if isinstance(x, dict)), None)
                    rhr = item.get('value') if isinstance(item, dict) else None
                else:
                    rhr = _deep_get(rhr_raw, 'restingHeartRate')
                day_values['resting_hr'] = _as_int(rhr)
            with _ignore_metric_failure():
                day_values['hrv'] = _as_int(_deep_get(client.get_hrv_data(day_str), 'lastNightAvg'))
            with _ignore_metric_failure():
                sleep_data = client.get_sleep_data(day_str)
                day_values['sleep_minutes'] = _seconds_to_minutes(_deep_get(sleep_data, 'sleepTimeSeconds'))
                day_values['deep_sleep_minutes'] = _seconds_to_minutes(_deep_get(sleep_data, 'deepSleepSeconds'))
                day_values['light_sleep_minutes'] = _seconds_to_minutes(_deep_get(sleep_data, 'lightSleepSeconds'))
                day_values['rem_sleep_minutes'] = _seconds_to_minutes(_deep_get(sleep_data, 'remSleepSeconds'))
                day_values['awake_minutes'] = _seconds_to_minutes(_deep_get(sleep_data, 'awakeSleepSeconds'))
                sleep_scores = _deep_get(sleep_data, 'sleepScores')
                if isinstance(sleep_scores, dict):
                    day_values['sleep_score'] = _as_int(_deep_get(sleep_scores.get('overall', {}), 'value'))
            with _ignore_metric_failure():
                stress_raw = client.get_stress_data(day_str)
                stress = _deep_get(stress_raw, 'avgStressLevel')
                if stress is None:
                    stress = _deep_get(stress_raw, 'averageStressLevel')
                day_values['stress_avg'] = _as_int(stress)
            with _ignore_metric_failure():
                battery = client.get_body_battery(day_str)
                charged = _deep_get(battery, 'charged')
                if isinstance(charged, list):
                    charged = max((x for x in charged if x is not None), default=None)
                day_values['body_battery_high'] = _as_int(charged)
            with _ignore_metric_failure():
                spo2 = client.get_spo2_data(day_str)
                for k in ('averageSpO2', 'avgValue', 'averageSpo2', 'spo2Value'):
                    got = _deep_get(spo2, k)
                    if got is not None:
                        day_values['spo2_avg'] = _as_int(got)
                        break

            if day_values:
                cols = ', '.join(day_values.keys())
                ph = ', '.join(['?'] * (len(day_values) + 2))
                updates = ', '.join(f"{k}=excluded.{k}" for k in day_values)
                c.execute(
                    f"INSERT INTO garmin_daily_metrics (user_id, date, {cols}) VALUES ({ph}) "
                    f"ON CONFLICT(user_id, date) DO UPDATE SET {updates}, synced_at=CURRENT_TIMESTAMP",
                    (user_id, day_str, *day_values.values())
                )
                synced += 1
            else:
                failed += 1
            day += timedelta(days=1)
        conn.commit()
        status = 'failed' if failed and not synced else ('partial' if failed else 'success')
        error = f'{failed} 天未获取到身体数据' if failed else None
        _record_metrics_sync_status(user_id, status, error, success=synced > 0)
        return {'synced': synced, 'failed': failed,
                'from': start_date.isoformat(), 'to': end_date.isoformat()}
    except GarminConnectTooManyRequestsError:
        conn.rollback()
        raise RuntimeError("Garmin 请求过于频繁，稍后再试") from None
    except Exception:
        conn.rollback()
        raise
    finally:
        put_raw_conn(conn)


def get_metrics_sync_status(user_id, date_str):
    """给身体数据空卡提供明确状态，不向浏览器暴露上游异常原文。"""
    state = {'status': 'never', 'last_attempt_at': None, 'last_success_at': None}
    conn = None
    try:
        conn = get_raw_conn()
        c = conn.cursor()
        c.execute("""
            SELECT status, last_attempt_at, last_success_at
            FROM garmin_sync_states WHERE user_id = ?
        """, (user_id,))
        row = c.fetchone()
        if row:
            state = {'status': row[0], 'last_attempt_at': row[1], 'last_success_at': row[2]}
    except Exception:
        pass
    finally:
        if conn:
            put_raw_conn(conn)

    today_str = app_today().isoformat()
    last_success = str(state.get('last_success_at') or '').replace('T', ' ')
    last_attempt_day = str(state.get('last_attempt_at') or '')[:10]
    if date_str != today_str:
        empty_message = '这一天没有身体数据'
    elif state['status'] == 'syncing':
        empty_message = '正在同步，请稍候'
    elif state['status'] in ('failed', 'partial') and last_attempt_day == today_str:
        empty_message = '同步失败，请稍后重试'
    elif not os.environ.get('GARMIN_SYNC_TODAY') or last_attempt_day != today_str:
        empty_message = '等待今天同步'
    else:
        empty_message = '今天暂无身体数据'

    last_sync_label = ''
    if last_success:
        last_sync_label = f"最近同步 {last_success[5:16]}"
    return {**state, 'empty_message': empty_message, 'last_sync_label': last_sync_label}


def get_latest_metrics_badge(user_id):
    """首页分析卡片的手表徽章：最新已同步一天的「昨晚睡眠 + 静息心率」。

    Garmin 的睡眠行（date=D）是 D 晚入睡、D+1 早起的完整一晚，
    所以最新一行就是「昨晚」。只读库不发网络请求；
    没有同步数据或两项都缺时返回 None（徽章隐藏）。
    """
    conn = get_raw_conn()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT date, resting_hr, sleep_minutes FROM garmin_daily_metrics "
            "WHERE user_id = ? ORDER BY date DESC LIMIT 1", (user_id,))
        row = c.fetchone()
    finally:
        put_raw_conn(conn)
    if not row:
        return None
    _, rhr, sleep_min = row
    parts = []
    if sleep_min:
        parts.append(f"昨晚睡眠 {sleep_min / 60:.1f} 小时")
    if rhr:
        parts.append(f"静息心率 {int(rhr)}")
    return " · ".join(parts) or None


def _metrics_from_row(row):
    """把 Garmin 指标查询行转成首页/日概览共用的字典。"""
    if not row:
        return None
    keys = ('date', 'resting_hr', 'hrv', 'sleep_minutes', 'deep_sleep_minutes',
            'light_sleep_minutes', 'rem_sleep_minutes', 'awake_minutes', 'sleep_score',
            'stress_avg', 'body_battery_high', 'body_battery_low', 'spo2_avg')
    data = dict(zip(keys, row, strict=True))
    data['sleep_hours'] = round(data['sleep_minutes'] / 60, 1) if data['sleep_minutes'] else None
    return data


def get_metrics_for_date(user_id, date_str):
    """「今日记录」身体数据卡：只返回指定日期的指标，不回退到其他日期。"""
    conn = get_raw_conn()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT date, resting_hr, hrv, sleep_minutes, deep_sleep_minutes,"
            " light_sleep_minutes, rem_sleep_minutes, awake_minutes, sleep_score,"
            " stress_avg, body_battery_high, body_battery_low, spo2_avg"
            " FROM garmin_daily_metrics WHERE user_id = ? AND date = ?"
            " AND (resting_hr IS NOT NULL OR hrv IS NOT NULL OR sleep_minutes IS NOT NULL"
            " OR deep_sleep_minutes IS NOT NULL OR light_sleep_minutes IS NOT NULL"
            " OR rem_sleep_minutes IS NOT NULL OR awake_minutes IS NOT NULL"
            " OR sleep_score IS NOT NULL OR stress_avg IS NOT NULL"
            " OR body_battery_high IS NOT NULL OR body_battery_low IS NOT NULL OR spo2_avg IS NOT NULL)"
            " LIMIT 1",
            (user_id, date_str))
        row = c.fetchone()
    finally:
        put_raw_conn(conn)
    return _metrics_from_row(row)


def get_latest_metrics_full(user_id):
    """最新有数据的一天，供判断用户是否有 Garmin 历史数据。"""
    conn = get_raw_conn()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT date, resting_hr, hrv, sleep_minutes, deep_sleep_minutes,"
            " light_sleep_minutes, rem_sleep_minutes, awake_minutes, sleep_score,"
            " stress_avg, body_battery_high, body_battery_low, spo2_avg"
            " FROM garmin_daily_metrics WHERE user_id = ?"
            " AND (resting_hr IS NOT NULL OR hrv IS NOT NULL OR sleep_minutes IS NOT NULL"
            " OR deep_sleep_minutes IS NOT NULL OR light_sleep_minutes IS NOT NULL"
            " OR rem_sleep_minutes IS NOT NULL OR awake_minutes IS NOT NULL"
            " OR sleep_score IS NOT NULL OR stress_avg IS NOT NULL"
            " OR body_battery_high IS NOT NULL OR body_battery_low IS NOT NULL OR spo2_avg IS NOT NULL)"
            " ORDER BY date DESC LIMIT 1",
            (user_id,))
        row = c.fetchone()
    finally:
        put_raw_conn(conn)
    return _metrics_from_row(row)


def sync_all_bindings(days=None):
    """遍历所有绑定用户逐个同步，单个失败不影响其他人。返回 {user_id: 结果}。

    days 为空时按每个用户自己的设置（默认 30 天）同步。
    """
    results = {}
    seen = set()
    for binding in list_bindings():
        uid = binding['user_id']
        seen.add(uid)
        try:
            result = sync_activities(uid, days=days or get_sync_days(uid))
        except Exception as e:
            result = {'error': str(e)}
        # 生理指标（静息心率/HRV/睡眠/压力）随活动一起同步，失败不影响活动结果
        try:
            result['metrics'] = sync_daily_metrics(uid)
        except Exception as e:
            result['metrics'] = {'error': str(e)}
        results[uid] = result
    legacy_uid = _legacy_user_id()
    if legacy_uid and legacy_uid not in seen and os.environ.get('GARMIN_EMAIL'):
        try:
            result = sync_activities(legacy_uid, days=days or get_sync_days(legacy_uid))
        except Exception as e:
            result = {'error': str(e)}
        try:
            result['metrics'] = sync_daily_metrics(legacy_uid)
        except Exception as e:
            result['metrics'] = {'error': str(e)}
        results[legacy_uid] = result
    return results


def _get_client(user_id=None):
    """用持久化 token 登录。user_id 为空时走老配置（GARMIN_USER_ID 全局 token）。

    没有 token 时老配置先尝试从 GCS 恢复，再报错。
    首次登录请跑 `uv run python3 garmin_login.py` 或在设置页绑定。"""
    uid = int(user_id) if user_id else _legacy_user_id()
    account = _account_for(uid) if user_id else None
    if user_id and not account:
        raise RuntimeError('当前用户未绑定 Garmin 账号，请先在设置页绑定')
    token_dir = _resolve_token_dir(uid) if user_id else TOKEN_DIR
    token_file = os.path.join(token_dir, 'garmin_tokens.json')
    if not os.path.isfile(token_file):
        # 老配置（全局 token）保留 GCS 恢复路径，多用户 token 不依赖 GCS
        legacy_token = (not user_id) or (uid == _legacy_user_id() and token_dir == TOKEN_DIR)
        if legacy_token and _ensure_token_from_gcs():
            pass
        else:
            raise RuntimeError(
                f"未找到 Garmin token ({token_file})。请先执行：\n"
                f"  uv run python3 garmin_login.py\n"
                f"或在设置页绑定 Garmin 账号"
            )
    if user_id:
        email, is_cn = account['email'], account['is_cn']
    else:
        email = os.environ.get('GARMIN_EMAIL')
        is_cn = os.environ.get('GARMIN_IS_CN', '').lower() in ('1', 'true', 'yes')
    with _no_proxy():
        client = Garmin(email=email, is_cn=is_cn)
        try:
            client.login(token_dir)
            return client
        except (GarminConnectAuthenticationError, Exception) as e:
            raise RuntimeError(
                f"Garmin token 失效或登录失败（{e}）。请重新跑：\n"
                f"  uv run python3 garmin_login.py\n"
                f"或在设置页重新绑定"
            ) from e


def _get_activities_with_retry(client, start, end):
    """调用 get_activities_by_date，对网络瞬态错误做指数退避重试。"""
    delays = [2, 4, 8]
    last_exc = None
    for attempt, delay in enumerate(delays):
        try:
            return client.get_activities_by_date(start, end) or []
        except GarminConnectTooManyRequestsError:
            raise
        except (GarminConnectConnectionError, TimeoutError, ConnectionError) as e:
            last_exc = e
            if attempt < len(delays) - 1:
                print(f'[Garmin] API 瞬态错误，{delay}s 后重试: {e}')
                time.sleep(delay)
            else:
                break
    raise last_exc


def _map_activity(act, user_id):
    """Garmin activity dict → records 插入字段 dict。"""
    type_key = (act.get('activityType') or {}).get('typeKey', '')
    type_cn = TYPE_MAP.get(type_key, '运动')

    duration_sec = act.get('duration') or 0
    duration_str = f"{int(duration_sec // 60)}min" if duration_sec else None

    distance_m = act.get('distance') or 0
    distance_km = round(distance_m / 1000, 2) if distance_m else None

    avg_speed = act.get('averageSpeed')  # m/s
    # 游泳习惯用 /100m 而不是 /km，否则会出现「30:00/km」这种失真的配速
    is_swim = 'swimming' in type_key
    base_m = 100 if is_swim else 1000
    suffix = '/100m' if is_swim else ''

    def _fmt_pace(speed):
        if not speed or speed <= 0:
            return None
        sec = base_m / speed
        return f"{int(sec // 60):02d}:{int(sec % 60):02d}{suffix}"

    pace_str = _fmt_pace(avg_speed)
    max_pace_str = _fmt_pace(act.get('maxSpeed'))

    # 力量/训练类专属指标：Garmin 提供但过去被丢弃
    moderate_min = act.get('moderateIntensityMinutes') or 0
    vigorous_min = act.get('vigorousIntensityMinutes') or 0
    intensity_minutes = (moderate_min + vigorous_min) or None
    total_sets = act.get('totalSets') or act.get('activeSets')
    total_reps = act.get('totalReps')

    return {
        'user_id': user_id,
        'type': type_cn,
        'timestamp': act.get('startTimeLocal'),
        'distance': distance_km,
        'duration': duration_str,
        'heart_rate': int(act['averageHR']) if act.get('averageHR') else None,
        'max_heart_rate': int(act['maxHR']) if act.get('maxHR') else None,
        'cadence': int(act['averageRunningCadenceInStepsPerMinute']) if act.get('averageRunningCadenceInStepsPerMinute') else None,
        'calories': int(act['calories']) if act.get('calories') else 0,
        'vo2max': act.get('vO2MaxValue'),
        'steps': int(act['steps']) if act.get('steps') else None,
        'pace': pace_str,
        'max_pace': max_pace_str,
        'external_id': str(act.get('activityId')),
        'source': 'garmin',
        'notes': act.get('activityName', '') or '',
        'total_sets': int(total_sets) if total_sets else None,
        'total_reps': int(total_reps) if total_reps else None,
        'training_load': round(float(act['activityTrainingLoad']), 2) if act.get('activityTrainingLoad') else None,
        'intensity_minutes': int(intensity_minutes) if intensity_minutes else None,
        'te_aerobic': round(float(act['aerobicTrainingEffect']), 2) if act.get('aerobicTrainingEffect') is not None else None,
        'te_anaerobic': round(float(act['anaerobicTrainingEffect']), 2) if act.get('anaerobicTrainingEffect') is not None else None,
        'elevation_gain': round(float(act['elevationGain']), 1) if act.get('elevationGain') else None,
    }


def sync_activities(user_id, days=30):
    """
    同步指定用户近 N 天的 Garmin 活动。
    返回 {'inserted': N, 'skipped': M, 'total': K}
    """
    with _no_proxy():
        client = _get_client(user_id)
        end_date = app_today()
        end = end_date.isoformat()
        start = (end_date - timedelta(days=days)).isoformat()

        try:
            activities = _get_activities_with_retry(client, start, end)
        except GarminConnectTooManyRequestsError:
            raise RuntimeError("Garmin 请求过于频繁，稍后再试") from None
        except (GarminConnectConnectionError, TimeoutError, ConnectionError) as e:
            raise RuntimeError(f"Garmin 连接超时：{e}") from e

        conn = get_raw_conn()
        c = conn.cursor()
        inserted = skipped = enriched = 0
        try:
            for act in activities:
                ext_id = str(act.get('activityId') or '')
                if not ext_id:
                    continue
                c.execute(
                    "SELECT id FROM records WHERE source='garmin' AND external_id=? AND user_id=?",
                    (ext_id, user_id)
                )
                existing = c.fetchone()
                if existing:
                    # 老记录补齐新字段（只在空值时填，避免覆盖用户已编辑的内容）
                    try:
                        r = _map_activity(act, user_id)
                        filled = c.execute(
                            """UPDATE records SET
                                 total_sets = COALESCE(total_sets, ?),
                                 total_reps = COALESCE(total_reps, ?),
                                 training_load = COALESCE(training_load, ?),
                                 intensity_minutes = COALESCE(intensity_minutes, ?),
                                 te_aerobic = COALESCE(te_aerobic, ?),
                                 te_anaerobic = COALESCE(te_anaerobic, ?),
                                 elevation_gain = COALESCE(elevation_gain, ?)
                               WHERE id = ?""",
                            (r['total_sets'], r['total_reps'], r['training_load'],
                             r['intensity_minutes'], r['te_aerobic'], r['te_anaerobic'],
                             r['elevation_gain'],
                             existing[0] if not hasattr(existing, 'keys') else existing['id'])
                        ).rowcount
                        if filled:
                            enriched += 1
                    except Exception:
                        traceback.print_exc()
                    skipped += 1
                    continue

                try:
                    r = _map_activity(act, user_id)
                except Exception:
                    traceback.print_exc()
                    continue

                c.execute(
                    """INSERT INTO records
                       (user_id, value, unit, type, notes, timestamp, distance, duration,
                        heart_rate, max_heart_rate, cadence, calories, vo2max, steps, pace,
                        max_pace, external_id, source,
                        total_sets, total_reps, training_load, intensity_minutes,
                        te_aerobic, te_anaerobic, elevation_gain)
                       VALUES (?, 0, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (r['user_id'], r['type'], r['notes'], r['timestamp'], r['distance'],
                     r['duration'], r['heart_rate'], r['max_heart_rate'], r['cadence'],
                     r['calories'], r['vo2max'], r['steps'], r['pace'],
                     r['max_pace'], r['external_id'], r['source'],
                     r['total_sets'], r['total_reps'], r['training_load'],
                     r['intensity_minutes'], r['te_aerobic'], r['te_anaerobic'],
                     r['elevation_gain'])
                )
                inserted += 1
            conn.commit()
        finally:
            put_raw_conn(conn)

        return {'inserted': inserted, 'skipped': skipped, 'enriched': enriched,
                'total': len(activities)}
