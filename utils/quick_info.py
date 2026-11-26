"""首页「今日记录」子面板显示偏好。"""
import json

QUICK_INFO_CARD_KEYS = ('exercise', 'blood_pressure', 'weight', 'garmin', 'medication')


def normalize_hidden_cards(raw):
    """把数据库 JSON / 已解析数组归一化为有序、去重、白名单内的列表。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = []
    if not isinstance(raw, list):
        return []
    return [key for key in QUICK_INFO_CARD_KEYS if key in raw]


def validate_hidden_cards(raw):
    """校验 API 入参；空数组合法，表示全部显示。"""
    if not isinstance(raw, list):
        raise ValueError('hidden_cards 必须是数组')
    if any(key not in QUICK_INFO_CARD_KEYS for key in raw):
        raise ValueError('包含不支持的子面板')
    return normalize_hidden_cards(raw)
