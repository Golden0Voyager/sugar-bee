"""每周健康简报的简洁 A4 PDF，内存生成，不写服务器临时文件。"""
import os
from html import escape
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

_FONT_PATHS = [
    '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
    '/System/Library/Fonts/PingFang.ttc',
    '/System/Library/Fonts/STHeiti Medium.ttc',
    '/System/Library/Fonts/Supplemental/Songti.ttc',
]


def _font_name():
    for path in _FONT_PATHS:
        if not os.path.exists(path):
            continue
        try:
            name = 'SugarBeeWeeklyCN'
            pdfmetrics.registerFont(TTFont(name, path, subfontIndex=0))
            return name
        except Exception:  # pragma: no cover - 取决于运行机器的系统字体
            continue
    return 'Helvetica'


def _p(text, style):
    return Paragraph(escape(str(text)).replace('\n', '<br/>'), style)


def _section_lines(section, data):
    if section == 'glucose':
        if not data['count']:
            return ['本周没有血糖实测记录。']
        lines = [f"实测 {data['count']} 次，平均 {data['average']:.1f} mmol/L。"]
        if data['compliance'] is not None:
            lines.append(f"手工测量达标 {data['compliant_count']}/{data['manual_count']} 次（{data['compliance']}%）。")
        else:
            lines.append('没有可用于分类型达标统计的手工测量，达标率不显示为 0%。')
        if data['cgm_count']:
            lines.append(f"其中 CGM 读数 {data['cgm_count']} 次。")
        return lines
    if section == 'blood_pressure':
        if not data['count']:
            return ['本周没有血压记录。']
        line = f"记录 {data['count']} 次，平均 {data['average_systolic']:.0f}/{data['average_diastolic']:.0f} mmHg。"
        if data['average_pulse'] is not None:
            line += f" 平均心率 {data['average_pulse']:.0f} 次/分。"
        return [line]
    if section == 'medication':
        if not data['plan_count']:
            return ['当前没有启用的用药方案。']
        if not data['expected']:
            return [f"在用方案 {data['plan_count']} 项，本周没有应服剂量。"]
        return [f"在用方案 {data['plan_count']} 项；应服 {data['expected']} 次，已标记服用 {data['taken']} 次，记录完成率 {data['rate']}%。", '未标记不等于漏服，请结合实际情况核对。']
    if section == 'exercise':
        if not data['count']:
            return ['本周没有运动记录。']
        return [f"运动 {data['count']} 次，共 {data['minutes']} 分钟，分布在 {data['active_days']} 天；总距离 {data['distance']:.1f} km。"]
    if section == 'sleep':
        if not data['nights']:
            return ['本周没有手表睡眠数据。']
        return [f"同步 {data['nights']} 晚，平均 {data['average_hours']:.1f} 小时；不足 6 小时 {data['short_nights']} 晚。"]
    if section == 'weight':
        if not data['count']:
            return ['本周没有体重记录。']
        line = f"记录 {data['count']} 次，最近 {data['latest']:.1f} kg（{data['latest_date']}）。"
        if data['bmi'] is not None:
            line += f" BMI {data['bmi']:.1f}。"
        return [line]
    return []


def build_weekly_pdf(summary):
    """返回 PDF bytes；页面和 JSON 接口共用同一份 summary，数字不会分叉。"""
    output = BytesIO()
    doc = SimpleDocTemplate(
        output, pagesize=A4, rightMargin=18 * mm, leftMargin=18 * mm,
        topMargin=18 * mm, bottomMargin=18 * mm,
        title='每周健康简报', author='蜜蜂健康',
    )
    font = _font_name()
    styles = getSampleStyleSheet()
    title = ParagraphStyle('WeeklyTitle', parent=styles['Title'], fontName=font, fontSize=22,
                           leading=30, alignment=TA_CENTER, textColor=colors.HexColor('#B7791F'))
    subtitle = ParagraphStyle('WeeklySubtitle', parent=styles['Normal'], fontName=font, fontSize=10,
                              leading=16, alignment=TA_CENTER, textColor=colors.HexColor('#64748B'))
    heading = ParagraphStyle('WeeklyHeading', parent=styles['Heading2'], fontName=font, fontSize=14,
                             leading=21, spaceBefore=10, spaceAfter=5, textColor=colors.HexColor('#92400E'))
    body = ParagraphStyle('WeeklyBody', parent=styles['BodyText'], fontName=font, fontSize=10.5,
                          leading=18, textColor=colors.HexColor('#1F2937'))
    small = ParagraphStyle('WeeklySmall', parent=body, fontSize=9, leading=15,
                           textColor=colors.HexColor('#64748B'))

    period = summary['period']
    story = [_p('每周健康简报', title),
             _p(f"{summary['user']['display_name']} · {period['start']} 至 {period['end']}", subtitle),
             Spacer(1, 6 * mm)]
    completeness = summary['completeness']
    overview = Table([
        [_p('有记录天数', small), _p(f"{completeness['recorded_days']} / 7 天", body),
         _p('前 7 天有记录', small), _p(f"{completeness['previous_recorded_days']} / 7 天", body)],
    ], colWidths=[doc.width * 0.2, doc.width * 0.3, doc.width * 0.2, doc.width * 0.3])
    overview.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#FFFBEB')),
        ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#FDE68A')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 9),
        ('TOPPADDING', (0, 0), (-1, -1), 8),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 8),
    ]))
    story.extend([overview, Spacer(1, 4 * mm)])

    labels = {
        'glucose': '血糖', 'blood_pressure': '血压', 'medication': '用药',
        'exercise': '运动', 'sleep': '睡眠', 'weight': '体重',
    }
    for key, label in labels.items():
        if key not in summary['sections']:
            continue
        story.append(_p(label, heading))
        for line in _section_lines(key, summary['sections'][key]):
            story.append(_p(line, body))

    story.append(_p('本周关注变化', heading))
    for index, note in enumerate(summary['attention'], start=1):
        story.append(_p(f'{index}. {note}', body))
    story.extend([Spacer(1, 6 * mm), _p(summary['disclaimer'], small),
                  _p('统计范围：最近 7 个自然日；对比范围：紧接其前的 7 个自然日。仅包含当前登录用户的数据。', small)])
    doc.build(story)
    return output.getvalue()
