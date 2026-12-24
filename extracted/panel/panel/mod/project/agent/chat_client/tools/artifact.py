"""聊天产物工具：把模型写好的文件发布给用户预览、下载。"""

from . import register_tool
from .base import _xml_response
from ..out_file import OutputFile


@register_tool(category="Agent", name_cn="交付产物", risk_level="medium", parallel_safe=False)
def Artifact(file_path: str) -> str:
    """有受众的成果（报告、方案、参考文档、决策依据）只写在回答里不算交付完整，应当发布为产物；
    即使它是被当作问题问的也一样——先在回答里给出结论，再用一句话提供产物。
    用户马上要自己动手用的一条命令或结论不必发布。
    通常先用 Write/Edit 把内容写成文件（放在产物工作目录下），再把它的路径交给本工具；
    可反复发布，同名以最后一次为准；发布你没写过的文件前，必须完整读取它。
    按内容选最合适的形式，不要一律用 .md：需要看图才说得清的（架构、拓扑、流程、对比、时间线）
    用自包含的 .html，样式与图形内联、不依赖外部资源；步骤、方案、清单、会被复制或纳入版本管理
    的用 .md；用户直接要用的配置或脚本，保持原始扩展名。
    html 要当页面来设计（版式、层级、表格服务于阅读），不要把 markdown 段落塞进 <pre>；
    内容简单到一两屏就看完的，不要包成页面。文件名用简洁的名字（如 巡检报告.html），
    不要拿整句摘要当文件名。产物不超过 16MB，内联的图片等资源也算在这个大小里，不要嵌入大图。
    Args:
        file_path: 要交付的文件绝对路径。
    """
    try:
        final_name, size = OutputFile.deliver(file_path)
        return _xml_response(
            "Artifact", "done",
            "产物已就绪，本次回答结束后会提供给用户预览和下载："
            "{0}（{1} 字节）".format(final_name, size),
        )
    except ValueError as e:
        return _xml_response("Artifact", "error", str(e))
    except Exception:
        # 产物失败不向模型回显任何内部位置。
        return _xml_response(
            "Artifact", "error", "产物交付失败；请检查文件路径后重试。")
