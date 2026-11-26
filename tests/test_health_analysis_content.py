"""综合健康分析改造的单元测试：建议解析 / 用药摘要压缩 / 评分多模式 / 建议入库。"""
import json
from unittest.mock import MagicMock, patch

# ============================================================
# parse_recommendations_from_report
# ============================================================

class TestParseRecommendations:
    def test_section_bullets_win(self):
        from services.health_service import parse_recommendations_from_report
        text = (
            "## 分项评估\n"
            "- 平均血糖 6.9 mmol/L，控制尚可\n"
            "- 平均血压 133/72 mmHg\n"
            "## 改进建议\n"
            "- 每天晚饭后散步 20 分钟\n"
            "- 把睡前加餐改成一杯牛奶\n"
            "## 综合得分\n"
            "综合健康得分: 72\n"
        )
        assert parse_recommendations_from_report(text, limit=3) == [
            '每天晚饭后散步 20 分钟',
            '把睡前加餐改成一杯牛奶',
        ]

    def test_fallback_to_all_bullets_without_section(self):
        from services.health_service import parse_recommendations_from_report
        text = "- 每天测一次空腹血糖\n- 记录三餐\n"
        assert parse_recommendations_from_report(text) == ['每天测一次空腹血糖', '记录三餐']

    def test_bold_marks_and_numbered_items_cleaned(self):
        from services.health_service import parse_recommendations_from_report
        text = "## 改进建议\n1. **快走 30 分钟**\n2. 少吃精制主食\n"
        assert parse_recommendations_from_report(text) == ['快走 30 分钟', '少吃精制主食']

    def test_limit(self):
        from services.health_service import parse_recommendations_from_report
        text = "## 改进建议\n- a\n- b\n- c\n- d\n- e\n"
        assert len(parse_recommendations_from_report(text, limit=3)) == 3

    def test_empty_text(self):
        from services.health_service import parse_recommendations_from_report
        assert parse_recommendations_from_report('') == []
        assert parse_recommendations_from_report(None) == []


# ============================================================
# compact_med_summary
# ============================================================

class TestCompactMedSummary:
    def test_short_text_passthrough(self):
        from services.health_service import compact_med_summary
        assert compact_med_summary('在用 3 项 · 依从 92%') == '在用 3 项 · 依从 92%'
        assert compact_med_summary('') == ''

    def test_medication_wall_compacted(self):
        """老记录的用药原文墙（曾把卡片拉出上千像素）必须压成一行。"""
        from services.health_service import compact_med_summary
        wall = '用药: ' + '; '.join(
            f'药品{i} {i}mg 每日{i}次' for i in range(12)
        )
        out = compact_med_summary(wall)
        assert len(out) < 30
        assert '在用 12 项' in out

    def test_adherence_kept_when_present(self):
        from services.health_service import compact_med_summary
        wall = '用药: ' + '; '.join(f'药品{i} {i}mg 每日{i}次 餐前服用' for i in range(10)) + '; 服药依从性: 92%'
        out = compact_med_summary(wall)
        assert '在用' in out and '92%' in out


# ============================================================
# _extract_health_score 多模式
# ============================================================

class TestScoreExtraction:
    def test_primary_pattern(self):
        from services.health_service import _extract_health_score
        assert _extract_health_score('综合健康得分: 85') == 85
        assert _extract_health_score('**综合健康得分：85.5**') == 86

    def test_fallback_patterns(self):
        from services.health_service import _extract_health_score
        assert _extract_health_score('综合得分：77') == 77
        assert _extract_health_score('健康评分 66') == 66

    def test_none_when_absent(self):
        from services.health_service import _extract_health_score
        assert _extract_health_score('一切正常，没有写分') is None

    def test_clamped(self):
        from services.health_service import _extract_health_score
        assert _extract_health_score('综合健康得分: 250') == 100


# ============================================================
# 生成路径：建议入库为 JSON
# ============================================================

class TestGenerateStoresRecommendations:
    @patch('services.health_service.AI_AVAILABLE', True)
    @patch('services.health_service.call_ai')
    def test_recommendations_stored_as_json(self, mock_ai):
        from services.health_service import generate_health_analysis
        mock_ai.return_value = (
            "# 近7天综合健康分析\n"
            "## 现状\n总体平稳。\n"
            "## 改进建议\n"
            "- 每天晚饭后散步 20 分钟\n"
            "- 把睡前加餐改成一杯牛奶\n"
            "- 每周测 3 次血压\n"
            "## 综合得分\n综合健康得分: 80\n得分理由: 主要扣在无运动。\n"
        )
        mock_c = MagicMock()
        mock_c.fetchone.return_value = None
        mock_c.fetchall.side_effect = [[], [], [], [], [], [], [], []]
        mock_db = MagicMock()
        mock_db.cursor.return_value = mock_c

        result = generate_health_analysis(mock_db, user_id=1, is_auto=False)
        assert result['success'] is True
        assert result['score'] == 80
        assert result['recommendations'] == [
            '每天晚饭后散步 20 分钟',
            '把睡前加餐改成一杯牛奶',
            '每周测 3 次血压',
        ]
        # INSERT 第 7 个参数（recommendations）应是合法 JSON
        insert_args = mock_c.execute.call_args_list[-1][0][1]
        assert json.loads(insert_args[6]) == result['recommendations']

    @patch('services.health_service.AI_AVAILABLE', True)
    @patch('services.health_service.call_ai')
    def test_prompt_contains_rich_glucose_stats(self, mock_ai):
        """喂给 AI 的应是逐类型达标明细，而不是只有一行均/最高/最低。"""
        from services.health_service import generate_health_analysis
        mock_ai.return_value = "综合健康得分: 80"
        mock_c = MagicMock()
        mock_c.fetchone.return_value = None
        mock_c.fetchall.side_effect = [
            [  # glucose: 空腹 2 条（1 达标 1 超标）
                (6.5, '空腹', '2024-06-01 07:15:00', None, None),
                (8.9, '空腹', '2024-06-02 07:15:00', None, None),
            ],
            [], [], [], [], [], [], [],
        ]
        mock_db = MagicMock()
        mock_db.cursor.return_value = mock_c
        generate_health_analysis(mock_db, user_id=1, is_auto=False)
        prompt = mock_ai.call_args[0][0]
        assert '空腹 1/2' in prompt
        assert '达标情况' in prompt
        assert '只有以下四个小节' in prompt


class TestHealthStatisticsRegressions:
    @patch('services.health_service.AI_AVAILABLE', True)
    @patch('services.health_service.call_ai')
    def test_diet_daily_average_sums_all_meals_first(self, mock_ai):
        """两天分别摄入 1800 和 600，日均为 1200，而不是四条记录的平均 600。"""
        from services.health_service import generate_health_analysis
        mock_ai.return_value = '综合健康得分: 80'
        mock_c = MagicMock()
        mock_c.fetchone.return_value = None
        mock_c.fetchall.side_effect = [
            [], [], [],
            [
                (600, 20, None, '', '', '早餐', '2026-11-25 07:30:00'),
                (600, 30, None, '', '', '午餐', '2026-11-25 12:00:00'),
                (600, 50, None, '', '', '晚餐', '2026-11-25 18:00:00'),
                (600, 60, None, '', '', '午餐', '2026-11-26 12:00:00'),
            ],
            [], [], [], [],
        ]
        mock_db = MagicMock()
        mock_db.cursor.return_value = mock_c

        assert generate_health_analysis(mock_db, user_id=1)['success'] is True
        prompt = mock_ai.call_args[0][0]
        assert '记录 2 天，日均摄入 1200 kcal，日均碳水 80.0 g' in prompt

    @patch('services.health_service.app_now')
    @patch('services.health_service.AI_AVAILABLE', True)
    @patch('services.health_service.call_ai')
    def test_adherence_uses_started_plan_window(self, mock_ai, mock_now):
        """今天新开的每日两次方案只应服两次，不能按完整七天计算。"""
        from datetime import datetime

        from services.health_service import generate_health_analysis
        mock_now.return_value = datetime(2026, 11, 26, 12, 0, 0)
        mock_ai.return_value = '综合健康得分: 80'
        plan = ('二甲双胍', '500mg', '1', '片', 2, '餐前', 'long_term',
                '2026-11-26', '', 'daily', '', None)
        mock_c = MagicMock()
        mock_c.fetchone.return_value = None
        mock_c.fetchall.side_effect = [
            [], [], [], [], [plan], [], [(1, '二甲双胍', 2)], [],
        ]
        mock_db = MagicMock()
        mock_db.cursor.return_value = mock_c

        result = generate_health_analysis(mock_db, user_id=1)
        assert result['success'] is True
        prompt = mock_ai.call_args[0][0]
        assert '服药依从性: 100%（按计划应服 2 次，实服 2 次）' in prompt
        adherence_sql = next(
            call.args[0] for call in mock_c.execute.call_args_list
            if 'FROM medication_logs ml' in call.args[0]
        )
        assert 'ml.log_date >= mp.start_date' in adherence_sql
        assert 'ml.log_date <= mp.end_date' in adherence_sql
        assert 'mp.is_active = 1' in adherence_sql

    def test_expected_doses_respect_frequency_and_end_date(self):
        from datetime import date

        from services.health_service import _expected_doses_for_plan

        def plan(start, frequency='daily', detail='', end=None):
            return ('药品', '', '1', '片', 1, '', 'long_term', start, '',
                    frequency, detail, end)

        today = date(2026, 11, 26)
        assert _expected_doses_for_plan(plan('2026-11-01', 'weekly', 'Monday'), today, 7) == 1
        assert _expected_doses_for_plan(plan('2026-11-20', 'every_n_days', '3'), today, 7) == 3
        assert _expected_doses_for_plan(plan('2026-11-01', end='2026-11-22'), today, 7) == 3
        assert _expected_doses_for_plan(plan('2026-11-01', 'biweekly'), today, 7) == 7
        assert _expected_doses_for_plan(plan('2026-11-27'), today, 7) == 0

    def test_stale_analysis_compares_local_iso_dates(self):
        with open('static/js/app.js', encoding='utf-8') as f:
            js = f.read()
        assert 'String(analysis.analysis_date).slice(0, 10)' in js
        assert 'localDateString(new Date(Date.now() - 7 * 86400000))' in js
