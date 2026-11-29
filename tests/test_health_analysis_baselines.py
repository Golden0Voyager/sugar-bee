"""体检和骨密度作为长期历史基线进入综合健康分析。"""
from unittest.mock import MagicMock, patch

import pytest

CHECKUP_ROWS = [
    ('2025-01-08', '低密度脂蛋白胆固醇', '4.2', 'mmol/L', '0-3.4', 'high'),
    ('2025-01-08', '尿酸', '510', 'μmol/L', '208-428', 'high'),
]
BONE_ROWS = [
    ('2025-02-10', '腰椎 L1-L4', -1.4, 0.91),
    ('2025-02-10', '股骨颈', -2.6, 0.62),
    ('2025-02-10', '髋部（全髋）', -0.8, 0.88),
]


def test_long_term_baseline_keeps_abnormal_details_and_all_same_day_sites():
    from services.health_service import _long_term_baseline_bullets

    cursor = MagicMock()
    cursor.fetchall.side_effect = [CHECKUP_ROWS, BONE_ROWS]
    bullets = _long_term_baseline_bullets(cursor, user_id=7)
    text = '\n'.join(bullets)

    assert '2025-01-08' in text
    assert '低密度脂蛋白胆固醇：4.2mmol/L（参考范围 0-3.4）' in text
    assert '2025-02-10' in text
    assert '腰椎 L1-L4：T 值 -1.4，骨量减少' in text
    assert '股骨颈：T 值 -2.6，骨质疏松' in text
    assert '髋部（全髋）：T 值 -0.8，正常' in text
    assert all(call.args[1] == (7, 7) for call in cursor.execute.call_args_list)


@pytest.mark.parametrize('glucose_on', [True, False])
@patch('services.health_service.AI_AVAILABLE', True)
@patch('services.health_service.call_ai', return_value='综合健康得分: 80')
def test_old_baselines_enter_both_prompt_variants(mock_ai, glucose_on):
    from services.health_service import generate_health_analysis

    cursor = MagicMock()
    cursor.fetchone.return_value = None
    cursor.fetchall.side_effect = [[], [], [], [], [], [], [], [], CHECKUP_ROWS, BONE_ROWS]
    db = MagicMock()
    db.cursor.return_value = cursor

    with patch('services.health_service.settings.is_glucose_module_enabled', return_value=glucose_on):
        result = generate_health_analysis(db, user_id=9)

    assert result['success'] is True
    prompt = mock_ai.call_args[0][0]
    assert '体检与骨密度基线（最近一次，不受上述天数限制）' in prompt
    assert '2025-01-08' in prompt and '2025-02-10' in prompt
    assert '参考范围 0-3.4' in prompt
    assert all(site in prompt for site in ('腰椎 L1-L4', '股骨颈', '髋部（全髋）'))
    assert '不得描述为近 7 天新发生' in prompt


@patch('services.health_service.AI_AVAILABLE', True)
@patch('services.health_service.call_ai', return_value='综合健康得分: 80')
def test_no_baseline_data_keeps_existing_report(mock_ai):
    from services.health_service import generate_health_analysis

    cursor = MagicMock()
    cursor.fetchone.return_value = None
    cursor.fetchall.side_effect = [[], [], [], [], [], [], [], [], [], []]
    db = MagicMock()
    db.cursor.return_value = cursor

    with patch('services.health_service.settings.is_glucose_module_enabled', return_value=True):
        result = generate_health_analysis(db, user_id=1)

    assert result['success'] is True
    assert '## 9. 体检与骨密度基线' not in mock_ai.call_args[0][0]


def test_baseline_query_failure_does_not_fail_analysis():
    from services.health_service import _long_term_baseline_bullets

    cursor = MagicMock()
    cursor.execute.side_effect = RuntimeError('old database has no table')
    assert _long_term_baseline_bullets(cursor, user_id=1) == []
