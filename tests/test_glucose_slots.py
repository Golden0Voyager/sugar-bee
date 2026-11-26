"""
glucose_slots.py（血糖测量作息表 / 槽位唯一来源）+ 保存接口 + 预测接线测试

背景：7 个槽位曾散落在 8 处硬编码（后端 6、前端 2），用户改不了；现在收拢到这里，
按用户存 user_profiles.glucose_slots（JSON），空 = 默认 6 个。
"""
import datetime
import json
import sqlite3
from unittest.mock import MagicMock, patch

import glucose_slots
from glucose_slots import (
    default_slots,
    fasting_time,
    get_slots,
    match_slot,
    prediction_patterns,
    prediction_slots,
    slots_from_user,
    time_rules_text,
    validate_slots,
)


def _custom_payload():
    """三个槽位：空腹改到 06:30，早餐后2小时关掉预测，再加一个午餐前 11:30"""
    return [
        {'key': 'fasting', 'type': '空腹', 'name': '空腹', 'time': '06:30', 'predict': True},
        {'type': '早餐后2小时', 'name': '早餐后', 'time': '10:30', 'predict': False},
        {'type': '餐前', 'name': '午餐前', 'time': '11:30', 'predict': True},
    ]


class TestDefaults:
    def test_six_default_slots_match_father_routine(self):
        """2026-11-25 用户拍板：运动后移出出厂默认（只在运动日才有意义，读数走临时记一笔/CGM），
        用户可在编辑器重新加回"""
        slots = default_slots()
        assert [(s['key'], s['time']) for s in slots] == [
            ('fasting', '07:15'), ('post_breakfast', '11:00'),
            ('post_lunch', '14:30'), ('pre_dinner', '17:30'), ('post_dinner', '20:00'),
            ('bedtime', '22:00'),
        ]

    def test_returns_deep_copy(self):
        a = default_slots()
        a[0]['time'] = '23:59'
        a.append({'key': 'x'})
        assert default_slots()[0]['time'] == '07:15'
        assert len(default_slots()) == 6

    # （原 test_default_matches_settings_daily_routine 已删：settings.DAILY_ROUTINE 死常量已清理，
    #  默认槽位唯一来源是 DEFAULT_SLOTS，格式由 test_routine_line 锁定）


class TestSlotsFromUser:
    def test_none_and_empty_fall_back_to_default(self):
        default_times = [s['time'] for s in default_slots()]
        assert [s['time'] for s in slots_from_user(None)] == default_times
        assert [s['time'] for s in slots_from_user({})] == default_times
        assert [s['time'] for s in slots_from_user({'glucose_slots': None})] == default_times
        assert [s['time'] for s in slots_from_user({'glucose_slots': ''})] == default_times

    def test_json_string_is_parsed(self):
        raw = json.dumps(_custom_payload(), ensure_ascii=False)
        slots = slots_from_user({'glucose_slots': raw})
        assert [s['time'] for s in slots] == ['06:30', '10:30', '11:30']

    def test_list_is_parsed(self):
        slots = slots_from_user({'glucose_slots': _custom_payload()})
        assert slots[2]['name'] == '午餐前'

    def test_broken_json_falls_back(self):
        assert len(slots_from_user({'glucose_slots': '{not json'})) == 6

    def test_broken_shape_falls_back(self):
        # 旧版本 / 手改库可能存了不合法的结构：整体回落默认，不能把首页搞挂
        assert len(slots_from_user({'glucose_slots': []})) == 6
        assert len(slots_from_user({'glucose_slots': 'not-a-list'})) == 6
        assert len(slots_from_user({'glucose_slots': [{'type': '随便编的', 'time': 'x'}]})) == 6

    def test_non_dict_user(self):
        assert len(slots_from_user(MagicMock())) == 6


class TestGetSlots:
    def test_no_user_id_gives_default_without_touching_db(self):
        with patch('user_manager.UserManager.get_user') as mock_get:
            assert len(get_slots(None)) == 6
            mock_get.assert_not_called()

    def test_reads_user_profile(self):
        with patch('user_manager.UserManager.get_user', return_value={'glucose_slots': _custom_payload()}):
            assert [s['time'] for s in get_slots(5)] == ['06:30', '10:30', '11:30']

    def test_db_failure_falls_back(self):
        with patch('user_manager.UserManager.get_user', side_effect=sqlite3.OperationalError('no such table')):
            assert len(get_slots(5)) == 6


class TestValidateSlots:
    def test_valid_payload_gets_keys_and_defaults(self):
        slots, error = validate_slots(_custom_payload())
        assert error is None
        assert slots[0]['key'] == 'fasting'           # 默认 key 保留
        assert slots[1]['key'].startswith('c')        # 新行由服务端分配 key
        assert slots[1]['predict'] is False
        assert slots[2]['predict'] is True
        assert slots[2]['icon'] == 'clock' and slots[2]['emoji'] == '⏰'
        # 同义词按类别恢复：默认类别带小抄；餐前不在出厂默认表里，但仍有自己的同义词规则
        assert slots[0]['aliases'] == ['早空腹']
        assert slots[1]['aliases'] == ['早餐后']
        assert slots[2]['aliases'] == []

    def test_rejects_empty_and_oversized(self):
        assert validate_slots([])[1] == '请至少保留一个测量时间点'
        assert validate_slots('x')[1] == '请至少保留一个测量时间点'
        big = [{'type': t, 'name': t, 'time': '08:00'} for t in list(glucose_slots.GLUCOSE_SLOT_TYPES) * 2]
        assert '最多' in validate_slots(big)[1]

    def test_rejects_unknown_type(self):
        assert '不是标准测量类别' in validate_slots([{'type': '随便', 'name': 'x', 'time': '08:00'}])[1]

    def test_rejects_bad_time(self):
        assert validate_slots([{'type': '空腹', 'name': '空腹', 'time': '7点'}])[1] == '时间格式应为 HH:MM'
        assert validate_slots([{'type': '空腹', 'name': '空腹', 'time': '25:00'}])[1] == '时间格式应为 HH:MM'

    def test_rejects_blank_name(self):
        assert validate_slots([{'type': '空腹', 'name': '  ', 'time': '08:00'}])[1] == '名称不能为空'

    def test_rejects_duplicate_time(self):
        dup = [
            {'type': '空腹', 'name': '空腹', 'time': '08:00'},
            {'type': '餐前', 'name': '餐前', 'time': '08:00'},
        ]
        assert '同一时刻 08:00' in validate_slots(dup)[1]

    def test_rejects_duplicate_type(self):
        dup = [
            {'type': '餐后2小时', 'name': '午餐后', 'time': '12:30'},
            {'type': '餐后2小时', 'name': '晚餐后', 'time': '18:30'},
        ]
        assert '同一类别' in validate_slots(dup)[1]

    def test_bad_or_duplicate_key_gets_new_key(self):
        payload = [
            {'key': 'BAD KEY!', 'type': '空腹', 'name': '空腹', 'time': '08:00'},
            {'key': 'BAD KEY!', 'type': '餐前', 'name': '餐前', 'time': '11:00'},
        ]
        slots, error = validate_slots(payload)
        assert error is None
        assert len({s['key'] for s in slots}) == 2

    def test_non_dict_item_rejected(self):
        assert validate_slots(['x'])[1] == '时间点格式不正确'

    def test_predict_requires_real_boolean(self):
        payload = _custom_payload()
        for value in ('false', 'true', 0, 1, None):
            payload[0]['predict'] = value
            slots, error = validate_slots(payload)
            assert slots is None
            assert error == 'predict 必须是布尔值 true 或 false'


class TestHelpers:
    def test_fasting_and_exercise_follow_slots(self):
        slots, _ = validate_slots(_custom_payload())
        assert fasting_time(slots) == '06:30'
        # 运动后已移出出厂默认：默认表里没有 → None；用户编辑器加回 → 照常工作
        assert glucose_slots.exercise_slot(default_slots()) is None
        re_added, _ = validate_slots([{'type': '运动后', 'name': '运动后', 'time': '08:45'}])
        assert glucose_slots.exercise_slot(re_added)['time'] == '08:45'
        # 重新加回后历史变体「早餐前」仍能归槽
        assert glucose_slots.match_slot(re_added[0], '早餐前', 8)

    def test_fasting_time_default(self):
        assert fasting_time(None) == '07:15'
        assert fasting_time([]) == '07:15'

    def test_prediction_slots_skip_fasting_exercise_and_unpredicted(self):
        slots, _ = validate_slots(_custom_payload())
        # 空腹由 predict_morning_fpg 处理；早餐后2小时关了预测；只剩午餐前
        assert prediction_slots(slots) == [{'type': '餐前', 'time': '11:30:00'}]
        default_pred = prediction_slots(default_slots())
        assert [s['type'] for s in default_pred] == ['早餐后2小时', '午餐后2小时', '晚饭前', '晚餐后2小时', '睡前']

    def test_to_minutes(self):
        assert glucose_slots.to_minutes('07:15') == 7 * 60 + 15
        assert glucose_slots.to_minutes('7:15') is None
        assert glucose_slots.to_minutes(None) is None


class TestMatchSlot:
    """默认 6 个槽位的匹配结果必须和改动前那条长布尔表达式完全一样"""

    @staticmethod
    def _by_key(key):
        return {s['key']: s for s in default_slots()}[key]

    def test_specific_types_match_by_substring(self):
        assert match_slot(self._by_key('fasting'), '空腹', 7)
        assert match_slot(self._by_key('fasting'), '早空腹', 7)
        # 运动后已移出出厂默认：用构造槽位验证匹配逻辑本身（用户编辑器加回时同此）
        post_exercise = {'key': 'post_exercise', 'type': '运动后', 'name': '运动后', 'time': '08:45'}
        assert match_slot(post_exercise, '运动后', 9)
        assert match_slot(self._by_key('post_breakfast'), '早餐后2小时', 11)
        assert match_slot(self._by_key('post_breakfast'), '早餐后2小时(11:00)', 11)  # 历史变体标签
        assert match_slot(self._by_key('post_lunch'), '午餐后2小时', 14)
        assert match_slot(self._by_key('pre_dinner'), '晚饭前', 17)
        assert match_slot(self._by_key('pre_dinner'), '晚餐前', 17)
        assert match_slot(self._by_key('post_dinner'), '晚餐后2小时', 20)
        assert match_slot(self._by_key('bedtime'), '睡前', 22)

    def test_no_cross_matching_between_meals(self):
        assert not match_slot(self._by_key('post_breakfast'), '午餐后2小时', 11)
        assert not match_slot(self._by_key('post_lunch'), '早餐后2小时', 14)
        assert not match_slot(self._by_key('fasting'), '睡前', 7)

    def test_generic_post_meal_uses_hour_windows(self):
        post_breakfast = self._by_key('post_breakfast')
        post_lunch = self._by_key('post_lunch')
        post_dinner = self._by_key('post_dinner')
        assert match_slot(post_breakfast, '餐后2小时', 10)
        assert match_slot(post_breakfast, '餐后2小时', 12)
        assert not match_slot(post_breakfast, '餐后2小时', 13)
        assert match_slot(post_lunch, '餐后2小时', 13)
        assert match_slot(post_lunch, '餐后2小时', 16)
        assert not match_slot(post_lunch, '餐后2小时', 17)
        assert match_slot(post_dinner, '餐后2小时', 19)
        assert match_slot(post_dinner, '餐后2小时', 22)
        assert not match_slot(post_dinner, '餐后2小时', 23)
        # 空腹 / 睡前槽位不参与泛称餐后
        assert not match_slot(self._by_key('fasting'), '餐后2小时', 7)
        assert not match_slot(self._by_key('bedtime'), '餐后2小时', 22)

    def test_generic_pre_meal_window(self):
        pre_dinner = self._by_key('pre_dinner')
        assert match_slot(pre_dinner, '餐前', 16)
        assert match_slot(pre_dinner, '餐前', 18)
        assert not match_slot(pre_dinner, '餐前', 19)
        assert not match_slot(self._by_key('post_breakfast'), '餐前', 11)

    def test_unknown_hour_never_matches_generic(self):
        assert not match_slot(self._by_key('post_lunch'), '餐后2小时', -1)
        assert not match_slot(self._by_key('post_lunch'), '餐后2小时', None)

    def test_cgm_and_other_types_do_not_match(self):
        assert not match_slot(self._by_key('fasting'), 'CGM', 7)
        assert not match_slot(self._by_key('fasting'), '血压测量', 7)
        assert not match_slot(self._by_key('fasting'), '', 7)

    def test_custom_specific_slot_matches_by_type_and_nearby_generic(self):
        breakfast = {'key': 'cabc1234', 'type': '早餐后2小时', 'name': '早餐后', 'time': '10:30'}
        assert match_slot(breakfast, '早餐后2小时', 10)
        assert not match_slot(breakfast, '午餐后2小时', 12)
        # AI 常把餐后测量统一标成泛称「餐后2小时」：离自定义槽位 90 分钟内就算它的
        assert match_slot(breakfast, '餐后2小时', 11)    # 11:xx vs 10:30 → 最近 30 分钟
        assert not match_slot(breakfast, '餐后2小时', 13)  # 13:xx vs 10:30 → ≥150 分钟

    def test_custom_generic_slot_only_takes_exact_type(self):
        generic = {'key': 'cxyz0001', 'type': '餐后2小时', 'name': '午餐后', 'time': '12:30'}
        assert match_slot(generic, '餐后2小时', 15)      # 完全相同的泛称类型直接匹配
        assert not match_slot(generic, '早餐后2小时', 12)  # 不能抢走带餐次的具体类型

    def test_custom_pre_meal_slot(self):
        lunch_pre = {'key': 'cdef5678', 'type': '餐前', 'name': '午餐前', 'time': '11:30'}
        assert match_slot(lunch_pre, '餐前', 11)
        assert not match_slot(lunch_pre, '早餐后2小时', 11)

    def test_cgm_compliance_type(self):
        # 用户拍板（2026-11-25）：晚饭前/餐前按餐前标准（数值与空腹一致）；运动后/睡前按各自标准
        assert glucose_slots.cgm_compliance_type(self._by_key('fasting')) == '空腹'
        assert glucose_slots.cgm_compliance_type(self._by_key('pre_dinner')) == '餐前'
        assert glucose_slots.cgm_compliance_type({'type': '餐前'}) == '餐前'
        assert glucose_slots.cgm_compliance_type({'type': '晚饭前'}) == '餐前'
        assert glucose_slots.cgm_compliance_type({'type': '运动后'}) == '运动后'
        assert glucose_slots.cgm_compliance_type({'type': '睡前'}) == '睡前'
        assert glucose_slots.cgm_compliance_type({'type': '早餐后2小时'}) == '餐后2小时'


class TestPredictionPatternsAndPrompt:
    def test_default_patterns_unchanged(self):
        by_key = {s['key']: s for s in default_slots()}
        assert prediction_patterns(by_key['fasting']) == ['空腹', '早空腹']
        assert prediction_patterns(by_key['post_breakfast']) == ['早餐后', '餐后2小时', '餐后1小时']
        assert prediction_patterns(by_key['pre_dinner']) == ['晚饭前', '晚餐前', '餐前']

    def test_custom_slot_pattern_is_its_type(self):
        assert prediction_patterns({'key': 'cabc', 'type': '餐前'}) == ['餐前']

    def test_time_rules_text_lists_every_slot_then_meals(self):
        text = time_rules_text(default_slots())
        assert '- "空腹" / "早空腹" -> 07:15' in text
        assert '- "晚饭前" / "晚餐前" -> 17:30' in text
        assert '- "睡前" -> 22:00' in text
        assert '"早餐" -> 09:00（餐食记录）' in text
        custom, _ = validate_slots(_custom_payload())
        custom_text = time_rules_text(custom)
        assert '- "空腹" / "早空腹" -> 06:30' in custom_text      # 默认类别的同义词随类别恢复
        assert '- "餐前" -> 11:30' in custom_text

    def test_routine_line(self):
        assert glucose_slots.routine_line(default_slots()).startswith('- 07:15 空腹 | 11:00 早餐后2小时 | 14:30 午餐后2小时 | 17:30 晚饭前')

    def test_parser_prompt_uses_user_slots(self):
        """glucose_parser 的提示词时间规则跟着用户作息表走"""
        import glucose_parser
        slots, _ = validate_slots(_custom_payload())
        with patch('glucose_parser.call_ai', return_value='[]') as mock_ai, \
             patch('glucose_slots.get_slots', return_value=slots):
            glucose_parser.parse_glucose_input('空腹5.8', user_id=1)
        prompt = mock_ai.call_args[0][0]
        assert '- "空腹" / "早空腹" -> 06:30' in prompt
        assert '- 06:30 空腹 | 10:30 早餐后2小时 | 11:30 餐前' in prompt


# ============================================================
# 集成：保存接口 / 首页接线 / 预测落库时间
# ============================================================

class TestSlotsApi:
    def test_get_returns_defaults_for_fresh_user(self, client_authenticated, isolate_db):
        res = client_authenticated.get('/api/user/slots')
        assert res.status_code == 200
        data = res.get_json()['data']
        assert len(data['slots']) == 6 and len(data['defaults']) == 6
        assert '空腹' in data['types'] and data['limits']['max_slots'] == glucose_slots.MAX_SLOTS

    def test_post_saves_and_get_reads_back(self, client_authenticated, isolate_db):
        res = client_authenticated.post('/api/user/slots', json={'slots': _custom_payload()})
        assert res.status_code == 200, res.get_json()
        saved = res.get_json()['data']['slots']
        assert [s['time'] for s in saved] == ['06:30', '10:30', '11:30']
        assert saved[1]['predict'] is False

        again = client_authenticated.get('/api/user/slots').get_json()['data']['slots']
        assert [s['time'] for s in again] == ['06:30', '10:30', '11:30']
        assert again[0]['key'] == 'fasting'

        # 落库的是 JSON（中文不转义），经 get_user 读回来已是 list
        from user_manager import UserManager
        with client_authenticated.session_transaction() as sess:
            uid = sess['current_user_id']
        raw = UserManager().get_user(uid)['glucose_slots']
        assert isinstance(raw, list) and raw[2]['name'] == '午餐前'

    def test_post_invalid_is_rejected_and_keeps_old(self, client_authenticated, isolate_db):
        client_authenticated.post('/api/user/slots', json={'slots': _custom_payload()})
        res = client_authenticated.post('/api/user/slots', json={'slots': [
            {'type': '空腹', 'name': '空腹', 'time': '08:00'},
            {'type': '餐前', 'name': '餐前', 'time': '08:00'},
        ]})
        assert res.status_code == 400
        assert '同一时刻' in res.get_json()['message']
        again = client_authenticated.get('/api/user/slots').get_json()['data']['slots']
        assert [s['time'] for s in again] == ['06:30', '10:30', '11:30']

    def test_slots_are_per_user(self, client_authenticated, isolate_db):
        from user_manager import UserManager
        client_authenticated.post('/api/user/slots', json={'slots': _custom_payload()})
        other = UserManager().create_user('_other', '别人', {'name': '别人'})
        assert [s['time'] for s in slots_from_user(UserManager().get_user(other))] == [s['time'] for s in default_slots()]

    def test_requires_login(self, client):
        assert client.get('/api/user/slots').status_code in (302, 401)


class TestIndexAndDayOverview:
    def test_index_passes_slots_to_boot_data(self, client_authenticated, isolate_db):
        # 设置页编辑器只在开了血糖模块时显示；_test 新账号默认是基础模块集（不含血糖）
        from branding import ALL_MODULES
        client_authenticated.post('/api/user/modules', json={'enabled_modules': list(ALL_MODULES)})
        client_authenticated.post('/api/user/slots', json={'slots': _custom_payload()})
        html = client_authenticated.get('/').get_data(as_text=True)
        assert 'glucoseSlots:' in html
        assert 'glucoseSlotDefaults:' in html   # 出厂默认表也随页下发，前端回落不再自己硬编码
        assert '06:30' in html
        assert '血糖测量时间点' in html
        assert 'glucoseSlotEditor' in html

    def test_index_hides_editor_without_glucose_module(self, client_authenticated, isolate_db):
        html = client_authenticated.get('/').get_data(as_text=True)
        assert 'glucoseSlots:' in html          # 首屏数据总是带着（默认 6 个）
        assert 'glucoseSlotEditor' not in html  # 没开血糖就不显示编辑器

    def test_day_overview_uses_custom_slots(self, client_authenticated, isolate_db):
        from core.config import DB_NAME
        from utils.timezone import today_str as app_today_str
        client_authenticated.post('/api/user/slots', json={'slots': _custom_payload()})
        with client_authenticated.session_transaction() as sess:
            uid = sess['current_user_id']
        conn = sqlite3.connect(DB_NAME)
        conn.execute(
            "INSERT INTO records (user_id, value, unit, type, notes, timestamp, is_predicted) "
            "VALUES (?, 5.6, 'mmol/L', '空腹', '', ?, 0)", (uid, f"{app_today_str()} 06:28:00"))
        conn.commit()
        conn.close()

        res = client_authenticated.get('/api/day_overview')
        assert res.status_code == 200
        overview = res.get_json()['overview']
        assert [(s['key'], s['time'], s['type']) for s in overview][:2] == [
            ('fasting', '06:30', '空腹'), (overview[1]['key'], '10:30', '早餐后2小时')]
        assert overview[1]['key'].startswith('c')
        assert overview[0]['value'] == 5.6 and overview[0]['status'] == 'measured'
        assert overview[1]['value'] is None and overview[1]['status'] == 'pending'

    def test_day_overview_includes_target_range(self, client_authenticated, isolate_db):
        """实测槽位带 target 区间：结论行「偏高」提示用它算差值（用户拍板：比目标上限）。"""
        from core.config import DB_NAME
        from utils.timezone import today_str as app_today_str
        with client_authenticated.session_transaction() as sess:
            uid = sess['current_user_id']
        conn = sqlite3.connect(DB_NAME)
        conn.execute(
            "INSERT INTO records (user_id, value, unit, type, notes, timestamp, is_predicted) "
            "VALUES (?, 7.1, 'mmol/L', '空腹', '', ?, 0)", (uid, f"{app_today_str()} 07:15:00"))
        conn.commit()
        conn.close()

        res = client_authenticated.get('/api/day_overview')
        assert res.status_code == 200
        slot = res.get_json()['overview'][0]
        assert slot['key'] == 'fasting' and slot['value'] == 7.1
        assert slot['status'] == 'measured' and slot['compliance'] == 'high'
        assert slot['target']['min'] == 4.4 and slot['target']['max'] == 7.0

    def test_today_overview_includes_target_range(self, client_authenticated, isolate_db):
        """首屏 __BOOT__ 路径（get_dashboard_stats 的 today_overview）同样带 target。"""
        from core.config import DB_NAME
        from utils.timezone import today_str as app_today_str
        with client_authenticated.session_transaction() as sess:
            uid = sess['current_user_id']
        conn = sqlite3.connect(DB_NAME)
        conn.execute(
            "INSERT INTO records (user_id, value, unit, type, notes, timestamp, is_predicted) "
            "VALUES (?, 7.1, 'mmol/L', '空腹', '', ?, 0)", (uid, f"{app_today_str()} 07:15:00"))
        conn.commit()
        conn.close()

        from app import app
        from services.dashboard_service import get_dashboard_stats
        from utils.db import get_db
        with app.app_context():
            stats = get_dashboard_stats(get_db(), uid)
        slot = next(s for s in stats['today_overview'] if s['key'] == 'fasting')
        assert slot['status'] == 'measured' and slot['value'] == 7.1
        assert slot['compliance'] == 'high'
        assert slot['target']['min'] == 4.4 and slot['target']['max'] == 7.0

    def test_deviation_hint_render_paths_in_sync(self):
        """JS 结论行的差值提示与两个后端槽位构建器都要有 target（双路同步守卫）。"""
        with open('static/js/app.js', encoding='utf-8') as f:
            js = f.read()
        assert '比目标上限高' in js and '比目标下限低' in js
        assert '比理想值高' in js
        assert 'last.target' in js
        with open('routes/api_dashboard.py', encoding='utf-8') as f:
            api = f.read()
        with open('services/dashboard_service.py', encoding='utf-8') as f:
            svc = f.read()
        assert "slot_data['target'] = result['target']" in api
        assert "slot_data['target'] = result['target']" in svc

    def test_prediction_status_only_lists_predicted_slots(self, client_authenticated, isolate_db):
        client_authenticated.post('/api/user/slots', json={'slots': _custom_payload()})
        res = client_authenticated.get('/prediction_status')
        assert res.status_code == 200
        slots = res.get_json()['slots']
        # 空腹、午餐前参与预测；早餐后2小时关了预测，不列
        assert [(s['time'], s['name']) for s in slots] == [('06:30', '空腹'), ('11:30', '餐前')]


class TestPredictionUsesSlotTime:
    def test_fpg_prediction_lands_on_custom_fasting_time(self, isolate_db):
        from core.config import DB_NAME
        from services.prediction_service import predict_morning_fpg
        from utils.timezone import now as app_now
        now = app_now()
        today_str = now.strftime('%Y-%m-%d')
        yesterday = (now - datetime.timedelta(days=1)).strftime('%Y-%m-%d')

        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute("INSERT OR IGNORE INTO app_users (id, username, display_name) VALUES (1, 'u1', '甲')")
        c.execute("INSERT OR IGNORE INTO user_profiles (user_id) VALUES (1)")
        c.execute("INSERT INTO records (user_id, value, unit, type, notes, timestamp, is_predicted, calories) "
                  "VALUES (1, 0, 'kcal', '早餐', '', ?, 0, 400)", (f"{yesterday} 07:30:00",))
        c.execute("INSERT INTO records (user_id, value, unit, type, notes, timestamp, is_predicted) "
                  "VALUES (1, 6.0, 'mmol/L', '空腹', '', ?, 0)", (f"{yesterday} 06:30:00",))
        conn.commit()
        conn.close()

        conn2 = sqlite3.connect(DB_NAME)
        conn2.row_factory = sqlite3.Row
        slots, _ = validate_slots(_custom_payload())
        with patch('services.prediction_service.AI_AVAILABLE', True), \
             patch('services.prediction_service.call_ai',
                   return_value='{"predicted_value": 5.9, "reasoning": "ok"}') as mock_ai:
            predict_morning_fpg(conn2, user_id=1, slots=slots)  # 成功时函数不返回值，看库里
        prompt = mock_ai.call_args[0][0]
        assert '06:30' in prompt and '07:15' not in prompt

        row = conn2.execute(
            "SELECT timestamp FROM records WHERE user_id = 1 AND type = '空腹' AND is_predicted = 1 "
            "AND DATE(timestamp) = ?", (today_str,)).fetchone()
        assert row['timestamp'] == f'{today_str} 06:30:00'
        conn2.close()

    def test_default_slots_keep_0715(self):
        assert fasting_time(None) == '07:15'
        assert prediction_slots(default_slots())[0] == {'type': '早餐后2小时', 'time': '11:00:00'}


class TestSlotOrdering:
    """槽位按时刻升序保存与显示：新增的槽位自动落进一天的时间线，不挂在表尾

    背景：添加槽位曾固定 push 到末尾，首页卡片按保存顺序渲染，
    「午餐前 11:30」会排在「睡前 22:00」后面。
    """

    def test_validate_slots_sorts_by_time(self):
        payload = [
            {'type': '睡前', 'name': '睡前', 'time': '22:00'},
            {'type': '空腹', 'name': '空腹', 'time': '06:30'},
            {'type': '餐前', 'name': '午餐前', 'time': '11:30'},
        ]
        slots, error = validate_slots(payload)
        assert error is None
        assert [s['time'] for s in slots] == ['06:30', '11:30', '22:00']

    def test_stored_slots_sorted_on_read(self):
        raw = json.dumps([
            {'type': '睡前', 'name': '睡前', 'time': '22:00'},
            {'type': '空腹', 'name': '空腹', 'time': '06:30'},
        ], ensure_ascii=False)
        slots = slots_from_user({'glucose_slots': raw})
        assert [s['time'] for s in slots] == ['06:30', '22:00']

    def test_already_sorted_payload_unchanged(self):
        payload = [
            {'type': '空腹', 'name': '空腹', 'time': '06:30'},
            {'type': '餐后2小时', 'name': '午后', 'time': '14:00'},
        ]
        slots, error = validate_slots(payload)
        assert error is None
        assert [s['type'] for s in slots] == ['空腹', '餐后2小时']
