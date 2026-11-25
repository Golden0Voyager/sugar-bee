"""
glucose_parser.py 「原文明确钟点 → 以原文为准」测试

背景：作息表里的槽位时间（空腹 07:15 等）曾被 AI 无条件套到所有同类型记录上，
生产库 294 条空腹记录里 291 条时间戳都是 07:15，真实测量时刻丢失。
现在：提示词要求「用户说了时间就用用户的」，后处理再加一道硬保险。
"""
from unittest.mock import patch

import glucose_parser
from glucose_parser import _apply_explicit_times, _extract_explicit_times, _postprocess_records


class TestExtractExplicitTimes:
    """各种写法的钟点都能抽出来，时长/小数/口语「一点」不会被误认"""

    def test_chinese_half_past(self):
        assert _extract_explicit_times("早上6点半空腹5.8") == [(6, 30)]

    def test_colon_time(self):
        assert _extract_explicit_times("15:20血糖6.8") == [(15, 20)]

    def test_full_width_colon(self):
        assert _extract_explicit_times("06：30 空腹 5.8") == [(6, 30)]

    def test_afternoon_adds_twelve(self):
        assert _extract_explicit_times("下午3点20分餐后2小时 7.2") == [(15, 20)]

    def test_noon_uses_twelve_hour_clock(self):
        assert _extract_explicit_times("中午1点血糖6.8") == [(13, 0)]
        assert _extract_explicit_times("中午12点血糖6.8") == [(12, 0)]

    def test_chinese_minutes_with_leading_zero(self):
        assert _extract_explicit_times("十点零五血糖6.8") == [(10, 5)]

    def test_evening_nine(self):
        assert _extract_explicit_times("晚上9点睡前6.1") == [(21, 0)]

    def test_chinese_numerals(self):
        assert _extract_explicit_times("六点四十五空腹") == [(6, 45)]
        assert _extract_explicit_times("十二点半") == [(12, 30)]
        assert _extract_explicit_times("两点半") == [(2, 30)]

    def test_morning_qualifier_keeps_hour(self):
        assert _extract_explicit_times("早晨7点空腹") == [(7, 0)]
        assert _extract_explicit_times("凌晨2点") == [(2, 0)]

    def test_no_qualifier_means_24h(self):
        assert _extract_explicit_times("15点餐后") == [(15, 0)]

    def test_multiple_times_in_order(self):
        text = "早上6点半空腹5.8，11点早餐后2小时7.2"
        assert _extract_explicit_times(text) == [(6, 30), (11, 0)]

    def test_ignores_hours_duration(self):
        assert _extract_explicit_times("餐后2小时 7.2，运动后1小时 6.0") == []

    def test_ignores_decimal_values(self):
        assert _extract_explicit_times("血糖6.5，血压130/75，脉搏72") == []

    def test_ignores_colloquial_yidian(self):
        assert _extract_explicit_times("空腹血糖高了一点，6.5") == []
        assert _extract_explicit_times("比昨天低一点") == []
        assert _extract_explicit_times("有点高") == []

    def test_ignores_ordinal(self):
        assert _extract_explicit_times("今天第3次测") == []

    def test_empty_text(self):
        assert _extract_explicit_times("") == []
        assert _extract_explicit_times(None) == []


class TestApplyExplicitTimes:
    """覆盖规则：数量对得上才改，日期沿用 AI，AI 没给时间就不碰"""

    def test_single_record_time_is_overridden(self):
        records = [{"type": "空腹", "value": 5.8, "datetime": "2026-11-24 07:15:00"}]
        out = _apply_explicit_times(records, "早上6点半空腹5.8")
        assert out[0]["datetime"] == "2026-11-24 06:30:00"

    def test_date_from_ai_is_kept(self):
        # 预处理已把「昨天」换成绝对日期；AI 算出的日期必须保留，只改时分
        records = [{"type": "空腹", "value": 5.8, "datetime": "2026-11-23 07:15:00"}]
        out = _apply_explicit_times(records, "2026年11月23日早上6点半空腹5.8")
        assert out[0]["datetime"] == "2026-11-23 06:30:00"

    def test_multiple_records_mapped_in_order(self):
        records = [
            {"type": "空腹", "value": 5.8, "datetime": "2026-11-24 07:15:00"},
            {"type": "早餐后2小时", "value": 7.2, "datetime": "2026-11-24 11:00:00"},
        ]
        out = _apply_explicit_times(records, "早上6点半空腹5.8，9点40早餐后2小时7.2")
        assert [r["datetime"] for r in out] == ["2026-11-24 06:30:00", "2026-11-24 09:40:00"]

    def test_count_mismatch_leaves_everything_alone(self):
        # 2 条记录只说了 1 个时间：不知道时间属于哪条，一个都不动
        records = [
            {"type": "早餐", "value": 0, "datetime": "2026-11-24 09:00:00"},
            {"type": "空腹", "value": 5.8, "datetime": "2026-11-24 07:15:00"},
        ]
        out = _apply_explicit_times(records, "早餐9点，空腹5.8")
        assert [r["datetime"] for r in out] == ["2026-11-24 09:00:00", "2026-11-24 07:15:00"]

    def test_no_explicit_time_unchanged(self):
        records = [{"type": "空腹", "value": 5.8, "datetime": "2026-11-24 07:15:00"}]
        out = _apply_explicit_times(records, "空腹5.8")
        assert out[0]["datetime"] == "2026-11-24 07:15:00"

    def test_record_without_datetime_is_skipped(self):
        records = [{"type": "空腹", "value": 5.8}]
        out = _apply_explicit_times(records, "早上6点半空腹5.8")
        assert "datetime" not in out[0]

    def test_empty_inputs(self):
        assert _apply_explicit_times([], "6点半") == []
        assert _apply_explicit_times([{"datetime": "2026-11-24 07:15:00"}], None) == [
            {"datetime": "2026-11-24 07:15:00"}
        ]

    def test_same_time_no_rewrite(self):
        records = [{"type": "空腹", "value": 5.8, "datetime": "2026-11-24 06:30:00"}]
        out = _apply_explicit_times(records, "早上6点半空腹5.8")
        assert out[0]["datetime"] == "2026-11-24 06:30:00"

    def test_iso_t_separator_is_normalized(self):
        records = [{"type": "空腹", "value": 5.8, "datetime": "2026-11-24T07:15:00"}]
        out = _apply_explicit_times(records, "6点半空腹5.8")
        assert out[0]["datetime"] == "2026-11-24 06:30:00"


class TestPostprocessIntegration:
    """_postprocess_records 不传原文时行为不变；传了原文就走硬保险"""

    def test_without_text_behaves_as_before(self):
        records = [{"type": "空腹", "value": 5.8, "datetime": "2026-11-24 07:15:00"}]
        out = _postprocess_records(records)
        assert out[0]["datetime"] == "2026-11-24 07:15:00"

    def test_with_text_overrides(self):
        records = [{"type": "空腹", "value": 6.8, "datetime": "2026-11-24 07:15:00"}]
        out = _postprocess_records(records, "15:20 血糖 6.8")
        assert out[0]["datetime"] == "2026-11-24 15:20:00"

    def test_bp_field_fix_still_runs_before_time_guard(self):
        # 原有修正逻辑不能被新逻辑挤掉
        records = [{"type": "血压测量", "systolic_pressure": 130, "diastolic_pressure": 75,
                    "heart_rate": 72, "datetime": "2026-11-24 07:15:00"}]
        out = _postprocess_records(records, "空腹血压137/73")
        assert out[0]["pulse_rate"] == 72
        assert out[0]["heart_rate"] is None


class TestPromptPrecedenceRule:
    """提示词必须把「用户说了时间就用用户的」放在作息表规则前面"""

    @patch("glucose_parser.call_ai")
    def test_prompt_states_explicit_time_wins(self, mock_call_ai):
        mock_call_ai.return_value = "[]"
        glucose_parser.parse_glucose_input("早上6点半空腹5.8")
        prompt = mock_call_ai.call_args[0][0]
        assert "用户明确说了测量时间" in prompt
        assert "绝对不要改写成下面的作息时间点" in prompt
        assert "用户没说时间" in prompt
        # 旧的槽位默认值仍在，只是退居第 2 优先级
        assert '"空腹" / "早空腹" -> 07:15' in prompt
