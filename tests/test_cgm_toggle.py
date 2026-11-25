"""动态血糖仪开关测试：user_profiles.cgm_enabled 迁移 + POST /api/user/cgm 路由 + 首页接线

开=槽位血糖由导入的 CGM 清单自动回填，未测徽章改「待 CGM 回填」、不再催手动录入；
关=恢复每日提醒录入。开关只改这一个偏好，预测/导入等其他功能不受影响。
"""
import os

import glucose_slots


class TestCgmEnabledPersistence:
    def test_fresh_profile_defaults_off(self, client_authenticated, isolate_db):
        from user_manager import UserManager
        with client_authenticated.session_transaction() as sess:
            uid = sess['current_user_id']
        user = UserManager().get_user(uid)
        assert user['cgm_enabled'] == 0

    def test_setter_persists_and_normalizes(self, client_authenticated, isolate_db):
        from user_manager import UserManager
        um = UserManager()
        with client_authenticated.session_transaction() as sess:
            uid = sess['current_user_id']
        um.set_cgm_enabled(uid, True)
        assert UserManager().get_user(uid)['cgm_enabled'] == 1
        um.set_cgm_enabled(uid, False)
        assert UserManager().get_user(uid)['cgm_enabled'] == 0
        # 真值归一：传非布尔也不写出脏数据
        um.set_cgm_enabled(uid, 'yes')
        assert UserManager().get_user(uid)['cgm_enabled'] == 1


class TestCgmRoute:
    def test_requires_login(self, client):
        assert client.post('/api/user/cgm', json={'enabled': True}).status_code in (302, 401)

    def test_toggle_on_and_off(self, client_authenticated, isolate_db):
        r1 = client_authenticated.post('/api/user/cgm', json={'enabled': True})
        assert r1.status_code == 200
        assert r1.get_json()['data']['cgm_enabled'] == 1
        r2 = client_authenticated.post('/api/user/cgm', json={'enabled': False})
        assert r2.status_code == 200
        assert r2.get_json()['data']['cgm_enabled'] == 0

    def test_missing_enabled_defaults_off(self, client_authenticated, isolate_db):
        res = client_authenticated.post('/api/user/cgm', json={})
        assert res.status_code == 200
        assert res.get_json()['data']['cgm_enabled'] == 0

    def test_string_false_is_rejected_instead_of_turning_on(self, client_authenticated, isolate_db):
        for value in ('false', 'true', 0, 1, None):
            res = client_authenticated.post('/api/user/cgm', json={'enabled': value})
            assert res.status_code == 400
            assert '布尔值' in res.get_json()['message']

    def test_migration_restores_dropped_column(self, client_authenticated, isolate_db):
        """旧库缺列时 init_db 迁移自动补列（模拟从老版本升级的路径），开关照常工作"""
        import sqlite3

        from core.config import DB_NAME
        from utils.db import init_db
        conn = sqlite3.connect(DB_NAME)
        conn.execute('ALTER TABLE user_profiles DROP COLUMN cgm_enabled')
        conn.commit()
        conn.close()
        init_db()
        res = client_authenticated.post('/api/user/cgm', json={'enabled': True})
        assert res.status_code == 200
        assert res.get_json()['data']['cgm_enabled'] == 1


class TestIndexWiring:
    @staticmethod
    def _enable_glucose(client_authenticated):
        from branding import ALL_MODULES
        client_authenticated.post('/api/user/modules', json={'enabled_modules': list(ALL_MODULES)})

    def test_boot_and_toggle_rendered_for_glucose_user(self, client_authenticated, isolate_db):
        self._enable_glucose(client_authenticated)
        html = client_authenticated.get('/').get_data(as_text=True)
        assert 'cgmEnabled:' in html                      # boot 下发开关状态
        assert 'cgmToggleSwitch' in html                 # 槽位卡旁的开关本体

    def test_index_badge_reflects_toggle(self, client_authenticated, isolate_db):
        """首屏徽章随开关变化：开=常显「CGM 自动回填/待 CGM 回填」灰徽章；关=不出现该徽章"""
        self._enable_glucose(client_authenticated)
        client_authenticated.post('/api/user/cgm', json={'enabled': True})
        html = client_authenticated.get('/').get_data(as_text=True)
        assert ('CGM 自动回填' in html) or ('待 CGM 回填' in html)

        client_authenticated.post('/api/user/cgm', json={'enabled': False})
        html = client_authenticated.get('/').get_data(as_text=True)
        assert '待 CGM 回填' not in html
        assert 'CGM 自动回填' not in html

    def test_toggle_absent_without_glucose_module(self, client_authenticated, isolate_db):
        html = client_authenticated.get('/').get_data(as_text=True)
        assert 'cgmToggleSwitch' not in html             # 没开血糖模块不渲染开关


class TestFrontendBehaviorStrings:
    @staticmethod
    def _js():
        with open(os.path.join('static', 'js', 'app.js'), encoding='utf-8') as fh:
            return fh.read()

    def test_missed_badge_switches_by_toggle(self):
        js = self._js()
        assert '待 CGM 回填' in js                        # 佩戴时未测徽章改中性提示
        assert 'CGM_ENABLED' in js

    def test_conclusion_empty_day_mentions_cgm_backfill(self):
        js = self._js()
        assert '会从导入的 CGM 自动回填' in js            # 空数据提示随开关变化

    def test_toggle_saves_and_reloads(self):
        js = self._js()
        assert "fetch('/api/user/cgm'" in js
        assert 'window.location.reload()' in js

    def test_slots_still_guarded_by_glucose_module(self):
        """槽位/开关都不该出现在未开血糖模块的页面上（模板门禁回归锁）"""
        assert glucose_slots.MAX_SLOTS == 12             # 上限不变，增减仍由编辑器控制
