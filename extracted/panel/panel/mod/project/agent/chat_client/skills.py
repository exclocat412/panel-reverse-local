import os
import re
import time
import hashlib
import shutil
import zipfile
import tarfile
import yaml
from typing import List, Dict, Optional
import public
from .mcp_bridge import BtMcpBridge, _panel_path as _get_panel_path

# 过时子技能目录清理
# 哈希匹配才删
_STALE_SKILL_DIRS = {
    "btpanel/btpanel_database": "0ba16c36509e5a7daf9607f6fe2f84983d076889b5854e9d2e43fadff5b754ff",
    "btpanel/btpanel_firewall": "b8eec75ae68efaae27aa36eb0456d5361c1751b19fd76cfd035ba42450ced158",
    "btpanel/btpanel_site": "208c3b00f4ef3e9ab85fe647f1673e75e0ef5dff3c0d5c876b67de5260331cbe",
    "btpanel/btpanel_software": "87936c3fd1afab14f992008f319ce5e24e9bcdb917393b2c8a8dffbabcfe2e01",
    "btpanel/btpanel_runtime": "f29563e7fecfe7914f5fd48d5a28fa298672f61c79bc26c1d0b81af79372b853",
}


def _dir_hash(dir_path):
    """目录内容指纹：排序后对 (相对路径, 文件内容) 做 sha256。"""
    h = hashlib.sha256()
    for root, dirs, files in os.walk(dir_path):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith("."))
        for fn in sorted(files):
            if fn.startswith("."):
                continue
            fp = os.path.join(root, fn)
            rel = os.path.relpath(fp, dir_path).replace(os.sep, "/")
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            with open(fp, "rb") as f:
                h.update(f.read())
            h.update(b"\0")
    return h.hexdigest()


class Skill:
    def __init__(self, name: str, location: str, description: str, content: str, metadata: Dict):
        self.name = name
        self.location = location
        self.description = description
        self.content = content
        self.metadata = metadata

class SkillManager:
    _instance = None
    
    # 全局 Skills 目录，默认为 chat_client 上一级的 skills 目录
    # 也可以通过环境变量 BT_AGENT_SKILLS_DIR 覆盖
    SKILLS_DIR = f"{_get_panel_path()}/data/agent/skills"
    SKILLS_STATE_FILE = f"{_get_panel_path()}/data/agent/skills_state.json"

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        self._ensure_skills_dir()
        self._state = self._load_state()
        self._bridge = BtMcpBridge()
        self._official_names = {"btpanel", "btpanel_mail", "btwaf"}
        self._cleanup_stale_skills()

    def _cleanup_stale_skills(self):
        """删除已知过时的子技能目录（仅当目录内容哈希匹配）。"""
        for rel, expected in _STALE_SKILL_DIRS.items():
            target = os.path.join(self.SKILLS_DIR, rel)
            if not os.path.isdir(target):
                continue
            try:
                if _dir_hash(target) == expected:
                    shutil.rmtree(target, ignore_errors=True)
                    public.print_log("已删除过时技能目录: %s" % rel)
            except Exception:
                pass

    def _ensure_skills_dir(self):
        if not os.path.exists(self.SKILLS_DIR):
            try:
                os.makedirs(self.SKILLS_DIR)
            except OSError:
                pass

    def _load_state(self) -> Dict:
        default_state = {"disabled_skills": []}
        if not os.path.exists(self.SKILLS_STATE_FILE):
            return default_state
        try:
            with open(self.SKILLS_STATE_FILE, "r", encoding="utf-8") as f:
                state = yaml.safe_load(f)
            if not isinstance(state, dict):
                return default_state
            disabled = state.get("disabled_skills", [])
            if not isinstance(disabled, list):
                disabled = []
            return {"disabled_skills": [str(name).strip() for name in disabled if str(name).strip()]}
        except Exception:
            return default_state

    def _save_state(self) -> bool:
        try:
            state_dir = os.path.dirname(self.SKILLS_STATE_FILE)
            if state_dir and not os.path.exists(state_dir):
                os.makedirs(state_dir)
            with open(self.SKILLS_STATE_FILE, "w", encoding="utf-8") as f:
                yaml.safe_dump(self._state, f, allow_unicode=True, sort_keys=False)
            return True
        except Exception:
            return False

    def _normalize_names(self, names: List[str]) -> List[str]:
        if not isinstance(names, list):
            return []
        normalized = []
        for name in names:
            if name is None:
                continue
            normalized_name = str(name).strip()
            if normalized_name and normalized_name not in normalized:
                normalized.append(normalized_name)
        return normalized

    def _disabled_name_set(self) -> set:
        disabled_names = self._state.get("disabled_skills", [])
        normalized = self._normalize_names(disabled_names)
        self._state["disabled_skills"] = normalized
        return set(normalized)

    def _skill_is_disabled(self, skill: Skill) -> bool:
        disabled = self._disabled_name_set()
        if skill.name in disabled:
            return True
        # 容器型技能包：UI 按顶层目录粒度开关，禁用顶层即禁用其下所有嵌套子技能
        top = skill.metadata.get("_top_name")
        return bool(top) and top in disabled

    def all(self) -> List[Skill]:
        local_skills = self._scan_root(self.SKILLS_DIR, "local")
        plugin_dir = self._bridge.skills_dir()
        plugin_skills = self._scan_root(plugin_dir, "bt_mcp") if plugin_dir else []

        plugin_official_roots = {
            skill.metadata.get("_top_name") for skill in plugin_skills
            if skill.name in self._official_names
        }

        result = {}
        for skill in local_skills:
            if skill.metadata.get("_top_name") in plugin_official_roots:
                continue
            result[skill.name] = skill

        for skill in plugin_skills:
            if skill.name in result and skill.name not in self._official_names:
                continue
            result[skill.name] = skill

        skills = list(result.values())
        # 按 name 排序，保证 Skills 顺序确定（保缓存）
        skills.sort(key=lambda s: s.name)
        return skills

    def _scan_root(self, root_dir: Optional[str], source: str) -> List[Skill]:
        skills = []
        if not root_dir or not os.path.exists(root_dir):
            return skills
        for root, dirs, files in os.walk(root_dir):
            if 'SKILL.md' in files:
                skill = self._load_skill_from_dir(root, root_dir, source)
                if skill:
                    skills.append(skill)
        return skills

    def get(self, name: str) -> Optional[Skill]:
        # 遍历所有 skills 查找匹配的名字
        for skill in self.all():
            if skill.name == name:
                return skill
        return None

    def get_enabled(self, name: str) -> Optional[Skill]:
        skill = self.get(name)
        if not skill:
            return None
        if not self.is_enabled(name):
            return None
        return skill

    def all_enabled(self) -> List[Skill]:
        return [skill for skill in self.all() if not self._skill_is_disabled(skill)]

    def is_enabled(self, name: str) -> bool:
        skill = self.get(name)
        if not skill:
            return False
        return not self._skill_is_disabled(skill)

    def set_skill_enabled(self, name: str, enabled: bool) -> Dict:
        skill = self.get(name)
        if not skill:
            return {"status": False, "msg": f"技能不存在: {name}"}
        disabled_names = self._disabled_name_set()
        if enabled:
            disabled_names.discard(name)
        else:
            disabled_names.add(name)
        self._state["disabled_skills"] = sorted(disabled_names)
        if not self._save_state():
            return {"status": False, "msg": "保存技能状态失败"}
        return {"status": True, "msg": "设置成功"}

    def set_enabled_skills(self, enabled_names: List[str]) -> Dict:
        normalized_enabled = set(self._normalize_names(enabled_names))
        all_skills = self.all()
        all_names = {skill.name for skill in all_skills}
        invalid_names = sorted([name for name in normalized_enabled if name not in all_names])
        final_enabled = sorted([name for name in normalized_enabled if name in all_names])
        disabled_names = sorted(list(all_names - set(final_enabled)))
        self._state["disabled_skills"] = disabled_names
        if not self._save_state():
            return {"status": False, "msg": "保存技能状态失败"}
        return {
            "status": True,
            "msg": "设置成功",
            "enabled_skills": final_enabled,
            "disabled_skills": disabled_names,
            "invalid_skills": invalid_names
        }

    def get_all_skills_info(self) -> List[Dict]:
        infos = []
        for skill in self.all():
            infos.append({
                "name": skill.name,
                "description": skill.description,
                "location": skill.location,
                "enabled": not self._skill_is_disabled(skill),
                "metadata": skill.metadata
            })
        return infos

    def _load_skill_from_dir(self, skill_dir: str, root_dir: Optional[str] = None,
                             source: str = "local") -> Optional[Skill]:
        # 查找 SKILL.md
        skill_md_path = os.path.join(skill_dir, "SKILL.md")
        if not os.path.exists(skill_md_path):
            return None

        try:
            with open(skill_md_path, 'r', encoding='utf-8') as f:
                content = f.read()
            
            metadata, body = self._parse_frontmatter(content)
            
            name = metadata.get('name', os.path.basename(skill_dir))
            description = metadata.get('description', '')
            metadata = dict(metadata)
            metadata["_source"] = source
            if root_dir:
                rel = os.path.relpath(skill_dir, root_dir)
                metadata["_top_name"] = rel.split(os.sep, 1)[0] if rel != "." else os.path.basename(skill_dir)
            else:
                metadata["_top_name"] = os.path.basename(skill_dir)

            return Skill(
                name=name,
                location=skill_md_path,
                description=description,
                content=body,
                metadata=metadata
            )
        except Exception as e:
            # print(f"Error loading skill from {skill_dir}: {e}")
            return None

    def _parse_frontmatter(self, content: str) -> (Dict, str):
        """
        解析 YAML Frontmatter
        格式:
        ---
        key: value
        ---
        body
        """
        frontmatter_regex = re.compile(r'^---\s*\n(.*?)\n---\s*\n', re.DOTALL)
        match = frontmatter_regex.match(content)
        
        metadata = {}
        body = content
        
        if match:
            yaml_content = match.group(1)
            body = content[match.end():]
            
            # 使用 PyYAML 解析
            try:
                parsed_yaml = yaml.safe_load(yaml_content)
                if isinstance(parsed_yaml, dict):
                    metadata = parsed_yaml
            except yaml.YAMLError:
                # 解析失败时保留空字典或根据需求处理
                pass
        
        return metadata, body

    def list_files(self, skill_dir: str, limit: int = 50) -> List[str]:
        """
        列出 skill 目录下的文件，排除隐藏文件和 SKILL.md
        """
        files = []
        for root, dirs, filenames in os.walk(skill_dir):
            # 排除隐藏目录
            dirs[:] = [d for d in dirs if not d.startswith('.')]
            
            for filename in filenames:
                if filename == "SKILL.md" or filename.startswith('.'):
                    continue
                
                full_path = os.path.join(root, filename)
                files.append(full_path)
                
                if len(files) >= limit:
                    return files
        return files

# 全局单例
skill_manager = SkillManager.get_instance()


# ---------------------------------------------------------------------------
# Skill 压缩包安全解压：路径 containment + 危险成员过滤
# ---------------------------------------------------------------------------
def sanitize_skill_name(name):
    """压缩包名 → 安全子目录名（仅 [A-Za-z0-9_-.]，去前导点，空则时间戳兜底）"""
    cleaned = ''.join(c for c in name if c.isalnum() or c in '_-.').lstrip('.')
    return cleaned or f"skill_{int(time.time())}"


def _skill_within(dest, member_name):
    """成员解析后必须落在 dest 内（realpath 兜底已存在 symlink 前缀）"""
    dest = os.path.realpath(dest)
    target = os.path.realpath(os.path.join(dest, member_name))
    return target == dest or target.startswith(dest + os.sep)


def has_top_level_dir(names):
    """是否单一非空顶层目录；顺带拒绝绝对路径 / .. 穿越（早期友好报错）

    根目录散文件标记为 '' → 视为无顶层目录，与历史行为一致。
    """
    top = set()
    for raw in names:
        name = raw.replace('\\', '/')
        if not name or name == '/':
            continue
        if name[0] == '/' or (len(name) > 1 and name[1] == ':'):
            raise ValueError(f"非法绝对路径成员: {raw}")
        seg = name.split('/')
        if '..' in seg:
            raise ValueError(f"非法路径穿越成员: {raw}")
        top.add(seg[0] if '/' in name else '')
    return len(top) == 1 and '' not in top


def extract_zip_safe(zip_ref, dest):
    for info in zip_ref.infolist():
        if not _skill_within(dest, info.filename):
            raise ValueError(f"非法路径: {info.filename}")
        zip_ref.extract(info, dest)


def extract_tar_safe(tar_ref, dest):
    # ponytail: 拒绝一切非普通文件成员——Skill 包不需要链接/设备/管道
    for m in tar_ref.getmembers():
        if m.issym() or m.islnk() or m.isdev() or m.ischr() or m.isblk() or m.isfifo():
            raise ValueError(f"非法成员类型: {m.name}")
        if not _skill_within(dest, m.name):
            raise ValueError(f"非法路径: {m.name}")
        tar_ref.extract(m, dest)
