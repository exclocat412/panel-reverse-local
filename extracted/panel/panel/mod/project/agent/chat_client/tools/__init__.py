import copy
import inspect
import json
import functools
import os
import re
import threading
import time
from typing import Dict, Any, Callable, List, Optional, get_type_hints, Union

from .base import coerce_args
from ..mcp_bridge import BtMcpBridge
from ..tool_search import BASE_TOOL_IDS
from ..alpha_runtime.config import HARNESS_TOOLS


def _parse_docstring_args(doc: Optional[str]) -> Dict[str, str]:
    """解析规范风格 docstring 的 Args: 段，返回 {参数名: 说明}。
    续行合并；遇到不缩进的行（Returns/Raises 等）即终止。无 Args 段返回空 dict。
    """
    if not doc:
        return {}
    lines = doc.splitlines()
    i = 0
    while i < len(lines):
        if lines[i].strip() == "Args:":
            break
        i += 1
    else:
        return {}
    result: Dict[str, str] = {}
    current_param = None
    parts: List[str] = []
    for line in lines[i + 1:]:
        # 遇到不缩进的行 = Args 段结束（下一个段落如 Returns:）
        if line and not line[0].isspace():
            break
        stripped = line.strip()
        if not stripped:
            continue
        m = re.match(r"^(\w+)\s*:\s*(.*)$", stripped)
        if m:
            if current_param:
                result[current_param] = " ".join(parts).strip()
            current_param = m.group(1)
            parts = [m.group(2)] if m.group(2) else []
        elif current_param:
            # 当前参数的多行说明，合并进来
            parts.append(stripped)
    if current_param:
        result[current_param] = " ".join(parts).strip()
    return result


def _docstring_description(doc: Optional[str]) -> str:
    """函数说明不重复携带已进入参数 Schema 的 Args 段。"""
    if not doc:
        return "No description provided."
    lines = doc.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == "Args:":
            return "\n".join(lines[:index]).rstrip() or "No description provided."
    return doc.strip()


class ToolRegistry:
    # 状态持久化文件路径
    STATE_FILE = "/www/server/panel/data/agent/tools_state.json"

    # 冻结名单：插件给了这些名也直接跳过、不注册（区别于功能类的“同名互斥”）。
    # 基础类——状态绑进程搬不走（后台命令/沙箱/跨会话持久化）：
    SKIP_TOOL_NAMES = frozenset({
        "Read", "Write", "Edit", "Glob", "Grep", "LS", "DeleteFile", "Upload",
        "Bash", "BashStatus", "BashStop", "ReadOnlyBash", "WebFetch",
        "WebCheck", "WebSearch", "Artifact",
    # 版本偏差护栏兜底：旧工具名，防旧插件/误用场景注册为桥接功能工具
    "RunCommand", "CheckCommandStatus", "StopCommand", "SearchReplace",
        # 等效能力——消费方自有，去重（Skills 扫盘 / SubAgent / Todo）：
        "SubAgent", "TodoRead", "TodoWrite", "Skills", "SkillList", "SkillGet",
    })
    # 仅直接注入请求的内部工具，不能被插件注册或出现在用户工具目录中。
    INTERNAL_TOOL_NAMES = frozenset({"ToolSearch", "ToolInvoke", "ExitPlanMode"})

    def __init__(self):
        self._tools: Dict[str, Callable] = {}
        self._schemas: List[Dict[str, Any]] = []
        self._metadata: Dict[str, Dict[str, Any]] = {}
        # Harness 私有调度属性，不进入模型 Schema 或前端工具目录。
        # 工具默认并行，仅代码修改工具显式串行。
        self._parallel_safe: Dict[str, bool] = {}
        # 插件工具（桥刷新时换装，独立存储不覆盖内置）
        self._bridge_tools: Dict[str, Callable] = {}
        self._bridge_schemas: List[Dict[str, Any]] = []
        self._bridge_metadata: Dict[str, Dict[str, Any]] = {}
        # 状态
        self._states: Dict[str, Dict[str, Any]] = self._load_states()
        self._bridge = BtMcpBridge()
        self._bridge_lock = threading.RLock()
        self._bridge_refresh_lock = threading.Lock()
        self._last_bridge_refresh = 0
        self._bridge_refresh_interval = 5

    def _load_states(self) -> Dict[str, Any]:
        """从文件加载工具状态"""
        if os.path.exists(self.STATE_FILE):
            try:
                with open(self.STATE_FILE, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def _save_states(self):
        """将工具状态保存到文件"""
        try:
            with open(self.STATE_FILE, 'w', encoding='utf-8') as f:
                json.dump(self._states, f, indent=4, ensure_ascii=False)
        except Exception:
            pass

    def tool_exists(self, name: str) -> bool:
        """检查工具是否存在"""
        with self._bridge_lock:
            return name in self._tools or name in self._bridge_tools

    def is_tool_enabled(self, name: str, enabled_ids: List[str]) -> bool:
        """检查工具是否在允许列表中（认函数名）。"""
        meta = dict(self._visible_items()).get(name)
        if not meta:
            return False
        return meta["name"] in enabled_ids

    def can_call_tool(self, name, enabled_ids=None, disabled_ids=None,
                      require_visible=False):
        """检查工具当前是否可见、未禁用并允许执行。"""
        enabled = set(enabled_ids) if enabled_ids is not None else None
        disabled = {str(item).lower() for item in (disabled_ids or [])}
        with self._bridge_lock:
            meta = dict(self._visible_items()).get(name)
            if not meta or name in self.INTERNAL_TOOL_NAMES:
                return False
            tool_id = meta.get("name") or name
            if require_visible and not meta.get("show", True):
                return False
            if tool_id.lower() in disabled:
                return False
            return enabled is None or tool_id in enabled

    def get_tool_id(self, name: str) -> Optional[str]:
        """获取工具的ID（= 函数名，PascalCase）"""
        meta = dict(self._visible_items()).get(name)
        return meta["id"] if meta else None

    def register_tool(self, category="default", name_cn="", risk_level="low",
                      parallel_safe=True, parameter_constraints=None):
        """
        注册工具的装饰器。tool_id 自动取函数名（PascalCase），与内置工具风格统一。
        parameter_constraints 可补充参数的 enum/minimum/maximum；类型、默认值与必填项仍由签名生成。
        支持:
        @register_tool(category="Agent", name_cn="读取文件")
        @register_tool(category="Agent", risk_level="low")

        以及装饰类:
        @register_tool(category="Agent")
        class MyTool:
            def execute(self, ...): ...
        """
        constraints = copy.deepcopy(parameter_constraints)
        def decorator(obj):
            if inspect.isclass(obj):
                return self._register_class(
                    obj, category, name_cn, risk_level, parallel_safe, constraints
                )
            return self._register_func(
                obj, category, name_cn, risk_level, parallel_safe, constraints
            )
        return decorator

    def _register_class(self, clazz: type, category: str, name_cn: str,
                        risk_level: str, parallel_safe=True, parameter_constraints=None):
        try:
            instance = clazz()
        except Exception as e:
            raise ValueError(f"Failed to instantiate tool class {clazz.__name__}: {e}")

        func = None
        if hasattr(instance, 'execute') and callable(instance.execute):
            func = instance.execute
        elif callable(instance):
            func = instance.__call__
        else:
            raise ValueError(f"Class {clazz.__name__} must implement 'execute' method or be callable.")

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            return func(*args, **kwargs)

        wrapper.__name__ = clazz.__name__

        # 类用 property 提供动态 __doc__（如 Skills 实时列出当前启用技能）：
        # 注册绑的是 __call__ 的静态 docstring，动态内容会丢，这里留一个读取入口，
        # 由 _refresh_dynamic_docs 在每次出参前回填到 schema description。
        if isinstance(getattr(clazz, "__doc__", None), property):
            _instance = instance
            wrapper.__dynamic_doc__ = lambda: _instance.__doc__

        if not wrapper.__doc__:
            wrapper.__doc__ = inspect.getdoc(clazz)

        self._register_func(
            wrapper, category, name_cn, risk_level, parallel_safe, parameter_constraints
        )
        return clazz

    def _register_func(self, func: Callable, category: str, name_cn: str,
                       risk_level: str, parallel_safe=True, parameter_constraints=None):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            return func(*args, **kwargs)

        name = func.__name__
        if name in self._metadata:
            raise ValueError(f"工具已注册: {name}")

        schema = self._generate_schema(func, parameter_constraints)
        self._tools[name] = func
        self._parallel_safe[name] = bool(parallel_safe)
        self._schemas.append(schema)

        state = self._states.get(name, {"show": True})
        self._metadata[name] = {
            "id": name,
            "name": name,
            "name_cn": name_cn,
            "category": category,
            "risk_level": risk_level,
            "description": schema["function"]["description"],
            "show": state.get("show", True)
        }

        return wrapper

    def _visible_items(self):
        """合并内置 + 插件元数据，同名时插件优先（隐藏被替代的内置）。"""
        with self._bridge_lock:
            plugin_names = set(self._bridge_metadata.keys())
            items = [
                (n, m) for n, m in self._metadata.items()
                if n not in plugin_names and n not in self.INTERNAL_TOOL_NAMES
            ]
            items.extend(
                (n, m) for n, m in self._bridge_metadata.items()
                if n not in self.INTERNAL_TOOL_NAMES
            )
            return items

    def _find_schema(self, name: str) -> Optional[Dict[str, Any]]:
        """按函数名找 schema，插件优先（同名取插件版）。"""
        with self._bridge_lock:
            for s in self._bridge_schemas:
                if s.get("function", {}).get("name") == name:
                    return s
            for s in self._schemas:
                if s.get("function", {}).get("name") == name:
                    return s
        return None

    def _refresh_bridge_tools(self, force: bool = False):
        # 单独串行化刷新请求，避免旧响应覆盖新响应；目录锁不包住 HTTP，
        # 因此刷新期间的普通读取仍可继续使用上一份完整快照。
        acquired = self._bridge_refresh_lock.acquire(blocking=force)
        if not acquired:
            return
        try:
            with self._bridge_lock:
                if (not force and time.monotonic() - self._last_bridge_refresh
                        < self._bridge_refresh_interval):
                    return
            new_metas = self._bridge.refresh()
            with self._bridge_lock:
                # 短冷却，避免插件故障每次读取都等
                self._last_bridge_refresh = time.monotonic()
                if new_metas is None:
                    return
                self._remove_bridge_tools()
                for meta in new_metas:
                    if meta.get("tool_id") not in self.SKIP_TOOL_NAMES | self.INTERNAL_TOOL_NAMES:
                        try:
                            self._register_bridge_tool(meta)
                        except Exception as exc:
                            # 单个工具注册失败不影响其他
                            try:
                                import public
                                public.print_log("bridge tool register failed: %s" % exc)
                            except Exception:
                                pass
        finally:
            self._bridge_refresh_lock.release()

    def _remove_bridge_tools(self):
        self._bridge_tools = {}
        self._bridge_schemas = []
        self._bridge_metadata = {}

    def _register_bridge_tool(self, meta: Dict[str, Any]):
        name = meta.get("tool_id")  # PascalCase，直接当函数名（= tool_id，1:1）
        if name in self.INTERNAL_TOOL_NAMES:
            return
        description = meta.get("description") or "No description provided."
        schema = {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "strict": False,
                "parameters": meta.get("input_schema") or {"type": "object", "properties": {}},
            }
        }

        def bridge_func(**kwargs):
            return self._bridge.call_tool_id(name, kwargs)

        bridge_func.__name__ = name
        bridge_func.__doc__ = description
        state = self._states.get(name, {"show": True})
        self._bridge_tools[name] = bridge_func
        self._bridge_schemas.append(schema)
        self._bridge_metadata[name] = {
            "id": name,
            "name": name,
            "name_cn": meta.get("name", ""),
            "category": meta.get("category", ""),
            "risk_level": meta.get("risk_level", "low"),
            "description": description,
            "show": state.get("show", True),
            "source": "bt_mcp"
        }

    def set_tool_show_status(self, tool_id: str = None, show: bool = True, category: str = None) -> bool:
        """设置工具或分类下工具的显示状态（按函数名匹配）"""
        self._refresh_bridge_tools(force=True)
        found = False

        if category:
            for name, meta in self._visible_items():
                if meta.get("category") == category:
                    meta["show"] = show
                    self._states[meta["name"]] = {"show": show}
                    found = True
        elif tool_id:
            for name, meta in self._visible_items():
                if meta["name"] == tool_id:
                    meta["show"] = show
                    self._states[meta["name"]] = {"show": show}
                    found = True

        if found:
            self._save_states()
            return True
        return False

    def get_openai_tools(self, enabled_ids: List[str] = None, visible_only: bool = False) -> List[Dict[str, Any]]:
        """
        返回 OpenAI 格式的工具定义。

        Args:
            enabled_ids: 允许使用的工具ID列表。如果不传，则返回所有(兼容旧行为)。
            visible_only: 是否排除当前已隐藏工具，默认关闭以保留旧行为。
        """
        self._refresh_bridge_tools()
        self._refresh_dynamic_docs()

        with self._bridge_lock:
            visible = dict(self._visible_items())
            if enabled_ids is not None:
                visible = {name: meta for name, meta in visible.items() if meta["name"] in enabled_ids}
            if visible_only:
                visible = {
                    name: meta for name, meta in visible.items()
                    if meta.get("show", True)
                }
            # 合并 schema，同名取插件版（后查优先）
            by_name = {}
            for s in self._schemas:
                by_name[s["function"]["name"]] = s
            for s in self._bridge_schemas:
                by_name[s["function"]["name"]] = s

            return [by_name[name] for name in visible if name in by_name]

    def get_search_tools(self, enabled_ids: List[str] = None, disabled_ids: List[str] = None) -> List[Dict[str, Any]]:
        """返回已启用且可见的能力工具"""
        self._refresh_bridge_tools()
        self._refresh_dynamic_docs()

        enabled = set(enabled_ids) if enabled_ids is not None else None
        disabled = {str(item).lower() for item in (disabled_ids or [])}
        tools = []
        with self._bridge_lock:
            for name, meta in self._visible_items():
                tool_id = meta.get("name") or name
                if tool_id in BASE_TOOL_IDS or tool_id in self.INTERNAL_TOOL_NAMES or not meta.get("show", True):
                    continue
                if tool_id.lower() in disabled:
                    continue
                if enabled is not None and tool_id not in enabled:
                    continue
                schema = self._find_schema(name)
                function = schema.get("function", {}) if schema else {}
                parameters = function.get("parameters")
                if not isinstance(parameters, dict):
                    continue
                tools.append({
                    "tool_id": tool_id,
                    "name": meta.get("name_cn") or tool_id,
                    "description": function.get("description") or meta.get("description", ""),
                    "category": meta.get("category", ""),
                    "risk_level": meta.get("risk_level", "low"),
                    "input_schema": copy.deepcopy(parameters),
                    "source": meta.get("source", "builtin"),
                })
        return tools

    def coerce_args(self, name: str, args: dict) -> dict:
        """按工具 Schema 校验并转换参数。"""
        schema = self._find_schema(name)
        parameters = schema.get("function", {}).get("parameters") if schema else None
        return coerce_args(parameters, args)

    def _refresh_dynamic_docs(self):
        """刷新支持动态文档的工具的 schema description。"""
        for name, func in self._tools.items():
            provider = getattr(func, "__dynamic_doc__", None)
            doc = provider() if provider else inspect.getdoc(func)
            if doc and doc != "No description provided.":
                doc = _docstring_description(doc)
                for schema in self._schemas:
                    if schema["function"]["name"] == name:
                        if schema["function"]["description"] != doc:
                            schema["function"]["description"] = doc
                        break

    def get_all_tools_info(self) -> List[Dict[str, Any]]:
        """获取所有工具的详细信息列表 (用于前端展示)。对外 id 用函数名。"""
        self._refresh_bridge_tools(force=True)
        infos = []
        for name, meta in self._visible_items():
            # 托管工具由 Coding Harness 动态挂载，不作为用户可配置工具展示。
            if name in HARNESS_TOOLS:
                continue
            info = meta.copy()
            info["id"] = meta["name"]
            if info.get("name_cn"):
                info["name"] = info["name_cn"]
            infos.append(info)
        return infos

    def get_visible_tool_ids(self) -> List[str]:
        self._refresh_bridge_tools()
        return [
            meta["name"] for name, meta in self._visible_items()
            if name not in HARNESS_TOOLS and meta.get("show", True)
        ]

    def get_tools_by_risk(self, risk_level: str, visible_only: bool = True) -> List[str]:
        """返回指定风险等级的去重工具 ID（内置+插件同名取其一），按注册顺序。
        visible_only=True 时排除show=False的工具"""
        self._refresh_bridge_tools()
        with self._bridge_lock:
            return [
                name for name, meta in self._visible_items()
                if meta.get("risk_level") == risk_level
                   and (not visible_only or meta.get("show", True))
            ]

    def get_tool_func(self, name: str) -> Optional[Callable]:
        # 插件优先（同名时取插件版）
        with self._bridge_lock:
            return self._bridge_tools.get(name) or self._tools.get(name)

    def is_parallel_safe(self, name: str) -> bool:
        """返回 Harness 私有并发属性；未声明时默认并行。"""
        with self._bridge_lock:
            return bool(self._parallel_safe.get(name, True))

    def _generate_schema(self, func: Callable, parameter_constraints=None) -> Dict[str, Any]:
        """根据文档字符串和类型提示生成 OpenAI 函数 Schema"""
        target_func = func
        if not inspect.isfunction(func) and not inspect.ismethod(func):
            if hasattr(func, '__call__'):
                target_func = func.__call__

        sig = inspect.signature(target_func)
        raw_doc = inspect.getdoc(func)
        doc = _docstring_description(raw_doc)
        args_desc = _parse_docstring_args(inspect.getdoc(target_func))

        parameters = {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False
        }

        try:
            type_hints = get_type_hints(target_func)
        except Exception:
            type_hints = {}

        constraints = {} if parameter_constraints is None else parameter_constraints
        if not isinstance(constraints, dict):
            raise ValueError("parameter_constraints must be a dictionary")
        for name, rules in constraints.items():
            param = sig.parameters.get(name)
            if (param is None or name in ("self", "cls")
                    or param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
                    or not isinstance(rules, dict)):
                raise ValueError("Invalid tool parameter constraints: {}".format(name))
            if set(rules) - {"enum", "minimum", "maximum"}:
                raise ValueError("Unsupported tool parameter constraints: {}".format(name))

        for name, param in sig.parameters.items():
            if name == "self" or name == "cls":
                continue

            if param.kind == inspect.Parameter.VAR_POSITIONAL or param.kind == inspect.Parameter.VAR_KEYWORD:
                continue

            param_type = type_hints.get(name, str)
            param_info = self._python_type_to_json_schema(param_type)
            param_info.update(copy.deepcopy(constraints.get(name, {})))
            if name in args_desc:
                param_info["description"] = args_desc[name]

            parameters["properties"][name] = param_info
            # 无默认值 → required；有默认值且可 JSON 序列化 → 写入 default
            if param.default is inspect.Parameter.empty:
                parameters["required"].append(name)
            else:
                try:
                    json.dumps(param.default)
                except (TypeError, ValueError):
                    pass
                else:
                    param_info["default"] = param.default

        return {
            "type": "function",
            "function": {
                "name": func.__name__,
                "description": doc,
                "strict": False,
                "parameters": parameters
            }
        }

    def _python_type_to_json_schema(self, py_type) -> Dict[str, Any]:
        origin = getattr(py_type, "__origin__", None)
        args = getattr(py_type, "__args__", None)

        _union_origins = tuple(o for o in (Union, getattr(__import__('types'), 'UnionType', None)) if o is not None)
        if origin in _union_origins:
            non_none = [a for a in (args or ()) if a is not type(None)]
            if len(non_none) == 1:
                schema = self._python_type_to_json_schema(non_none[0])
                schema["type"] = [schema.get("type", "string"), "null"]
                return schema
            types = []
            for a in non_none:
                schema = self._python_type_to_json_schema(a)
                t = schema.get("type", "string")
                if isinstance(t, list):
                    types.extend(t)
                else:
                    types.append(t)
            if type(None) in args:
                types.append("null")
            return {"type": list(dict.fromkeys(types))}

        if py_type == int:
            return {"type": "integer"}
        elif py_type == float:
            return {"type": "number"}
        elif py_type == bool:
            return {"type": "boolean"}
        elif py_type == list or origin == list:
            result = {"type": "array"}
            if args and len(args) > 0:
                result["items"] = self._python_type_to_json_schema(args[0])
            else:
                result["items"] = {"type": "string"}
            return result
        elif py_type == dict or origin == dict:
            return {"type": "object", "properties": {}, "additionalProperties": False}
        else:
            return {"type": "string"}

# 全局注册实例
registry = ToolRegistry()

# 装饰器别名
def register_tool(category="default", name_cn="", risk_level="low",
                  parallel_safe=True, parameter_constraints=None):
    return registry.register_tool(
        category=category,
        name_cn=name_cn,
        risk_level=risk_level,
        parallel_safe=parallel_safe,
        parameter_constraints=parameter_constraints,
    )

# 导入所有工具以确保它们被注册
from . import agent_tools
from . import artifact
from . import panel_tools
from . import edit
from . import terminal
from . import task
from . import todo
from . import webfetch
from . import websearch
from . import webcheck
from . import skill
from . import read
from . import readonly_bash
