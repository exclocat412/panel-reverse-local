# coding: utf-8
"""安全概览报告的数据汇总和文件导出，兼容 Python 3.7。"""

import base64
import os
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

import public
from jinja2 import Environment, FileSystemLoader


REPORT_STATIC_URL = "https://download.bt.cn/safeCloud/safe_report.zip"


def _ensure_static():
    """首次调用下载静态资源包，返回解压后的 static 目录。"""
    static_dir = Path(public.get_panel_path()) / "data" / "security_report_package" / "static"
    if (static_dir / "NotoSansSC-Regular.ttf").is_file():
        return static_dir
    try:
        static_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        zip_path = static_dir.parent / "safe_report.zip"
        public.downloadFile(REPORT_STATIC_URL, str(zip_path))
        with zipfile.ZipFile(str(zip_path)) as package:
            package.extractall(str(static_dir.parent))
        zip_path.unlink()
    except Exception as error:
        public.print_log("安全报表静态资源下载失败：{}".format(error))
        return None
    return static_dir


def export_report(model, get):
    """按节点汇总安全概览页面的数据，生成 HTML 和 PDF 文件。"""
    try:
        from pluginAuth import Plugin
        is_enterprise = int(Plugin(False).get_plugin_list()["ltd"]) > time.time()
    except Exception:
        is_enterprise = False
    if not is_enterprise:
        return public.return_data(False, {}, error_msg="当前功能为企业版专享")

    try:
        node_id = int(get.get("node_id", 0) or 0)
    except (TypeError, ValueError):
        return public.return_data(False, {}, error_msg="节点ID格式错误")
    if node_id < 0:
        return public.return_data(False, {}, error_msg="节点ID格式错误")
    if node_id > 0 and model._node_online(node_id) is False:
        return public.return_data(False, {}, error_msg="节点离线，无法导出安全报表")

    node = None
    if node_id > 0:
        from mod.project.node.nodeutil import ServerNode
        node = ServerNode.new_by_id(node_id)
        if not node:
            return public.return_data(False, {}, error_msg="节点不存在")

    report = {"title": get.get("title", "安全概览报告").strip()}
    if not report["title"]:
        return public.return_data(False, {}, error_msg="请输入报告标题")
    sources = {
        "overview": ("get_security_overview", model.get_security_overview),
        "statistics": ("get_risk_statistics", model.get_risk_statistics),
        "score": ("get_risk_score", model.get_risk_score),
        "protection": ("get_protection_status", model.get_protection_status),
        "login_records": ("get_login_records", model.get_login_records),
        "risk_data": ("get_risk_list", model.get_risk_list),
    }
    for name, (endpoint, method) in sources.items():
        request = {"node_id": 0}
        if name == "risk_data":
            request.update({"p": 1, "limit": model.MAX_LIMIT})
        if node and not getattr(node, "is_local", False):
            try:
                response, error = node._request("/mod/safe/com/" + endpoint, "", pdata=request)
            except Exception as request_error:
                public.print_log("安全报表[节点{}]请求失败：{}".format(node_id, request_error))
                return public.return_data(False, {}, error_msg="请求目标节点失败")
            if error:
                return public.return_data(False, {}, error_msg="导出失败，{}：{}".format(name, error))
            response = model._normalize_remote_safe_response(response)
        else:
            response = method(request)
        if not isinstance(response, dict) or not response.get("status"):
            message = response.get("error_msg") if isinstance(response, dict) else "数据格式错误"
            return public.return_data(False, {}, error_msg="导出失败，{}：{}".format(name, message))
        report[name] = response.get("data")

    risk_data = report["risk_data"]
    items = list(risk_data.get("items") or [])[:model.MAX_LIMIT]
    report["risk_items"] = items
    report["node_id"] = node_id
    report["node_name"] = model._node_name(node_id)
    report["node_ip"] = model._node_ip(node_id)
    report["generated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    template_dir = Path(__file__).parent
    static_dir = _ensure_static()
    if static_dir is None:
        return public.return_data(False, {}, error_msg="报表资源下载失败")
    for name in ("cover", "header"):
        report[name + "_image"] = "data:image/png;base64," + base64.b64encode(
            (static_dir / ("report-" + name + ".png")).read_bytes()
        ).decode("ascii")
    template = Environment(loader=FileSystemLoader([str(template_dir), str(static_dir.parent)]), autoescape=True).get_template(
        "security_report.html"
    )
    html = template.render(**report)
    html_content = html.encode("utf-8")
    try:
        from .pdf import build_pdf

        pdf_content = build_pdf(report, static_dir)
    except Exception as error:
        public.print_log("安全报表 PDF 生成失败：{}".format(error))
        return public.return_data(False, {}, error_msg="PDF 生成失败")

    basename = "安全概览-节点{}-{}".format(node_id, report["generated_at"][:10].replace("-", ""))
    files = {}
    try:
        os.makedirs(model.REPORT_DIR, mode=0o700, exist_ok=True)
        os.chmod(model.REPORT_DIR, 0o700)
        with tempfile.TemporaryDirectory(dir=model.REPORT_DIR) as temp_dir:
            for report_format, content in (("html", html_content), ("pdf", pdf_content)):
                filename = "{}.{}".format(basename, report_format)
                path = os.path.join(model.REPORT_DIR, filename)
                temp_path = os.path.join(temp_dir, filename)
                with open(temp_path, "wb") as report_file:
                    report_file.write(content)
                os.chmod(temp_path, 0o600)
                files[report_format] = {
                    "path": path, "url": "/download?filename=" + quote(path, safe=""),
                    "filename": filename,
                }
            for report_file in files.values():
                os.replace(os.path.join(temp_dir, report_file["filename"]), report_file["path"])
        for old_file in Path(model.REPORT_DIR).glob(basename + "-*"):
            if old_file.suffix in (".html", ".pdf"):
                old_file.unlink()
    except OSError as error:
        public.print_log("安全报表保存失败：{}".format(error))
        return public.return_data(False, {}, error_msg="报表保存失败")
    return public.return_data(True, files)
