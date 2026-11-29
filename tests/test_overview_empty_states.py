"""今日概览空状态：历史运动只作入口，身体数据同步状态明确且温和。"""
import sqlite3
from datetime import date

from core.config import get_db_name
from services import garmin_service


def _current_user_id(client):
    with client.session_transaction() as sess:
        return sess['current_user_id']


def _insert_exercise(user_id, timestamp, name='室内划船'):
    conn = sqlite3.connect(get_db_name())
    try:
        conn.execute(
            "INSERT INTO records (user_id, value, type, notes, timestamp, duration) "
            "VALUES (?, 0, '健身', ?, ?, '30min')",
            (user_id, name, timestamp),
        )
        conn.commit()
    finally:
        conn.close()


def test_empty_exercise_returns_recent_for_jump_but_not_as_today(client_authenticated):
    user_id = _current_user_id(client_authenticated)
    _insert_exercise(user_id, '2026-11-25 11:06:00')
    _insert_exercise(user_id + 100, '2026-11-28 08:00:00', '别人的运动')

    resp = client_authenticated.get('/api/day_overview?date=2026-11-29')
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['exercises'] == []
    assert data['recent_exercise']['date'] == '2026-11-25'
    assert data['recent_exercise']['notes'] == '室内划船'


def test_day_with_exercise_does_not_attach_recent_placeholder(client_authenticated):
    user_id = _current_user_id(client_authenticated)
    _insert_exercise(user_id, '2026-11-25 11:06:00')
    _insert_exercise(user_id, '2026-11-29 08:00:00', '当天运动')

    data = client_authenticated.get('/api/day_overview?date=2026-11-29').get_json()
    assert len(data['exercises']) == 1
    assert data['recent_exercise'] is None


def test_home_empty_exercise_has_recent_link(client_authenticated):
    user_id = _current_user_id(client_authenticated)
    _insert_exercise(user_id, '2026-11-25 11:06:00')

    resp = client_authenticated.get('/')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert '这一天没有运动记录' in html
    assert '最近一次：11-25 健身 · 室内划船' in html
    assert '查看那天' in html


def _status_conn():
    conn = sqlite3.connect(':memory:')
    conn.execute("""
        CREATE TABLE garmin_sync_states (
            user_id INTEGER PRIMARY KEY,
            status TEXT NOT NULL,
            last_attempt_at DATETIME,
            last_success_at DATETIME,
            last_error TEXT,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)
    """)
    return conn


def _sync_status(monkeypatch, state, target='2026-11-29', today_enabled=True):
    conn = _status_conn()
    conn.execute(
        "INSERT INTO garmin_sync_states (user_id, status, last_attempt_at, last_success_at) "
        "VALUES (1, ?, ?, ?)", state)
    monkeypatch.setattr(garmin_service, 'get_raw_conn', lambda: conn)
    monkeypatch.setattr(garmin_service, 'put_raw_conn', lambda _conn: None)
    monkeypatch.setattr(garmin_service, 'app_today', lambda: date(2026, 11, 29))
    if today_enabled:
        monkeypatch.setenv('GARMIN_SYNC_TODAY', '1')
    else:
        monkeypatch.delenv('GARMIN_SYNC_TODAY', raising=False)
    return garmin_service.get_metrics_sync_status(1, target)


def test_sync_status_waiting_failure_and_empty_are_distinct(monkeypatch):
    waiting = _sync_status(
        monkeypatch,
        ('success', '2026-11-28 10:00:00', '2026-11-28 10:00:00'),
    )
    assert waiting['empty_message'] == '等待今天同步'

    failed = _sync_status(
        monkeypatch,
        ('failed', '2026-11-29 10:00:00', '2026-11-28 10:00:00'),
    )
    assert failed['empty_message'] == '同步失败，请稍后重试'
    assert 'last_error' not in failed

    empty = _sync_status(
        monkeypatch,
        ('success', '2026-11-29 10:01:00', '2026-11-29 10:01:00'),
    )
    assert empty['empty_message'] == '今天暂无身体数据'
    assert empty['last_sync_label'] == '最近同步 11-29 10:01'


def test_sync_status_past_day_and_unfinished_today(monkeypatch):
    past = _sync_status(
        monkeypatch,
        ('failed', '2026-11-29 10:00:00', '2026-11-28 10:00:00'),
        target='2026-11-28',
    )
    assert past['empty_message'] == '这一天没有身体数据'

    waiting = _sync_status(
        monkeypatch,
        ('success', '2026-11-29 10:01:00', '2026-11-29 10:01:00'),
        today_enabled=False,
    )
    assert waiting['empty_message'] == '等待今天同步'
