"""每周健康简报：日期边界、模块开关、用户隔离、接口与中文 PDF。"""
import json
import sqlite3
from datetime import date
from unittest.mock import patch

import pytest

import branding
from core.config import get_db_name
from user_manager import UserManager


@pytest.fixture
def weekly_client(client_authenticated):
    conn = sqlite3.connect(get_db_name())
    try:
        user_id = conn.execute("SELECT id FROM app_users WHERE username = '_test'").fetchone()[0]
    finally:
        conn.close()
    UserManager().set_enabled_modules(user_id, list(branding.ALL_MODULES))
    return client_authenticated, user_id


def _insert_record(conn, user_id, day, **fields):
    columns = ['user_id', 'timestamp', *fields]
    values = [user_id, f'{day} 08:00:00', *fields.values()]
    placeholders = ','.join('?' for _ in values)
    conn.execute(
        f"INSERT INTO records ({','.join(columns)}) VALUES ({placeholders})", values)


@pytest.fixture
def seeded_weekly(weekly_client):
    client, user_id = weekly_client
    other_id = UserManager().create_user(
        '_other_weekly', '另一位家人',
        {'name': '另一位家人', 'enabled_modules': list(branding.ALL_MODULES)}, password='other-pass')
    conn = sqlite3.connect(get_db_name())
    try:
        # 本周：11-23 至 11-29；前一周：11-16 至 11-22。
        for day, value in [('2026-11-23', 6.0), ('2026-11-24', 9.0),
                           ('2026-11-20', 5.5), ('2026-11-21', 6.0),
                           ('2026-11-16', 5.0)]:
            _insert_record(conn, user_id, day, value=value, type='空腹', is_predicted=0)
        _insert_record(conn, user_id, '2026-11-29', value=7.0, type='CGM', is_predicted=0)
        # 两个窗口之外的数据都不能混入。
        _insert_record(conn, user_id, '2026-11-22', value=6.0, type='空腹', is_predicted=0)
        _insert_record(conn, user_id, '2026-11-15', value=25.0, type='空腹', is_predicted=0)
        _insert_record(conn, user_id, '2026-11-24', systolic_pressure=130,
                       diastolic_pressure=80, pulse_rate=70, type='血压', is_predicted=0)
        _insert_record(conn, user_id, '2026-11-20', systolic_pressure=120,
                       diastolic_pressure=75, pulse_rate=68, type='血压', is_predicted=0)
        _insert_record(conn, user_id, '2026-11-25', type='跑步', duration='1h 15min',
                       distance=5.0, is_predicted=0)
        _insert_record(conn, user_id, '2026-11-26', type='运动', duration='30:00', is_predicted=0)
        _insert_record(conn, user_id, '2026-11-20', type='运动', duration='30min', is_predicted=0)
        for day, weight in [('2026-11-23', 70.0), ('2026-11-29', 69.5), ('2026-11-22', 71.0)]:
            _insert_record(conn, user_id, day, type='体重', weight=weight, bmi=22.7, is_predicted=0)
        for day, minutes, score in [('2026-11-23', 420, 80), ('2026-11-24', 300, 60),
                                    ('2026-11-20', 480, 85)]:
            conn.execute(
                'INSERT INTO garmin_daily_metrics (user_id, date, sleep_minutes, sleep_score) VALUES (?,?,?,?)',
                (user_id, day, minutes, score))
        conn.execute("""
            INSERT INTO medication_plans
            (user_id, medication_name, times_per_day, start_date, is_active, frequency)
            VALUES (?, '二甲双胍', 2, '2026-01-01', 1, 'daily')
        """, (user_id,))
        plan_id = conn.execute('SELECT MAX(id) FROM medication_plans').fetchone()[0]
        for day in ['2026-11-23', '2026-11-23', '2026-11-24']:
            conn.execute(
                'INSERT INTO medication_logs (user_id, plan_id, log_date, timestamp, taken) VALUES (?,?,?,?,1)',
                (user_id, plan_id, day, f'{day} 09:00:00'))
        _insert_record(conn, other_id, '2026-11-29', value=20.0, type='空腹', is_predicted=0)
        _insert_record(conn, other_id, '2026-11-29', type='体重', weight=99.0, is_predicted=0)
        conn.commit()
    finally:
        conn.close()
    return client, user_id, other_id


def _summary(app, user_id, end='2026-11-29'):
    from services.weekly_service import build_weekly_summary
    from utils.db import get_db
    with app.app_context():
        return build_weekly_summary(get_db(), user_id, end_date=end)


def test_week_boundaries_comparisons_and_user_isolation(app, seeded_weekly):
    _, user_id, other_id = seeded_weekly
    result = _summary(app, user_id)
    s = result['sections']
    previous = result['previous_sections']

    assert result['period'] == {'start': '2026-11-23', 'end': '2026-11-29', 'days': 7}
    assert result['previous_period']['start'] == '2026-11-16'
    assert s['glucose']['count'] == 3
    assert s['glucose']['average'] == pytest.approx(7.3)
    assert s['glucose']['manual_count'] == 2
    assert s['glucose']['compliance'] == 50
    assert previous['glucose']['count'] == 4
    assert previous['glucose']['average'] == pytest.approx(5.6)
    assert s['blood_pressure']['average_systolic'] == 130
    assert previous['blood_pressure']['average_systolic'] == 120
    assert s['exercise']['minutes'] == 105
    assert s['sleep']['average_minutes'] == 360
    assert s['sleep']['short_nights'] == 1
    assert previous['sleep']['average_hours'] == 8.0
    assert s['weight']['latest'] == 69.5
    assert s['medication']['expected'] == 14
    assert s['medication']['taken'] == 3
    assert result['user']['display_name'] == '测试'
    assert result['user']['id'] != other_id
    assert any('下降 50 个百分点' in note for note in result['attention'])
    assert any('上升 10 mmHg' in note for note in result['attention'])
    assert any('减少 2.0 小时' in note for note in result['attention'])


def test_empty_data_has_no_fake_zero_compliance_or_health_claim(app, weekly_client):
    _, user_id = weekly_client
    result = _summary(app, user_id)
    assert result['completeness']['recorded_days'] == 0
    assert result['sections']['glucose']['compliance'] is None
    assert result['sections']['medication']['rate'] is None
    assert result['attention'] == ['这 7 天还没有记录，暂时无法判断变化；先从一个常用项目开始记录。']
    assert '没有记录不代表指标正常' in result['disclaimer']


def test_module_switch_and_empty_module_list_semantics(app, weekly_client):
    _, user_id = weekly_client
    conn = sqlite3.connect(get_db_name())
    try:
        _insert_record(conn, user_id, '2026-11-29', value=6.0, type='空腹', is_predicted=0)
        conn.execute("UPDATE user_profiles SET enabled_modules = ? WHERE user_id = ?",
                     (json.dumps(['weight']), user_id))
        conn.commit()
    finally:
        conn.close()
    result = _summary(app, user_id)
    assert 'glucose' not in result['sections']
    assert 'blood_pressure' not in result['sections']
    assert 'weight' in result['sections']

    conn = sqlite3.connect(get_db_name())
    try:
        conn.execute("UPDATE user_profiles SET enabled_modules = '[]' WHERE user_id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()
    assert 'glucose' in _summary(app, user_id)['sections']


def test_duration_formats():
    from services.weekly_service import _duration_minutes
    assert _duration_minutes('30min') == 30
    assert _duration_minutes('1h 20min') == 80
    assert _duration_minutes('01:30:00') == 90
    assert _duration_minutes('30:00') == 30
    assert _duration_minutes('90 分钟') == 90
    assert _duration_minutes('45') == 45


@patch('services.weekly_service.app_today', return_value=date(2026, 11, 29))
def test_json_and_pdf_routes_use_current_user(mock_today, seeded_weekly):
    client, user_id, _ = seeded_weekly
    response = client.get('/api/weekly_report')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['status'] == 'success'
    assert payload['data']['user']['id'] == user_id
    assert payload['data']['sections']['glucose']['count'] == 3

    response = client.get('/api/weekly_report.pdf')
    assert response.status_code == 200
    assert response.data.startswith(b'%PDF')
    assert response.mimetype == 'application/pdf'
    assert 'attachment' in response.headers['Content-Disposition']
    assert response.headers['Cache-Control'] == 'private, no-store, max-age=0'
    # 字体和压缩方式随操作系统变化，文件是否完整不能用大小判断。
    assert response.data.rstrip().endswith(b'%%EOF')


def test_weekly_routes_require_login(client):
    for path in ('/api/weekly_report', '/api/weekly_report.pdf'):
        response = client.get(path)
        assert response.status_code == 302
        assert '/login' in response.headers['Location']


def test_menu_available_without_ai_analysis(client_authenticated):
    response = client_authenticated.get('/')
    assert response.status_code == 200
    assert '📅 每周健康简报' in response.get_data(as_text=True)


def test_no_current_glucose_is_not_described_as_cgm_only():
    from services.weekly_service import _attention

    current = {'glucose': {'count': 0, 'compliance': None}}
    previous = {'glucose': {'count': 2, 'compliance': 100}}
    notes = _attention({'recorded_days': 1}, current, previous)
    assert not any('只有 CGM' in note for note in notes)
