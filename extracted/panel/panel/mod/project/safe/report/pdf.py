# coding: utf-8
"""使用 ReportLab 导出安全概览，兼容 Python 3.7。"""

import copy
import io
import re
from html import escape, unescape
from itertools import groupby

import public
try:
    import reportlab
except ImportError:
    public.ExecShell("btpip install reportlab==4.3.1")
from reportlab.graphics.shapes import Circle, Drawing, Line, Rect, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate, Frame, HRFlowable, KeepTogether, NextPageTemplate,
    PageBreak, PageTemplate, Paragraph, Spacer, Table, TableStyle,
)
from reportlab.platypus.tableofcontents import TableOfContents


class SecurityReportContents(TableOfContents):
    """沿用自动目录取数，单独绘制浅灰点线和右侧页码。"""

    def wrap(self, availWidth, availHeight):
        self.width = availWidth
        self.height = sum(self.getLevelStyle(level).leading for level, _, _, _ in self._lastEntries)
        return self.width, self.height

    def drawOn(self, canvas, x, y, _sW=0):
        canvas.saveState()
        top = y + self.height
        for level, text, page, key in self._lastEntries:
            style = self.getLevelStyle(level)
            title = unescape(text)
            left = x + style.leftIndent
            baseline = top - style.fontSize
            canvas.setFont(style.fontName, style.fontSize)
            canvas.setFillColor(colors.black)
            # 统一使用字体本身的字重，避免人工描边造成标题粗细不一致。
            canvas.drawString(left, baseline, title, mode=0)
            line_start = left + pdfmetrics.stringWidth(title, style.fontName, style.fontSize) + 12
            canvas.setStrokeColor(colors.HexColor("#e0e0e4"))
            canvas.setLineWidth(1)
            canvas.setDash(1, 2)
            canvas.line(line_start, baseline - 2, x + self.width - 18, baseline - 2)
            canvas.setFont("SecurityReport", 11.25)
            canvas.setFillColor(colors.HexColor("#66666e"))
            canvas.drawRightString(x + self.width, baseline, str(page))
            canvas.linkRect("", key, (left, baseline - 3, x + self.width, baseline + style.fontSize), thickness=0)
            top -= style.leading
        canvas.restoreState()


class SecurityReportDocument(BaseDocTemplate):
    """通过排版回调生成目录、书签和正文页码。"""

    def afterFlowable(self, flowable):
        if not hasattr(flowable, "_report_anchor"):
            return
        level = 1 if isinstance(flowable, Paragraph) and flowable.style.name == "小节" else 0
        key = flowable._report_anchor
        title = flowable._report_title
        self.canv.bookmarkPage(key)
        self.canv.addOutlineEntry(title, key, level=level, closed=False)
        self.notify("TOCEntry", (level, escape(title), self.page - 2, key))

    def draw_page(self, canvas, doc):
        width, height = A4
        canvas.saveState()
        canvas.setFont("SecurityReport", 8)
        if self.page == 1:
            cover = ImageReader(str(self.assets / "report-cover.png"))
            image_width, image_height = cover.getSize()
            canvas.drawImage(cover, 0, height - 140 * mm,
                             width=width, height=width * image_height / image_width, mask="auto")
            canvas.drawImage(str(self.logo), 13, height - 65, width=16, height=17, mask="auto")
            canvas.drawString(35, height - 61, "堡塔安全")
            canvas.setFillColor(colors.HexColor("#a3a3a9"))
            canvas.drawRightString(width - 13, height - 61, self.report["generated_at"])
            canvas.setFillColor(colors.HexColor("#181818"))
            title = Paragraph(escape(self.report["title"]), ParagraphStyle(
                "封面标题", fontName="SecurityReport", fontSize=28.5, leading=36, wordWrap="CJK"))
            _, title_height = title.wrap(width - 36 * mm, height)
            title.drawOn(canvas, 18 * mm, height - 174 * mm + 28.5 - title_height)
            title_extra = title_height - 36
            canvas.setFont("SecurityReport", 10.5)
            canvas.setFillColor(colors.HexColor("#606168"))
            canvas.drawString(18 * mm, height - 185 * mm - title_extra,
                              "{}    IP：{}".format(self.report["node_name"], self.report["node_ip"] or "--"))
            label = "当前安全评分 {}".format(self.report["score"])
            label_width = pdfmetrics.stringWidth(label, "SecurityReport", 11.25) + 33
            canvas.setFillColor(colors.black)
            canvas.roundRect(18 * mm, height - 205 * mm - title_extra, label_width, 29, 2, fill=1, stroke=0)
            canvas.setFillColor(colors.white)
            canvas.setFont("SecurityReport", 11.25)
            canvas.drawString(18 * mm + 16.5, height - 205 * mm + 10 - title_extra, label)
        if self.page > 2:
            canvas.drawImage(str(self.assets / "report-header.png"), 0, height - 30,
                             width=width, height=30, mask="auto")
            canvas.drawImage(str(self.logo), 16.5, height - 24, width=15.75, height=17.25, mask="auto")
            canvas.setFillColor(colors.white)
            canvas.drawString(38, height - 18, "堡塔安全")
            canvas.drawRightString(width - 16.5, height - 18, self.report["generated_at"])
            canvas.setFillColor(colors.black)
            canvas.setFont("Helvetica", 9)
            canvas.drawCentredString(width / 2, 9 * mm, "{}/{}".format(self.page - 2, self.body_pages))
        canvas.restoreState()


def build_pdf(report, assets_dir):
    """保留封面、目录、五个正文区块和风险动态的分组样式。"""
    if "SecurityReport" not in pdfmetrics.getRegisteredFontNames():
        font_path = str(assets_dir / "NotoSansSC-Regular.ttf")
        for name in ("SecurityReport", "SecurityReportBold"):
            pdfmetrics.registerFont(TTFont(name, font_path))
        pdfmetrics.registerFontFamily("SecurityReport", normal="SecurityReport", bold="SecurityReportBold")
    width, height = A4
    content_width = width - 54
    base = ParagraphStyle("正文", fontName="SecurityReport", fontSize=8.25, leading=12.5,
                          textColor=colors.HexColor("#55555e"), wordWrap="CJK")
    heading = ParagraphStyle("章节", parent=base, fontName="SecurityReportBold", fontSize=13.5, leading=19, textColor=colors.black,
                             spaceAfter=18, keepWithNext=True)
    subheading = ParagraphStyle("小节", parent=base, fontName="SecurityReportBold", fontSize=9.75, leading=15, textColor=colors.black,
                                spaceBefore=18, spaceAfter=10.5, keepWithNext=True)
    small = ParagraphStyle("说明", parent=base, fontSize=7.5, leading=12, textColor=colors.HexColor("#aaaab1"))
    detail = ParagraphStyle("风险详情", parent=base, leftIndent=36)
    risk_title = ParagraphStyle("风险标题", parent=base, fontName="SecurityReportBold", fontSize=9.75, leading=15, textColor=colors.black)
    palette = ["#a52926", "#ed3d37", "#eba232", "#f8df61", "#b6bbc1"]
    overview = report["overview"]
    statistics = report["statistics"]
    story = [Spacer(1, 1), NextPageTemplate("目录"), PageBreak(),
             Paragraph("目录", ParagraphStyle("目录标题", parent=heading, fontName="SecurityReport", fontSize=25.5, leading=36, spaceAfter=58.5))]
    toc = SecurityReportContents()
    toc.levelStyles = [
        ParagraphStyle("目录章节", parent=base, fontSize=11.25, leading=36, textColor=colors.black),
        ParagraphStyle("目录小节", parent=base, fontSize=9.75, leading=33, leftIndent=21),
    ]
    story.extend([toc, NextPageTemplate("正文"), PageBreak()])
    paragraph = Paragraph("一、综合安全态势", heading)
    paragraph._report_anchor = "overview"
    paragraph._report_title = "一、综合安全态势"
    story.append(paragraph)
    chart_width = content_width * .58
    chart = Drawing(chart_width, 90)
    counts = statistics["risk_count"]
    total = max(sum(counts[key] for key in ("critical", "high", "medium", "low")), 1)
    x = 12
    for index, key in enumerate(("critical", "high", "medium", "low")):
        count = counts[key]
        segment = (chart_width - 36) * count / total
        if count:
            chart.add(Rect(x, 56, segment, 28.5, rx=min(6, segment / 2), ry=6, fillColor=colors.HexColor(palette[index]), strokeColor=None))
        x += segment + (4.5 if count else 0)
        legend_x = 8 + index * (chart_width - 24) / 4
        chart.add(Circle(legend_x + 2, 39, 2, fillColor=colors.HexColor(palette[index]), strokeColor=None))
        chart.add(String(legend_x + 9, 36, ("紧急风险", "高风险", "中风险", "低风险")[index],
                         fontName="SecurityReport", fontSize=9, fillColor=colors.HexColor(palette[index])))
        chart.add(String(legend_x + 8, 14, str(count), fontName="Helvetica", fontSize=15,
                         fillColor=colors.HexColor(palette[index])))
    pending = statistics["pending_risk"]
    summary = [Paragraph('待处理风险 <font color="#ed3d37" size="18">{}</font> 项'.format(pending["total"]), risk_title),
               Spacer(1, 8), Paragraph("较昨日变化 {} 项，今日已解决 {} 项".format(pending["yesterday_difference"], statistics["today_resolved"]), base),
               Spacer(1, 8), Paragraph("漏洞库更新：{}<br/>最近安全扫描：{}<br/>累计保护 {} 天".format(
                   escape(report["risk_data"]["virus_update_time"] or "--"), escape(report["risk_data"]["risk_scan_time"] or "--"), overview["protect_days"]), small)]
    table = Table([[chart, summary]], colWidths=[chart_width, content_width - chart_width])
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    story.extend([table, Spacer(1, 20), HRFlowable(width="100%", color=colors.HexColor("#ececef")), Spacer(1, 22)])
    protection = report["protection"]
    protection_count = Paragraph("已开启 {} / 6 项防护能力".format(sum(bool(v) for v in protection.values())),
                                 ParagraphStyle("防护数量", parent=small, alignment=2))
    paragraph = Table([[Paragraph("二、防护能力", heading), protection_count]],
                      colWidths=[content_width / 2] * 2)
    paragraph.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                   ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                   ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    paragraph.keepWithNext = True
    paragraph._report_anchor = "protection"
    paragraph._report_title = "二、防护能力"
    story.append(paragraph)
    cells = []
    for key, name in [("firewall", "系统防火墙"), ("ssh_protection", "SSH 防护"), ("system_hardening", "系统加固"),
                      ("tamper_protection", "防篡改"), ("intrusion_detection", "入侵检测"), ("auto_backup", "自动备份")]:
        state = protection[key]
        cell = Drawing(content_width / 3 - 20, 16)
        cell.add(Circle(5, 8, 5, fillColor=colors.HexColor("#4aa64a" if state else "#ed3d37"), strokeColor=None))
        if state:
            cell.add(Line(2, 8, 4, 6, strokeColor=colors.white, strokeWidth=.8))
            cell.add(Line(4, 6, 8, 10, strokeColor=colors.white, strokeWidth=.8))
        else:
            cell.add(String(5, 5.5, "×", textAnchor="middle", fontName="SecurityReport", fontSize=7.5, fillColor=colors.white))
        cell.add(String(14, 5, name, fontName="SecurityReportBold", fontSize=9))
        cell.add(String(cell.width, 5, "已开启" if state else "未开启", textAnchor="end", fontName="SecurityReport", fontSize=7.5, fillColor=colors.HexColor("#96969d")))
        cells.append(cell)
    table = Table([cells[:3], cells[3:]], colWidths=[content_width / 3] * 3, rowHeights=[32, 32])
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#fafafa")),
                               ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 10),
                               ("INNERGRID", (0, 0), (-1, -1), 8, colors.white)]))
    story.extend([Spacer(1, 18), table, Spacer(1, 20), HRFlowable(width="100%", color=colors.HexColor("#ececef")), Spacer(1, 22)])
    paragraph = Paragraph("三、检测概览", heading)
    paragraph._report_anchor = "detection"
    paragraph._report_title = "三、检测概览"
    story.append(paragraph)
    cards = []
    for key, title in [("waf", "WAF 防护"), ("homepage_risk", "首页风险"), ("trojan", "木马检测"),
                       ("website_scan", "网站扫描"), ("baseline", "基线检查")]:
        data = overview[key]
        chart = Drawing(content_width / 2 - 45, 98 if key in ("waf", "homepage_risk", "trojan") else 74)
        chart.add(String(0, chart.height - 10, title, fontName="SecurityReportBold", fontSize=9.75))
        if key in ("waf", "trojan"):
            bars = [("累计拦截", data["blocked_request_total"]), ("今日拦截", data["today_blocked_request_count"])] if key == "waf" else [("高危", data["high_risk_count"]), ("已扫描", data["scanned_file_count"])]
            maximum = max(bars[0][1], bars[1][1], 1)
            if key == "waf":
                number = str(bars[0][1])
                chart.add(String(0, chart.height - 34, number, fontName="SecurityReport", fontSize=15))
                chart.add(String(pdfmetrics.stringWidth(number, "SecurityReport", 15) + 2, chart.height - 34,
                                 "次累计拦截", fontName="SecurityReport", fontSize=8.25))
            for index, (label, count) in enumerate(bars):
                y = chart.height - (64 if key == "waf" else 34) - index * 14
                chart.add(String(0, y, label, fontName="SecurityReport", fontSize=7.5, fillColor=colors.HexColor("#64646b")))
                chart.add(Rect(40, y - 1, (chart.width - 65) * count / maximum, 7.5, fillColor=colors.HexColor(palette[1 - index]) if count else None, strokeColor=None))
                chart.add(String(chart.width - 18, y, str(count), fontName="Helvetica", fontSize=7.5))
        if key == "homepage_risk":
            number = str(data["score"])
            chart.add(String(0, 64, number, fontName="SecurityReport", fontSize=15, fillColor=colors.HexColor(palette[1])))
            chart.add(String(pdfmetrics.stringWidth(number, "SecurityReport", 15) + 2, 64,
                             "分　待处理 {} 项".format(data["risk_count"]), fontName="SecurityReport", fontSize=8.25))
            home = data["risk_counts"]
            total = max(sum(home.values()), 1)
            x = 0
            for index, level in enumerate(("serious", "high", "medium", "low", "unknown")):
                segment = chart.width * home[level] / total
                chart.add(Rect(x, 35, segment, 8.25, fillColor=colors.HexColor(palette[index]), strokeColor=None))
                x += segment
            chart.add(String(0, 17, "紧急 {serious} / 高 {high} / 中 {medium} / 低 {low} / 未知 {unknown}".format(**home), fontName="SecurityReport", fontSize=7.5))
        if key in ("website_scan", "baseline"):
            number = str(data["risk_count"])
            chart.add(String(0, 40, number, fontName="SecurityReport", fontSize=15))
            chart.add(String(pdfmetrics.stringWidth(number, "SecurityReport", 15) + 2, 40,
                             "个风险项" if key == "website_scan" else "项未通过", fontName="SecurityReport", fontSize=8.25))
        if key in ("trojan", "website_scan", "baseline"):
            chart.add(String(0, 2, "最近{}：{}".format("检查" if key == "baseline" else "扫描", data["scan_time"] or "--"), fontName="SecurityReport", fontSize=7.5, fillColor=colors.HexColor("#9b9ba3")))
        cards.append(chart)
    table = Table([cards[:2], cards[2:4], [cards[4], ""]], colWidths=[content_width / 2] * 2)
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 22.5),
                               ("TOPPADDING", (0, 0), (-1, -1), 10), ("BOTTOMPADDING", (0, 0), (-1, -1), 16),
                               ("LINEBELOW", (0, 0), (-1, -1), .5, colors.HexColor("#ececef"))]))
    story.append(table)
    story.append(PageBreak())
    for anchor, title in [("login-records", "四、近期登录记录"), ("ssh-logins", "4.1 SSH 最近 5 条登录记录"),
                          ("panel-logins", "4.2 宝塔面板最近 5 条登录记录")]:
        paragraph = Paragraph(title, heading if anchor == "login-records" else subheading)
        paragraph._report_anchor = anchor
        paragraph._report_title = title
        story.append(paragraph)
        if anchor == "login-records":
            continue
        is_ssh = anchor == "ssh-logins"
        rows = [["IP 地址", "登录时间", "端口", "状态", "用户" if is_ssh else "浏览器"]]
        rows.extend([[item["source_ip"] or "--", item["login_time"] or "--", str(item["source_port"] or "--"),
                      "成功" if item["status"] == "success" else "失败", item["username" if is_ssh else "browser_type"] or "--"]
                     for item in report["login_records"]["ssh" if is_ssh else "panel"]])
        if len(rows) == 1:
            rows.append(["暂无登录记录", "", "", "", ""])
        table = Table([[Paragraph(escape(value), base) for value in row] for row in rows],
                      colWidths=[content_width * part for part in (.26, .34, .12, .10, .18)], repeatRows=1)
        table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f7f8fa")),
                                   ("TOPPADDING", (0, 0), (-1, -1), 7.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 7.5),
                                   ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, -1), .5, colors.HexColor("#f0f0f2"))]))
        story.append(table)
    paragraph = Paragraph("五、最新安全动态", heading)
    paragraph._report_anchor = "security-events"
    paragraph._report_title = "五、最新安全动态"
    story.extend([PageBreak(), paragraph, Paragraph("共 {} 项，报表展示前 {} 项".format(report["risk_data"]["total"], len(report["risk_items"])), small)])
    levels = {4: "紧急", 3: "高风险", 2: "中风险", 1: "低风险"}
    for group_index, (risk_type, group) in enumerate(groupby(sorted(report["risk_items"], key=lambda item: item["risk_type"]), key=lambda item: item["risk_type"]), 1):
        items = list(group)
        paragraph = Paragraph('<font color="#4aa64a">▏</font>{} <font color="#aaaab1" size="7.5">{} 项</font>'.format(escape(risk_type or "未分类"), len(items)), subheading)
        paragraph._report_anchor = "risk-group-{}".format(group_index)
        paragraph._report_title = risk_type or "未分类"
        story.extend([paragraph, HRFlowable(width="100%", color=colors.HexColor("#ececef"))])
        for index, item in enumerate(items, 1):
            level = item["risk_level"]
            color = palette[4 - level] if level in levels else palette[4]
            badge = Paragraph('<font color="#ed3d37" size="7.5">{}</font>'.format(levels.get(level, "未知")), base)
            title = Table([["{:02d}".format(index),
                            Paragraph(escape(item["risk_behavior"] or "--"), risk_title), badge]], colWidths=[20, content_width - 68, 48])
            title.setStyle(TableStyle([("BACKGROUND", (0, 0), (0, 0), colors.HexColor(color)),
                                       ("FONTNAME", (0, 0), (0, 0), "Helvetica-Bold"),
                                       ("FONTSIZE", (0, 0), (0, 0), 9),
                                       ("TEXTCOLOR", (0, 0), (0, 0), colors.white),
                                       ("ALIGN", (0, 0), (0, 0), "CENTER"),
                                       ("LEFTPADDING", (0, 0), (0, 0), 0),
                                       ("RIGHTPADDING", (0, 0), (0, 0), 0),
                                       ("BACKGROUND", (2, 0), (2, 0), colors.HexColor("#fff0f1")),
                                       ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (1, 0), (1, 0), 16)]))
            metadata = "类型：{}　来源 IP：{}　发现时间：{}{}".format(item["risk_type"] or "--", item["source_ip"] or "--", item["discovery_time"] or "--", "　支持自动修复" if item["is_autofix"] else "")
            meta_style = ParagraphStyle("风险说明", parent=small, leftIndent=36)
            story.extend([Spacer(1, 12), KeepTogether([title, Paragraph(escape(metadata), meta_style)])])
            info = item["risk_info"]
            if info["description"]:
                text = escape(re.sub(r"<br\s*/?>", "\n", info["description"], flags=re.I)).replace("\n", "<br/>")
                story.extend([Spacer(1, 5), Paragraph(text, detail)])
            if info["solution"]:
                text = escape(re.sub(r"<br\s*/?>", "\n", info["solution"], flags=re.I)).replace("\n", "<br/>")
                solution_style = ParagraphStyle("修复建议", parent=detail, rightIndent=12, backColor=colors.HexColor("#f8f8f9"), borderPadding=(9, 12, 9, 12), spaceBefore=10, spaceAfter=10)
                story.append(Paragraph("<b>修复建议</b><br/>" + text, solution_style))
            story.extend([Spacer(1, 10), HRFlowable(width="100%", color=colors.HexColor("#ededf0"))])
    if not report["risk_items"]:
        story.append(Paragraph("暂无安全事件", small))
    output = io.BytesIO()
    doc = SecurityReportDocument(output, pagesize=A4, title=report["title"] + " - " + report["node_name"])
    doc.report = report
    doc.assets = assets_dir
    doc.logo = doc.assets / "bt_logo_new.png"
    doc.body_pages = 0
    doc.addPageTemplates([
        PageTemplate("封面", [Frame(0, 0, width, height)], onPage=doc.draw_page),
        PageTemplate("目录", [Frame(40.5, 15 * mm, width - 81, height - 29 * mm - 52.5, leftPadding=0, rightPadding=0)], onPage=doc.draw_page),
        PageTemplate("正文", [Frame(27, 15 * mm, content_width, height - 29 * mm - 6, leftPadding=0, rightPadding=0, topPadding=0)], onPage=doc.draw_page),
    ])
    # 先确定正文总页数，再绘制完整页码；目录通过排版回调计算实际页码。
    doc.multiBuild(copy.deepcopy(story))
    doc.body_pages = doc.page - 2
    output.seek(0)
    output.truncate()
    doc.multiBuild(story)
    return output.getvalue()
