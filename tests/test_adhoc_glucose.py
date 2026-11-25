"""
「其他时间」随手记血糖（第 3 步）：后端 ad_hoc 放行 + 首页入口 + 快速录入时间栏 + 识别预览时间可改

背景：原来血糖记录「同类型同日只许一条」，突发情况在别的时间再测一次会被当成重复拒掉；
快速录入又把时间钉死在槽位时刻，真实测量时刻丢失。现在：
  - 首页血糖卡片下有「＋ 其他时间测了？记一笔」，存 type='临时'，一天可多条
  - 长按槽位录入时弹窗里有「测量时间」，默认现在（改旧记录默认原时间），可改
  - AI 识别预览里的时间是输入框，不对可以直接改
"""
import os
import sqlite3

from utils.timezone import today_str as app_today_str


def _today_hm(hhmm):
    return f"{app_today_str()} {hhmm}:00"


class TestAdHocAdd:
    def test_ad_hoc_allows_multiple_readings_same_day(self, client_authenticated, isolate_db):
        base = {'unit': 'mmol/L', 'type': '临时', 'ad_hoc': True}
        r1 = client_authenticated.post('/add', json={**base, 'value': 4.8, 'timestamp': _today_hm('10:00'), 'notes': '有点头晕'})
        r2 = client_authenticated.post('/add', json={**base, 'value': 5.2, 'timestamp': _today_hm('15:30')})
        assert r1.status_code == 200, r1.get_json()
        assert r2.status_code == 200, r2.get_json()

        from core.config import DB_NAME
        with client_authenticated.session_transaction() as sess:
            uid = sess['current_user_id']
        conn = sqlite3.connect(DB_NAME)
        rows = conn.execute("SELECT value, timestamp, notes, is_predicted FROM records "
                            "WHERE user_id = ? AND type = '临时' ORDER BY timestamp", (uid,)).fetchall()
        conn.close()
        assert [(r[0], r[1][11:16], r[2]) for r in rows] == [(4.8, '10:00', '有点头晕'), (5.2, '15:30', '')]
        assert all(r[3] == 0 for r in rows)

    def test_without_flag_same_type_same_day_still_rejected(self, client_authenticated, isolate_db):
        """AI 解析 / MCP / 批量导入没有 ad_hoc 标记，重复保护原样生效"""
        base = {'unit': 'mmol/L', 'type': '空腹'}
        r1 = client_authenticated.post('/add', json={**base, 'value': 5.5, 'timestamp': _today_hm('07:15')})
        r2 = client_authenticated.post('/add', json={**base, 'value': 5.9, 'timestamp': _today_hm('09:40')})
        assert r1.status_code == 200
        assert r2.status_code == 409
        assert r2.get_json()['error_type'] == 'duplicate'

    def test_ad_hoc_flag_cannot_bypass_regular_slot_duplicate_check(self, client_authenticated, isolate_db):
        """只有「临时」能绕过同日同类型保护，给空腹私加标记也不行"""
        base = {'unit': 'mmol/L', 'type': '空腹', 'ad_hoc': True}
        r1 = client_authenticated.post('/add', json={**base, 'value': 5.5, 'timestamp': _today_hm('07:15')})
        r2 = client_authenticated.post('/add', json={**base, 'value': 5.9, 'timestamp': _today_hm('09:40')})
        assert r1.status_code == 200
        assert r2.status_code == 409
        assert r2.get_json()['error_type'] == 'duplicate'

    def test_ad_hoc_still_rejects_bad_value(self, client_authenticated, isolate_db):
        res = client_authenticated.post('/add', json={'value': 99, 'unit': 'mmol/L', 'type': '临时',
                                                      'timestamp': _today_hm('10:00'), 'ad_hoc': True})
        # 超范围不是硬拒（收集警告）就是 4xx，总之不能悄悄成功成一条正常记录
        assert res.status_code != 200 or (res.get_json().get('data') or {}).get('warnings')


class TestAdHocShowsInDayData:
    def test_ad_hoc_keeps_real_time_and_is_not_a_slot_record(self, client_authenticated, isolate_db):
        from core.config import DB_NAME
        client_authenticated.post('/add', json={'value': 4.8, 'unit': 'mmol/L', 'type': '临时',
                                                'timestamp': _today_hm('15:20'), 'ad_hoc': True})
        with client_authenticated.session_transaction() as sess:
            uid = sess['current_user_id']
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT timestamp, is_predicted FROM records WHERE user_id = ? AND type = '临时'", (uid,)).fetchone()
        conn.close()
        assert row['timestamp'] == _today_hm('15:20')   # 没被改写成任何槽位时刻
        assert row['is_predicted'] == 0

        # 「临时」不占槽位：日概览里没有任何槽位显示它
        res = client_authenticated.get('/api/day_overview')
        assert all(s['status'] == 'pending' for s in res.get_json()['overview'])


class TestFrontendWiring:
    @staticmethod
    def _enable_glucose(client_authenticated):
        from branding import ALL_MODULES
        client_authenticated.post('/api/user/modules', json={'enabled_modules': list(ALL_MODULES)})

    def test_index_has_adhoc_entry_when_glucose_on(self, client_authenticated, isolate_db):
        self._enable_glucose(client_authenticated)
        html = client_authenticated.get('/').get_data(as_text=True)
        assert "openGlucoseInput('_adhoc')" in html
        assert '其他时间测了' in html

    def test_index_hides_adhoc_without_glucose_module(self, client_authenticated, isolate_db):
        html = client_authenticated.get('/').get_data(as_text=True)
        assert "openGlucoseInput('_adhoc')" not in html

    def test_app_js_has_time_field_and_preview_editor(self):
        with open(os.path.join('static', 'js', 'app.js'), encoding='utf-8') as fh:
            js = fh.read()
        assert 'id="glucoseInputTime"' in js               # 快速录入弹窗有测量时间栏
        assert 'id="glucoseInputDate"' in js               # 快速录入弹窗有日期栏（可补记过去的日子）
        assert '>血糖值</label>' in js                      # 数值输入框有明确标签，老人不用猜空框是填什么

    def test_app_js_voice_errors_are_never_silent(self):
        """语音已改走自建 ASR（蚂蚁百灵）：录音/上传的每个失败路径都要有人话提示"""
        with open(os.path.join('static', 'js', 'app.js'), encoding='utf-8') as fh:
            js = fh.read()
        assert 'encodeWav' in js                            # 前端自封 WAV（上游只收 wav/mp3）
        assert '/api/chat/speech_to_text' in js             # 自建转写端点
        assert '不支持录音' in js                            # 非HTTPS 等环境提前解释，不静默
        assert '麦克风不可用' in js                           # 权限被拒有人话提示
        assert '已达 30 秒录音上限' in js                     # 上游 30 秒上限自动停止并告知
        assert 'webkitSpeechRecognition' not in js          # 不再依赖浏览器语音实现（Chrome 国内不可用）
        assert "ad_hoc: isAdhoc" in js and "upsert: !isAdhoc" in js
        assert "type: label || ''" in js and "isAdhoc ? '临时'" in js
        assert 'function previewDatetimeInput' in js and 'function updateParsedDatetime' in js
        assert 'lastOverviewSlots' in js                      # 改旧记录时预填原时间
