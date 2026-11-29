"""用药变量分离 + Garmin 生理指标接入分析 的测试。

- sync_daily_metrics：指标提取（含 Garmin 嵌套形状）、逐日容错、增量重拉、upsert 更新
- generate_health_analysis：临时用药节、Garmin 生理指标节的存在/消失断言
"""
import sqlite3
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

# ============================================================
# sync_daily_metrics（mock 客户端 + 内存 SQLite）
# ============================================================

SCHEMA = """
CREATE TABLE IF NOT EXISTS garmin_daily_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    resting_hr INTEGER,
    hrv INTEGER,
    sleep_minutes INTEGER,
    deep_sleep_minutes INTEGER,
    light_sleep_minutes INTEGER,
    rem_sleep_minutes INTEGER,
    awake_minutes INTEGER,
    sleep_score INTEGER,
    stress_avg INTEGER,
    body_battery_high INTEGER,
    body_battery_low INTEGER,
    spo2_avg INTEGER,
    synced_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (user_id, date));
CREATE TABLE IF NOT EXISTS garmin_sync_states (
    user_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    last_attempt_at DATETIME,
    last_success_at DATETIME,
    last_error TEXT,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP);
"""


class FakeClient:
    """返回形状照抄生产实测（2026-11-26 服务器逐键核对过），卡住提取逻辑。"""

    def get_rhr_day(self, d):
        return {
            'userProfileId': 144527190,
            'allMetrics': {'metricsMap': {
                'WELLNESS_RESTING_HEART_RATE': [{'value': 56.0, 'calendarDate': d}],
            }},
            'groupedMetrics': None,
        }

    def get_hrv_data(self, d):
        return {'hrv': {'lastNightAvg': 48.3}}

    def get_sleep_data(self, d):
        return {
            'dailySleepDTO': {
                'sleepTimeSeconds': 25200,
                'deepSleepSeconds': 4800,
                'lightSleepSeconds': 14400,
                'remSleepSeconds': 4200,
                'awakeSleepSeconds': 1800,
            },
            'sleepScores': {'overall': {'value': 78}},
        }

    def get_stress_data(self, d):
        return {'calendarDate': d, 'avgStressLevel': 25, 'maxStressLevel': 98}

    def get_body_battery(self, d):
        # 实测是 [{...}] 列表形状，charged 是全天序列
        return [{'charged': [45, 78]}]

    def get_spo2_data(self, d):
        # 手表没记血氧时这些键都是 null —— 属实，不算提取失败
        return {'calendarDate': d, 'averageSpO2': 96.0, 'lowestSpO2': 91,
                'avgSleepSpO2': None, 'spO2HourlyAverages': None}


class BoomClient:
    """所有指标接口都炸：整天应该计 failed，不落行。"""

    def __getattr__(self, name):
        def _raise(*a, **k):
            raise Exception('boom')
        return _raise


class NoStressClient(FakeClient):
    def get_stress_data(self, d):
        raise Exception('stress boom')


def make_conn(seed_rows=()):
    conn = sqlite3.connect(':memory:')
    conn.executescript(SCHEMA)
    for r in seed_rows:
        conn.execute(
            "INSERT INTO garmin_daily_metrics (user_id, date, resting_hr, hrv) VALUES (?,?,?,?)", r)
    return conn


@pytest.fixture
def sync_env():
    """隔离同步依赖：假客户端 + 内存库 + 固定「今天」。"""
    conn = make_conn()
    with patch('services.garmin_service.app_today', return_value=date(2026, 11, 24)), \
         patch('services.garmin_service._get_client', return_value=FakeClient()), \
         patch('services.garmin_service.get_raw_conn', return_value=conn), \
         patch('services.garmin_service.put_raw_conn'):
        yield conn
    conn.close()


class TestSyncDailyMetrics:
    def test_extract_and_insert_fresh(self, sync_env):
        """7 天全量首同步：提取正确、当天未结束不收。"""
        from services.garmin_service import sync_daily_metrics
        result = sync_daily_metrics(1, days=7)
        assert result['synced'] == 7
        assert result['failed'] == 0
        row = sync_env.execute(
            "SELECT resting_hr, hrv, sleep_minutes, deep_sleep_minutes, rem_sleep_minutes,"
            " awake_minutes, sleep_score, stress_avg, body_battery_high, spo2_avg"
            " FROM garmin_daily_metrics WHERE user_id=1 AND date='2026-11-23'"
        ).fetchone()
        # 56 | 48.3→48 | 25200s→420 | 4800s→80 | 4200s→70 | 1800s→30 | 78 | 25 | 78(列表取max) | 96
        assert row == (56, 48, 420, 80, 70, 30, 78, 25, 78, 96)
        assert sync_env.execute(
            "SELECT COUNT(*) FROM garmin_daily_metrics WHERE date='2026-11-24'").fetchone()[0] == 0

    def test_today_included_with_env_flag(self, sync_env, monkeypatch):
        """GARMIN_SYNC_TODAY=1 时强制把今天也收进来。"""
        from services.garmin_service import sync_daily_metrics
        monkeypatch.setenv('GARMIN_SYNC_TODAY', '1')
        result = sync_daily_metrics(1, days=7)
        assert result['synced'] == 8
        assert sync_env.execute(
            "SELECT COUNT(*) FROM garmin_daily_metrics WHERE date='2026-11-24'"
        ).fetchone()[0] == 1

    def test_incremental_repulls_last_day(self, sync_env):
        """增量：从最后已同步那天重拉（upsert 幂等），旧的不完整数据被刷新。"""
        from services.garmin_service import sync_daily_metrics
        sync_env.execute(
            "INSERT INTO garmin_daily_metrics (user_id, date, resting_hr, hrv) VALUES (1, '2026-11-20', 75, NULL)")
        result = sync_daily_metrics(1, days=7)
        # 起点 17 被推到 20：重拉 20 + 新收 21/22/23
        assert result['synced'] == 4
        assert result['from'] == '2026-11-20'
        refreshed = sync_env.execute(
            "SELECT resting_hr FROM garmin_daily_metrics WHERE user_id=1 AND date='2026-11-20'"
        ).fetchone()[0]
        assert refreshed == 56, "已存在的行应被 ON CONFLICT UPDATE 刷新"

    def test_backfill_repulls_full_window(self, sync_env):
        """backfill=True 忽略增量起点，按 days 全窗口重拉（修复旧数据用）。"""
        from services.garmin_service import sync_daily_metrics
        sync_env.execute(
            "INSERT INTO garmin_daily_metrics (user_id, date, resting_hr, hrv) VALUES (1, '2026-11-20', 75, NULL)")
        result = sync_daily_metrics(1, days=7, backfill=True)
        assert result['from'] == '2026-11-17'
        assert result['synced'] == 7
        refreshed = sync_env.execute(
            "SELECT resting_hr FROM garmin_daily_metrics WHERE user_id=1 AND date='2026-11-20'"
        ).fetchone()[0]
        assert refreshed == 56

    def test_all_metrics_failed_counts_failed(self, sync_env):
        """整天全炸：计入 failed，不落行，不抛异常。"""
        from services.garmin_service import sync_daily_metrics
        with patch('services.garmin_service._get_client', return_value=BoomClient()):
            result = sync_daily_metrics(1, days=7)
        assert result['synced'] == 0
        assert result['failed'] == 7
        assert sync_env.execute(
            "SELECT COUNT(*) FROM garmin_daily_metrics WHERE user_id=1").fetchone()[0] == 0

    def test_single_metric_failure_keeps_day(self, sync_env):
        """只有压力接口炸：该天照常落行，stress_avg 为 NULL，不算 failed。"""
        from services.garmin_service import sync_daily_metrics
        with patch('services.garmin_service._get_client', return_value=NoStressClient()):
            result = sync_daily_metrics(1, days=7)
        assert result['synced'] == 7
        assert result['failed'] == 0
        row = sync_env.execute(
            "SELECT resting_hr, stress_avg FROM garmin_daily_metrics WHERE user_id=1 AND date='2026-11-23'"
        ).fetchone()
        assert row == (56, None)


# ============================================================
# generate_health_analysis：临时用药节 + Garmin 节
# ============================================================

EMPTY_FETCHALL = [[], [], [], [], [], [], [], []]


class TestTempMedVariableSection:
    @patch('services.health_service.AI_AVAILABLE', True)
    @patch('services.health_service.call_ai')
    def test_temp_meds_listed_in_prompt_and_summary(self, mock_ai):
        """临时用药逐条进 6b 节，med_summary 追加次数。"""
        from services.health_service import generate_health_analysis
        mock_ai.return_value = "综合健康得分: 82"
        mock_c = MagicMock()
        mock_c.fetchone.side_effect = [None, None]
        mock_c.fetchall.side_effect = [
            [], [], [], [], [],
            [('布洛芬', '头痛', '2024-06-03 14:30:00'),
             ('对乙酰氨基酚', '', '2024-06-04 08:00:00')],
            [], [],
        ]
        mock_db = MagicMock()
        mock_db.cursor.return_value = mock_c

        result = generate_health_analysis(mock_db, user_id=1, is_auto=False)
        assert result['success'] is True
        prompt = mock_ai.call_args[0][0]
        assert '## 6b. 临时用药与近期新增（重点关注的变量）' in prompt
        assert '布洛芬（06-03 14:30）：头痛' in prompt
        assert '对乙酰氨基酚（06-04 08:00）' in prompt
        assert '长期用药只是背景' in prompt
        # INSERT 参数 med_summary（第 6 个参数）追加临时次数
        insert_args = mock_c.execute.call_args_list[-1][0][1]
        assert '临时用药 2 次' in insert_args[5]

    @patch('services.health_service.AI_AVAILABLE', True)
    @patch('services.health_service.call_ai')
    def test_new_longterm_med_marked_as_new(self, mock_ai):
        """窗口内新开的长期处方识别为「新增」。"""
        from services.health_service import generate_health_analysis
        mock_ai.return_value = "综合健康得分: 80"
        mock_c = MagicMock()
        mock_c.fetchone.side_effect = [None, None]
        mock_c.fetchall.side_effect = [
            [], [], [], [],
            [('阿托伐他汀', '20mg', '1', '片', 2, '晚餐后', 'long_term',
              date.today().isoformat(), '')],
            [], [], [],
        ]
        mock_db = MagicMock()
        mock_db.cursor.return_value = mock_c

        generate_health_analysis(mock_db, user_id=1, is_auto=False)
        prompt = mock_ai.call_args[0][0]
        assert '阿托伐他汀（20mg），' + date.today().isoformat() + ' 新增' in prompt

    @patch('services.health_service.AI_AVAILABLE', True)
    @patch('services.health_service.call_ai')
    def test_no_temp_meds_no_fake_section_content(self, mock_ai):
        """没有临时用药时，6b 节明确说没有，而不是留空白。"""
        from services.health_service import generate_health_analysis
        mock_ai.return_value = "综合健康得分: 80"
        mock_c = MagicMock()
        mock_c.fetchone.side_effect = [None, None]
        mock_c.fetchall.side_effect = [[], [], [], [], [], [], [], []]
        mock_db = MagicMock()
        mock_db.cursor.return_value = mock_c

        generate_health_analysis(mock_db, user_id=1, is_auto=False)
        prompt = mock_ai.call_args[0][0]
        assert '窗口内没有临时用药' in prompt
        assert '临时用药' not in mock_c.execute.call_args_list[-1][0][1][5]


class TestGarminSection:
    @patch('services.health_service.AI_AVAILABLE', True)
    @patch('services.health_service.call_ai')
    def test_garmin_section_present_with_data(self, mock_ai):
        """有同步数据 → 第 8 节给出均值、短睡夜数和上一周期对比。"""
        from services.health_service import generate_health_analysis
        mock_ai.return_value = "综合健康得分: 85"
        mock_c = MagicMock()
        # fetchone #1 = 上一周期聚合（7 列全 None），#2 = Garmin 双窗口聚合（10 列）
        mock_c.fetchone.side_effect = [
            (None,) * 7,
            (68, 55, 420, 30, 96, 2, 7, 70, 60, 450),
        ]
        mock_c.fetchall.side_effect = [[], [], [], [], [], [], [], []]
        mock_db = MagicMock()
        mock_db.cursor.return_value = mock_c

        result = generate_health_analysis(mock_db, user_id=1, is_auto=False)
        assert result['success'] is True
        prompt = mock_ai.call_args[0][0]
        assert '## 8. 生理指标（Garmin 手表）' in prompt
        assert '静息心率：平均 68 次/分（上一周期 70）' in prompt
        assert 'HRV（心率变异度）：平均 55 ms' in prompt
        assert '睡眠：平均 7.0 小时/晚' in prompt
        assert '不足 6 小时的有 2 晚' in prompt
        assert '（上一周期 60.0' in prompt or '（上一周期 7.5' in prompt
        assert '压力（手表估测）：日均值 30' in prompt
        assert '血氧：平均 96%' in prompt

    @patch('services.health_service.AI_AVAILABLE', True)
    @patch('services.health_service.call_ai')
    def test_garmin_section_fallback_without_data(self, mock_ai):
        """没绑表/没数据 → 保留节头但写明没有数据。"""
        from services.health_service import generate_health_analysis
        mock_ai.return_value = "综合健康得分: 80"
        mock_c = MagicMock()
        mock_c.fetchone.side_effect = [None, None]
        mock_c.fetchall.side_effect = [[], [], [], [], [], [], [], []]
        mock_db = MagicMock()
        mock_db.cursor.return_value = mock_c

        generate_health_analysis(mock_db, user_id=1, is_auto=False)
        prompt = mock_ai.call_args[0][0]
        assert '## 8. 生理指标（Garmin 手表）' in prompt
        assert '未绑定 Garmin 或无同步数据' in prompt
        assert '静息心率' not in prompt

    @patch('services.health_service.AI_AVAILABLE', True)
    @patch('services.health_service.settings.is_glucose_module_enabled', return_value=False)
    @patch('services.health_service.call_ai')
    def test_nonglucose_user_garmin_only_when_data(self, mock_ai, _mock_flag):
        """非血糖用户：无数据时整个 Garmin 节不出现，有数据才追加。"""
        from services.health_service import generate_health_analysis
        mock_ai.return_value = "综合健康得分: 75"
        mock_c = MagicMock()
        mock_c.fetchone.side_effect = [None, None]
        mock_c.fetchall.side_effect = [[], [], [], [], [], [], [], []]
        mock_db = MagicMock()
        mock_db.cursor.return_value = mock_c

        result = generate_health_analysis(mock_db, user_id=1, is_auto=False)
        assert result['success'] is True
        prompt = mock_ai.call_args[0][0]
        assert '生理指标（Garmin 手表）' not in prompt

        # 有数据 → 节出现
        mock_c2 = MagicMock()
        mock_c2.fetchone.side_effect = [
            (None,) * 7,
            (58, None, None, None, None, None, None, None, None, None),
        ]
        mock_c2.fetchall.side_effect = [[], [], [], [], [], [], [], []]
        mock_db2 = MagicMock()
        mock_db2.cursor.return_value = mock_c2
        generate_health_analysis(mock_db2, user_id=1, is_auto=False)
        prompt2 = mock_ai.call_args[0][0]
        assert '生理指标（Garmin 手表）' in prompt2
        assert '静息心率：平均 58 次/分' in prompt2


# ============================================================
# 首页分析卡片手表徽章
# ============================================================

class TestGarminBadge:
    def _with_conn(self, rows):
        conn = make_conn()
        for r in rows:
            conn.execute(
                "INSERT INTO garmin_daily_metrics (user_id, date, resting_hr, sleep_minutes)"
                " VALUES (?,?,?,?)", r)
        return conn

    def test_badge_with_sleep_and_rhr(self):
        from services.garmin_service import get_latest_metrics_badge
        conn = self._with_conn([(1, '2026-11-24', 62, 396)])
        with patch('services.garmin_service.get_raw_conn', return_value=conn), \
             patch('services.garmin_service.put_raw_conn'):
            assert get_latest_metrics_badge(1) == '昨晚睡眠 6.6 小时 · 静息心率 62'
        conn.close()

    def test_badge_rhr_only(self):
        from services.garmin_service import get_latest_metrics_badge
        conn = self._with_conn([(1, '2026-11-24', 58, None)])
        with patch('services.garmin_service.get_raw_conn', return_value=conn), \
             patch('services.garmin_service.put_raw_conn'):
            assert get_latest_metrics_badge(1) == '静息心率 58'
        conn.close()

    def test_badge_no_rows_returns_none(self):
        from services.garmin_service import get_latest_metrics_badge
        conn = make_conn()
        with patch('services.garmin_service.get_raw_conn', return_value=conn), \
             patch('services.garmin_service.put_raw_conn'):
            assert get_latest_metrics_badge(1) is None
        conn.close()

    def test_badge_all_null_returns_none(self):
        from services.garmin_service import get_latest_metrics_badge
        conn = self._with_conn([(1, '2026-11-24', None, None)])
        with patch('services.garmin_service.get_raw_conn', return_value=conn), \
             patch('services.garmin_service.put_raw_conn'):
            assert get_latest_metrics_badge(1) is None
        conn.close()

    def test_badge_uses_latest_day(self):
        from services.garmin_service import get_latest_metrics_badge
        conn = self._with_conn([(1, '2026-11-23', 70, 500), (1, '2026-11-24', 56, 420)])
        with patch('services.garmin_service.get_raw_conn', return_value=conn), \
             patch('services.garmin_service.put_raw_conn'):
            assert get_latest_metrics_badge(1) == '昨晚睡眠 7.0 小时 · 静息心率 56'
        conn.close()


class TestBadgeFrontendSync:
    """模板与 JS 双渲染路径必须同步：徽章渲染 + 用药空占位让位规则。"""

    def test_both_paths_render_garmin_badge(self):
        with open('templates/index.html', encoding='utf-8') as f:
            tpl = f.read()
        with open('static/js/app.js', encoding='utf-8') as f:
            js = f.read()
        # 模板：条件 + 渲染 + 用药让位规则
        assert tpl.count('latest_analysis.garmin_badge') >= 3
        assert 'bi-smartwatch' in tpl
        assert "medication_summary == '未登记用药'" in tpl
        # JS：同一条规则 + 同一个图标
        assert 'garmin_badge' in js
        assert 'bi-smartwatch' in js
        assert "medSummary === '未登记用药'" in js
        assert 'showMedBadge' in js


class TestLatestAnalysisBadgeRoute:
    def test_route_attaches_badge(self, client_authenticated, app):
        import sqlite3 as _sq

        from core.config import get_db_name
        conn = _sq.connect(get_db_name())
        try:
            uid = conn.execute(
                "SELECT id FROM app_users WHERE username = '_test'").fetchone()[0]
            conn.execute(
                "INSERT INTO garmin_daily_metrics (user_id, date, resting_hr, sleep_minutes)"
                " VALUES (?,?,?,?)", (uid, '2026-11-25', 58, 420))
            conn.execute(
                "INSERT INTO health_analyses (analysis_date, health_score, medication_summary,"
                " full_analysis, is_auto_generated, user_id, days)"
                " VALUES ('2026-11-26', 80, '在用 3 项', '## 分析\n正常', 0, ?, 7)", (uid,))
            conn.commit()
        finally:
            conn.close()
        resp = client_authenticated.get('/get_latest_analysis')
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['medication_summary'] == '在用 3 项'
        assert data['garmin_badge'] == '昨晚睡眠 7.0 小时 · 静息心率 58'

    def test_route_without_garmin_rows_no_badge(self, client_authenticated, app):
        import sqlite3 as _sq

        from core.config import get_db_name
        conn = _sq.connect(get_db_name())
        try:
            uid = conn.execute(
                "SELECT id FROM app_users WHERE username = '_test'").fetchone()[0]
            conn.execute(
                "INSERT INTO health_analyses (analysis_date, health_score, medication_summary,"
                " full_analysis, is_auto_generated, user_id, days)"
                " VALUES ('2026-11-26', 75, '未登记用药', '## 分析\n正常', 0, ?, 7)", (uid,))
            conn.commit()
        finally:
            conn.close()
        resp = client_authenticated.get('/get_latest_analysis')
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['garmin_badge'] is None


# ============================================================
# 首页「今日记录」身体数据卡
# ============================================================

class TestTodayGarminCard:
    def test_full_metrics_helper(self):
        from services.garmin_service import get_latest_metrics_full
        conn = make_conn()
        conn.execute(
            "INSERT INTO garmin_daily_metrics (user_id, date, resting_hr, hrv, sleep_minutes,"
            " deep_sleep_minutes, sleep_score, stress_avg, body_battery_high, spo2_avg)"
            " VALUES (1, '2026-11-25', 56, 25, 395, 116, 74, 40, 60, NULL)")
        with patch('services.garmin_service.get_raw_conn', return_value=conn), \
             patch('services.garmin_service.put_raw_conn'):
            data = get_latest_metrics_full(1)
        conn.close()
        assert data['date'] == '2026-11-25'
        assert data['sleep_hours'] == 6.6
        assert data['resting_hr'] == 56 and data['hrv'] == 25
        assert data['spo2_avg'] is None  # 没记血氧 → 卡片隐藏该行

    def test_full_metrics_none_when_no_rows(self):
        from services.garmin_service import get_latest_metrics_full
        conn = make_conn()
        with patch('services.garmin_service.get_raw_conn', return_value=conn), \
             patch('services.garmin_service.put_raw_conn'):
            assert get_latest_metrics_full(1) is None
        conn.close()

    def test_metrics_for_date_never_falls_back_to_another_day(self):
        from services.garmin_service import get_metrics_for_date
        conn = make_conn([
            (1, '2026-11-27', 56, 25),
            (1, '2026-11-28', 60, 30),
        ])
        with patch('services.garmin_service.get_raw_conn', return_value=conn), \
             patch('services.garmin_service.put_raw_conn'):
            assert get_metrics_for_date(1, '2026-11-27')['resting_hr'] == 56
            assert get_metrics_for_date(1, '2026-11-28')['resting_hr'] == 60
            assert get_metrics_for_date(1, '2026-11-26') is None
        conn.close()

    def test_home_shows_body_data_card_with_data(self, client_authenticated, isolate_db):
        """首页只展示今天的数据，且身体数据卡位于用药卡之前。"""
        import sqlite3 as _sq

        from core.config import get_db_name
        conn = _sq.connect(get_db_name())
        uid = conn.execute("SELECT id FROM app_users WHERE username = '_test'").fetchone()[0]
        conn.execute(
            "INSERT INTO garmin_daily_metrics (user_id, date, resting_hr, hrv, sleep_minutes,"
            " deep_sleep_minutes, sleep_score, stress_avg, body_battery_high)"
            " VALUES (?,?,?,?,?,?,?,?,?)", (uid, date.today().isoformat(), 56, 25, 395, 116, 74, 40, 60))
        conn.commit()
        conn.close()
        with patch('services.garmin_service.has_garmin_binding', return_value=False):
            html = client_authenticated.get('/').get_data(as_text=True)
        assert '昨晚睡眠' in html and '静息心率' in html and '身体电量' in html
        assert '🔋' in html and '身体数据' in html
        assert html.index('data-quick-card="garmin"') < html.index('data-quick-card="medication"'), \
            '身体数据卡应在用药卡之前'

    def test_home_does_not_use_previous_day_when_today_is_empty(self, client_authenticated, isolate_db):
        """今天没数据就显示空卡，不能拿最近一条昨天数据顶替。"""
        import sqlite3 as _sq

        from core.config import get_db_name
        conn = _sq.connect(get_db_name())
        uid = conn.execute("SELECT id FROM app_users WHERE username = '_test'").fetchone()[0]
        conn.execute(
            "INSERT INTO garmin_daily_metrics (user_id, date, resting_hr) VALUES (?, '2000-01-01', 56)", (uid,))
        conn.commit()
        conn.close()
        html = client_authenticated.get('/').get_data(as_text=True)
        assert 'data-quick-card="garmin"' in html
        assert '等待今天同步' in html or '今天暂无身体数据' in html
        assert f'{date.today().isoformat()[5:]} 数据' in html
        assert '静息心率 56bpm' not in html

    def test_day_overview_garmin_follows_requested_date(self, client_authenticated, isolate_db):
        """前一天/后一天各自返回当天指标；缺失日期返回 None。"""
        import sqlite3 as _sq

        from core.config import get_db_name
        conn = _sq.connect(get_db_name())
        uid = conn.execute("SELECT id FROM app_users WHERE username = '_test'").fetchone()[0]
        conn.executemany(
            "INSERT INTO garmin_daily_metrics (user_id, date, resting_hr, hrv, sleep_minutes,"
            " deep_sleep_minutes, sleep_score, stress_avg, body_battery_high)"
            " VALUES (?,?,?,?,?,?,?,?,?)", [
                (uid, '2026-11-27', 56, 25, 395, 116, 74, 40, 60),
                (uid, '2026-11-28', 60, 30, 420, 120, 80, 35, 70),
            ])
        conn.commit()
        conn.close()

        previous = client_authenticated.get('/api/day_overview?date=2026-11-27').get_json()
        current = client_authenticated.get('/api/day_overview?date=2026-11-28').get_json()
        missing = client_authenticated.get('/api/day_overview?date=2026-11-26').get_json()
        assert previous['garmin']['date'] == '2026-11-27'
        assert previous['garmin']['resting_hr'] == 56
        assert current['garmin']['date'] == '2026-11-28'
        assert current['garmin']['resting_hr'] == 60
        assert missing['garmin'] is None

    def test_home_hides_body_data_card_without_data(self, client_authenticated, isolate_db):
        """未绑定且没有任何历史数据 → 不显示身体数据卡。"""
        with patch('services.garmin_service.has_garmin_binding', return_value=False):
            html = client_authenticated.get('/').get_data(as_text=True)
        assert 'data-quick-card="garmin"' not in html


class TestGarminMetricRegressions:
    def test_rate_limit_stops_remaining_metric_requests(self):
        """限流不是单指标空数据：立即中止，不能继续打后续接口。"""
        from services.garmin_service import (
            GarminConnectTooManyRequestsError,
            sync_daily_metrics,
        )
        conn = make_conn()
        client = MagicMock()
        client.get_rhr_day.side_effect = GarminConnectTooManyRequestsError('rate limit')
        with patch('services.garmin_service.app_today', return_value=date(2026, 11, 24)), \
             patch('services.garmin_service._get_client', return_value=client), \
             patch('services.garmin_service.get_raw_conn', return_value=conn), \
             patch('services.garmin_service.put_raw_conn'):
            with pytest.raises(RuntimeError, match='请求过于频繁'):
                sync_daily_metrics(1, days=1)
        client.get_hrv_data.assert_not_called()
        client.get_sleep_data.assert_not_called()
        assert conn.execute('SELECT COUNT(*) FROM garmin_daily_metrics').fetchone()[0] == 0
        conn.close()

    def test_full_metrics_falls_back_to_latest_non_empty_day(self):
        from services.garmin_service import get_latest_metrics_full
        conn = make_conn([
            (1, '2026-11-25', None, None),
            (1, '2026-11-24', 55, 40),
        ])
        with patch('services.garmin_service.get_raw_conn', return_value=conn), \
             patch('services.garmin_service.put_raw_conn'):
            data = get_latest_metrics_full(1)
        assert data['date'] == '2026-11-24'
        assert data['resting_hr'] == 55
        assert data['hrv'] == 40
        conn.close()

    def test_full_metrics_ignores_all_empty_days(self):
        from services.garmin_service import get_latest_metrics_full
        conn = make_conn([(1, '2026-11-25', None, None)])
        with patch('services.garmin_service.get_raw_conn', return_value=conn), \
             patch('services.garmin_service.put_raw_conn'):
            assert get_latest_metrics_full(1) is None
        conn.close()
