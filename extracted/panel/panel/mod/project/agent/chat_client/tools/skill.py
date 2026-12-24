
import os
import json
from . import register_tool
from .base import _xml_response
from ..skills import skill_manager

# 动态生成文档字符串以包含可用 skills
def _get_skill_doc():
    skills = skill_manager.all_enabled()
    
    if not skills:
        return "加载任务所需的专用技能；当前无可用技能。"

    skill_list = "\n".join([
        f"  <skill>\n    <name>{s.name}</name>\n    <description>{s.description}</description>\n  </skill>"
        for s in skills
    ])

    return f"""技能与任务直接匹配且有帮助时，加载其指令、工作流和资源说明；上下文已有相同内容则勿重复加载。
结果位于 `<skill_content name="...">` 区块。

<available_skills>
{skill_list}
</available_skills>

name 须精确匹配上方可用技能名称。
"""


class Skills:
    """
    Skills, 动态加载Skills列表,通过动态生成 __doc__ 来更新可用技能列表。
    """
    
    __name__ = "Skills"
    
    @property
    def __doc__(self):
        # 每次访问 __doc__ 时都重新生成，确保获取最新的 skills 状态
        return _get_skill_doc()
    
    def __call__(self, name: str):
        """
        加载任务所需的专用技能。

        Args:
            name: available_skills 中的精确技能名称。
        """
        skill_obj = skill_manager.get_enabled(name)
        
        if not skill_obj:
            target_skill = skill_manager.get(name)
            if target_skill and not skill_manager.is_enabled(name):
                return _xml_response("Skills", "error", f"Skill '{name}' is disabled.")
            available = ", ".join([s.name for s in skill_manager.all_enabled()])
            return _xml_response("Skills", "error", f"Skill '{name}' not found. Available skills: {available or 'none'}")

        # 获取文件列表
        skill_dir = os.path.dirname(skill_obj.location)
        files = skill_manager.list_files(skill_dir)
        file_list_str = "\n".join([f"<file>{f}</file>" for f in files])

        output = [
            f"<skill_content name=\"{skill_obj.name}\">",
            f"# Skill: {skill_obj.name}",
            "",
            skill_obj.content.strip(),
            "",
            f"Base directory for this skill: {skill_dir}",
            "Relative paths in this skill (e.g., scripts/, reference/) are relative to this base directory.",
            "Note: file list is sampled. limited to 50 files.",
            "",
            "<skill_files>",
            file_list_str,
            "</skill_files>",
            "</skill_content>"
        ]

        return _xml_response("Skills", "done", "\n".join(output))


# 注册工具
Skills = register_tool(category="Agent", name_cn="Skills", risk_level="low")(Skills())
