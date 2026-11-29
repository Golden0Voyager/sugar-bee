import contextlib
import json
import traceback
from io import BytesIO

from flask import Blueprint, jsonify, request, send_file

from services import (
    compact_med_summary,
    generate_health_analysis,
    parse_recommendations_from_report,
)
from user_manager import UserManager
from utils.auth import login_required
from utils.db import get_db
from utils.responses import api_error, api_success

# 不传 db_path：路径在每次访问时动态解析，测试改环境变量即可隔离
user_manager = UserManager()
bp_health = Blueprint('health', __name__)

@bp_health.route('/analyze_health', methods=['POST'])
@login_required
def analyze_health():
    try:
        db = get_db()
        current_user_id = user_manager.get_current_user_id()
        data = request.json or {}
        days = data.get('days', 7)

        result = generate_health_analysis(db, current_user_id, is_auto=False, days=days)

        if result.get('skipped'):
            return api_success(message=result.get('message', '今日已生成分析'))
        if result.get('success'):
            return api_success(data={"analysis_id": result['analysis_id'], "result": result['result']})

        error_type = result.get('error_type', 'analysis_failed')
        status_code = 429 if error_type == 'quota_exceeded' else 500
        return api_error(
            result.get('error', '分析失败'),
            status_code=status_code,
            error_type=error_type,
            details=result.get('details', {})
        )
    except Exception as e:
        traceback.print_exc()
        err_text = str(e).lower()
        if '429' in err_text or 'quota' in err_text or 'rate limit' in err_text:
            return api_error('AI 服务配额已用尽，请稍后重试', status_code=429, error_type='quota_exceeded', details={'retry_after': 60})
        return api_error(str(e), status_code=500, error_type='analysis_failed')

@bp_health.route('/get_latest_analysis', methods=['GET'])
@login_required
def get_latest_analysis():
    try:
        db = get_db()
        c = db.cursor()
        current_user_id = user_manager.get_current_user_id()
        c.execute("SELECT * FROM health_analyses WHERE user_id = ? ORDER BY created_at DESC LIMIT 1", (current_user_id,))
        row = c.fetchone()
        if row:
            analysis = dict(row)
            if analysis.get('recommendations'):
                with contextlib.suppress(Exception):
                    analysis['recommendations'] = json.loads(analysis['recommendations'])
            else:
                # 旧记录兜底：recommendations 列为空串时从报告全文解析
                analysis['recommendations'] = parse_recommendations_from_report(
                    analysis.get('full_analysis') or '', limit=3)
            # 老记录的用药摘要可能是整份用药清单原文，统一压成一行
            analysis['medication_summary'] = compact_med_summary(analysis.get('medication_summary') or '')
            # 分析卡片的手表徽章（有 Garmin 同步数据才有；失败不影响返回）
            with contextlib.suppress(Exception):
                from services.garmin_service import get_latest_metrics_badge
                analysis['garmin_badge'] = get_latest_metrics_badge(current_user_id)
            return jsonify(analysis)
        return jsonify({"message": "暂无分析记录"}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@bp_health.route('/health_analyses', methods=['GET'])
@login_required
def get_health_analyses():
    try:
        db = get_db()
        c = db.cursor()
        current_user_id = user_manager.get_current_user_id()
        limit = request.args.get('limit', 10, type=int)
        offset = request.args.get('offset', 0, type=int)
        c.execute("SELECT * FROM health_analyses WHERE user_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?", (current_user_id, limit, offset))
        analyses = [dict(row) for row in c.fetchall()]
        return jsonify(analyses)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp_health.route('/api/weekly_report', methods=['GET'])
@login_required
def weekly_report():
    """当前登录用户本人的最近 7 天简报，不依赖 AI。"""
    try:
        from services.weekly_service import build_weekly_summary

        summary = build_weekly_summary(get_db(), user_manager.get_current_user_id())
        return api_success(data=summary)
    except Exception:
        traceback.print_exc()
        return api_error('生成每周简报失败，请稍后重试', status_code=500, error_type='weekly_report_failed')


@bp_health.route('/api/weekly_report.pdf', methods=['GET'])
@login_required
def weekly_report_pdf():
    """与弹窗共用同一份统计结果，以附件下载，禁止共享缓存。"""
    try:
        from services.weekly_pdf import build_weekly_pdf
        from services.weekly_service import build_weekly_summary

        summary = build_weekly_summary(get_db(), user_manager.get_current_user_id())
        pdf = build_weekly_pdf(summary)
        response = send_file(
            BytesIO(pdf), mimetype='application/pdf', as_attachment=True,
            download_name=f"weekly-health-{summary['period']['end']}.pdf",
            max_age=0,
        )
        response.headers['Cache-Control'] = 'private, no-store, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        return response
    except Exception:
        traceback.print_exc()
        return api_error('导出每周简报失败，请稍后重试', status_code=500, error_type='weekly_report_failed')
