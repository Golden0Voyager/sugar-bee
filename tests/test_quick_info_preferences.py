"""「今日记录」子面板显示偏好的接口、首屏和布局回归测试。"""
import json
import re
import sqlite3

import pytest

from user_manager import UserManager
from utils.quick_info import (
    QUICK_INFO_CARD_KEYS,
    normalize_hidden_cards,
    validate_hidden_cards,
)


def _current_user_id(client):
    with client.session_transaction() as sess:
        return sess['current_user_id']


def _set_current_user(client, user_id):
    with client.session_transaction() as sess:
        sess['current_user_id'] = user_id


def _div_with_marker(html, marker):
    match = re.search(r'<div\b[^>]*' + re.escape(marker) + r'[^>]*>', html)
    assert match, f'页面里找不到 {marker}'
    return match.group(0)


class TestQuickInfoValidation:
    def test_normalize_json_deduplicates_and_filters(self):
        raw = json.dumps(['weight', 'exercise', 'weight', 'unknown'])
        assert normalize_hidden_cards(raw) == ['exercise', 'weight']
        assert normalize_hidden_cards(None) == []
        assert normalize_hidden_cards('not-json') == []
        assert normalize_hidden_cards([{'bad': 'value'}, ['weight'], 'weight']) == ['weight']

    @pytest.mark.parametrize('raw', [None, 'weight', {'weight': True}, ['unknown']])
    def test_invalid_payload_rejected(self, raw):
        with pytest.raises(ValueError):
            validate_hidden_cards(raw)

    def test_empty_array_means_show_all(self):
        assert validate_hidden_cards([]) == []


class TestQuickInfoApi:
    def test_default_save_read_and_reset(self, client_authenticated):
        response = client_authenticated.get('/api/user/quick-info')
        assert response.status_code == 200
        assert response.get_json()['data']['hidden_cards'] == []

        response = client_authenticated.post(
            '/api/user/quick-info',
            json={'hidden_cards': ['weight', 'exercise', 'weight']},
        )
        assert response.status_code == 200
        assert response.get_json()['data']['hidden_cards'] == ['exercise', 'weight']

        saved = UserManager().get_user(_current_user_id(client_authenticated))
        assert saved['quick_info_hidden'] == ['exercise', 'weight']
        assert client_authenticated.get(
            '/api/user/quick-info').get_json()['data']['hidden_cards'] == ['exercise', 'weight']

        response = client_authenticated.post('/api/user/quick-info', json={'hidden_cards': []})
        assert response.status_code == 200
        assert response.get_json()['data']['hidden_cards'] == []
        assert UserManager().get_user(
            _current_user_id(client_authenticated))['quick_info_hidden'] == []

    @pytest.mark.parametrize('payload', [
        {},
        {'hidden_cards': 'weight'},
        {'hidden_cards': ['unknown']},
    ])
    def test_invalid_payload_returns_400_without_overwrite(self, client_authenticated, payload):
        client_authenticated.post('/api/user/quick-info', json={'hidden_cards': ['weight']})
        response = client_authenticated.post('/api/user/quick-info', json=payload)
        assert response.status_code == 400
        assert response.get_json()['error_type'] == 'validation_error'
        assert UserManager().get_user(
            _current_user_id(client_authenticated))['quick_info_hidden'] == ['weight']

    def test_preferences_are_isolated_per_user(self, client_authenticated):
        first_id = _current_user_id(client_authenticated)
        client_authenticated.post('/api/user/quick-info', json={'hidden_cards': ['weight']})
        second_id = UserManager().create_user(
            '_quick_info_other', '另一位家人', {}, password='_test_pass')

        _set_current_user(client_authenticated, second_id)
        assert client_authenticated.get(
            '/api/user/quick-info').get_json()['data']['hidden_cards'] == []
        client_authenticated.post('/api/user/quick-info', json={'hidden_cards': ['medication']})

        _set_current_user(client_authenticated, first_id)
        assert client_authenticated.get(
            '/api/user/quick-info').get_json()['data']['hidden_cards'] == ['weight']
        assert UserManager().get_user(second_id)['quick_info_hidden'] == ['medication']


class TestQuickInfoHome:
    def test_server_render_hides_card_and_exports_boot_preference(self, client_authenticated):
        client_authenticated.post('/api/user/quick-info', json={'hidden_cards': ['weight']})
        response = client_authenticated.get('/')
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        weight = _div_with_marker(html, 'data-quick-card="weight"')
        exercise = _div_with_marker(html, 'data-quick-card="exercise"')
        assert ' hidden' in weight
        assert ' hidden' not in exercise
        boot = re.search(r'quickInfoHidden:\s*(\[[^\]]*\])', html)
        assert boot and json.loads(boot.group(1)) == ['weight']

    def test_all_cards_hidden_shows_recovery_hint(self, client_authenticated):
        client_authenticated.post(
            '/api/user/quick-info', json={'hidden_cards': list(QUICK_INFO_CARD_KEYS)})
        html = client_authenticated.get('/').get_data(as_text=True)
        assert ' hidden' in _div_with_marker(html, 'data-quick-card="weight"')
        empty = _div_with_marker(html, 'id="quickInfoEmpty"')
        assert ' hidden' not in empty
        assert '所有子面板均已隐藏，可在「显示设置」中恢复' in html

    def test_responsive_layout_and_failed_save_rollback_are_wired(self):
        with open('templates/index.html', encoding='utf-8') as f:
            template = f.read()
        with open('static/css/main.css', encoding='utf-8') as f:
            css = f.read()
        with open('static/js/app.js', encoding='utf-8') as f:
            js = f.read()

        keys = set(re.findall(r'data-quick-card="([^"]+)"', template))
        assert keys == set(QUICK_INFO_CARD_KEYS)
        assert 'repeat(auto-fit, minmax(180px, 1fr))' in css
        wide_grid = re.search(
            r'@media \(min-width: 1200px\).*?\.overview-quick-grid\s*\{(.*?)\}', css, re.S)
        assert wide_grid and 'align-items: stretch;' in wide_grid.group(1)
        assert 'overflow-x: auto' in css
        assert 'scroll-snap-type: x proximity' in css
        assert 'flex: 0 0 260px' in css
        assert "throw new Error('服务器未确认保存')" in js
        assert 'quickInfoHidden = previous;' in js
        assert 'applyQuickInfoVisibility();' in js
        assert 'min-height: auto !important;' in css
        assert 'linear-gradient(transparent, var(--bs-light))' in css

    def test_date_refresh_uses_stable_card_selectors_and_complete_med_tabs(self):
        """日期前后切换不能按列号串卡，也不能弄丢同步按钮或补剂页签。"""
        with open('static/js/app.js', encoding='utf-8') as f:
            js = f.read()

        assert '#todayOverviewCard .col-md-3:nth-child' not in js
        for key, data_key, variable in [
            ('exercise', 'exercise', 'ex'), ('blood_pressure', 'bp', 'bp'), ('weight', 'weight', 'wt')
        ]:
            assert f"document.querySelector('[data-quick-card=\"{key}\"] > .p-2')" in js
            assert f"_rebuildCardHeader({variable}Card, '{data_key}')" in js
        assert "document.querySelector('[data-quick-card=\"medication\"] > .p-2')" in js
        assert 'if (!cardEl) return;' in js
        assert 'if (!medEl) return;' in js

        header_renderer = re.search(r'function _rebuildCardHeader\(.*?\n    \}', js, re.S)
        assert header_renderer
        assert 'headerEl.innerHTML' not in header_renderer.group(0)
        assert "medPanelHtml('render-med-list'" in js
        assert "medPanelHtml('render-supp-list'" in js
        assert "['card-', 'overview-', 'render-']" in js
        assert 'if (!shown) return;' in js
        assert '_renderGarminItem(data.garmin, data.date, data.garmin_sync_status || {});' in js
        assert 'function _renderGarminItem(garmin, dateStr, syncStatus = {})' in js
        assert 'syncStatus.empty_message' in js
        assert "['failed', 'partial'].includes(syncStatus.status)" in js


def test_sqlite_old_database_gets_quick_info_column(tmp_path, monkeypatch):
    """老 SQLite 库启动时要补列；不能只改新库 CREATE TABLE。"""
    from core import config
    from utils.db import init_db

    path = tmp_path / 'old_quick_info.db'
    monkeypatch.setenv('SUGAR_BEE_DB_PATH', str(path))
    monkeypatch.setattr(config, 'DB_NAME', str(path))
    init_db()
    conn = sqlite3.connect(path)
    conn.execute('ALTER TABLE user_profiles DROP COLUMN quick_info_hidden')
    conn.close()

    init_db()
    conn = sqlite3.connect(path)
    columns = {row[1] for row in conn.execute('PRAGMA table_info(user_profiles)')}
    conn.close()
    assert 'quick_info_hidden' in columns
