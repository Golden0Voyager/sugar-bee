"""今日概览的补充信息：只解释空状态，不把历史数据混入当天统计。"""
from utils.db import get_raw_conn, put_raw_conn


def get_recent_exercise(user_id, before_date):
    """返回指定日期之前最近一次运动，供空卡跳转；查不到返回 None。"""
    conn = get_raw_conn()
    try:
        c = conn.cursor()
        c.execute("""
            SELECT type, notes, timestamp, distance, duration
            FROM records
            WHERE user_id = ? AND timestamp < ?
              AND (type IN ('运动', '跑步', '走路', '骑行', '游泳', '健身')
                   OR type LIKE '%跑%' OR type LIKE '%走%' OR type LIKE '%骑%')
            ORDER BY timestamp DESC, id DESC
            LIMIT 1
        """, (user_id, f'{before_date} 00:00:00'))
        row = c.fetchone()
        if not row:
            return None
        return {
            'date': str(row['timestamp'])[:10],
            'time': str(row['timestamp'])[11:16],
            'type': row['type'] or '运动',
            'notes': row['notes'] or '',
            'distance': row['distance'],
            'duration': row['duration'],
        }
    finally:
        put_raw_conn(conn)
