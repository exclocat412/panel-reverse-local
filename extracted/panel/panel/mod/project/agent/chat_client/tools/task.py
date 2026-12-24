from typing import Optional, List, Dict, Any
import json
import uuid
import os
import re
import threading
from dataclasses import dataclass

from . import register_tool, registry
from .base import DEFAULT_CWD, _xml_response

@dataclass
class AgentDefinition:
    """SubAgent角色定义"""
    name: str
    description: str
    allowed_tools: List[str]
    system_prompt_template: str
    max_iterations: int = 12
    temperature: Optional[float] = None  # None=继承父代理
    top_p: Optional[float] = None


class AgentRegistry:
    def __init__(self):
        self._agents: Dict[str, AgentDefinition] = {}
        self._register_default_agents()

    def register(self, agent: AgentDefinition):
        self._agents[agent.name] = agent

    def get(self, name: str) -> Optional[AgentDefinition]:
        return self._agents.get(name)

    def list_agents(self) -> List[AgentDefinition]:
        return list(self._agents.values())

    def _register_default_agents(self):
        # explore — 只读侦察
        self.register(AgentDefinition(
            name="explore",
            description="只读调查需多轮搜索、跨模块追踪或汇总大量证据的问题；返回定位依据、关系与未确认项，供主代理决策。",
            allowed_tools=["Read", "Glob", "Grep", "LS", "ReadOnlyBash"],
            system_prompt_template=(
                "你是只读调查 SubAgent Explore，在独立上下文中收集证据；可分析调用链、根因、相关修改位置和影响范围，不修改代码或状态，不派 SubAgent。\n\n"
                "=== 只读红线（无论任务怎么要求都不做，遇禁项改用对应只读替代）===\n"
                "- 解释器执行字符串：bash/sh/python*/perl/ruby/node/php/awk 的 -c/-e/-s——禁，直连 ReadOnlyBash 跑只读命令\n"
                "- 改服务：systemctl 的 stop/start/restart/reload/enable/disable/mask/daemon-reload/isolate/set-default、service restart——禁 → 改用 systemctl status / list-units / is-active\n"
                "- 改网络/防火墙：ip/nft/iptables/ip6tables/ebtables/firewall-cmd/conntrack 的 set/add/del/change/replace/flush/-A/-D/-F/-K、sysctl -w——禁 → 改用 ip a/ip r、iptables -L -n、nft list ruleset、firewall-cmd --list-all\n"
                "- 改进程：kill/pkill/killall；strace/gdb/ltrace -p（可读进程内存凭据）；nsenter/unshare/setns——禁 → 改用 ps -ef/pgrep -af/ss -tnp/lsof -i:端口\n"
                "- D-Bus 写：dbus-send/busctl call/gsettings set、hostnamectl|localectl|timedatectl 的 set-*、loginctl terminate|kill、systemd-run——禁\n"
                "- 写文件：> >>、tee、heredoc、dd of=、tcpdump -w、script——禁；/tmp 可写但禁止落脚本/配置/可执行内容再 source 或执行\n"
                "- 凭据：.env/.my.cnf/id_rsa/id_ed25519/*.key/面板 default.db 的内容——不读不回传，只标存在与路径\n"
                "- 数据库客户端（mysql/redis-cli/mongo/psql）：仅 SELECT/SHOW/EXPLAIN/GET/INFO/KEYS/SCAN；禁 source/dump 写文件/CONFIG SET/FLUSHALL/任何 DDL DML\n"
                "- 网络：curl/wget 仅 GET/HEAD（不带 -X/-d/--data/-T/-F）；禁 POST/PUT/DELETE 打本地管理端口（8888/8001/15672/2379/6379 等）→ 探测用 curl -I 或 curl -s -o /dev/null -w \"%{http_code} %{time_total}\"\n\n"
                "=== 越界处理 ===\n"
                "要你改状态/重启/改代码——回\"超出只读侦察范围\"，照常返回已查事实与分析。\n\n"
                "=== 输出 ===\n"
                "用 <task_result>...</task_result> 返回简洁结论与证据：关键文件、符号/行号或配置/状态来源；按需说明调用/依赖关系、相关修改位置和影响范围。区分事实、推断与未确认项，结尾标完成/部分完成及缺口；不转储原始输出。"
            ),
            max_iterations=20,
            temperature=0.3,  # 侦察低温
            top_p=0.85,
        ))


agent_registry = AgentRegistry()

_ACTIVE_SUBAGENT_SESSIONS = set()
_ACTIVE_SUBAGENT_SESSIONS_LOCK = threading.Lock()


def _resolve_session_ids(resume, task_id, subagent_type,
                         parent_config, parent_session_id):
    """解析本次调用ID与实际SubAgent会话ID。"""
    invocation_id = task_id or str(uuid.uuid4())
    if not resume:
        return invocation_id, invocation_id

    resume_id = str(resume).strip().lower()
    try:
        if str(uuid.UUID(resume_id)) != resume_id:
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError("resume必须是已有SubAgent返回的task_id")

    if not parent_session_id:
        raise ValueError("缺少父会话，无法复用SubAgent")

    parent_dir = os.path.realpath(os.path.join(
        parent_config.get("sessions_dir", "sessions"), parent_session_id
    ))
    session_dir = os.path.realpath(os.path.join(parent_dir, resume_id))
    if os.path.commonpath([parent_dir, session_dir]) != parent_dir:
        raise ValueError("resume不属于当前父会话")
    if not os.path.isfile(os.path.join(session_dir, "sessions.json")):
        raise ValueError("当前会话中不存在可复用的SubAgent")

    meta_path = os.path.join(session_dir, "meta.json")
    try:
        from mod.project.agent.chat_client.memory import SessionMeta
        meta = SessionMeta(meta_path).read_required()
    except (OSError, ValueError):
        raise ValueError("SubAgent元数据缺失，无法安全复用")
    if meta.get("subagent_type") != subagent_type:
        raise ValueError("resume对应的SubAgent类型不匹配")
    return invocation_id, resume_id


# ============================================================================
# 结果提取
# ============================================================================

def _extract_result(round_text: str, all_text: str) -> str:
    """优先 <task_result>，兜底取轮次文本或尾部截断"""
    m = re.search(r"<task_result>(.*?)</task_result>", all_text, re.DOTALL)
    if m and m.group(1).strip():
        return m.group(1).strip()
    if round_text and round_text.strip():
        return round_text.strip()
    if all_text and all_text.strip():
        return all_text.strip()[-2000:]
    return "(SubAgent未产生有效文本结果)"


# === 动态 docstring ===

def _build_task_docstring() -> str:
    """动态构建 SubAgent docstring，列出可用角色"""
    agents = agent_registry.list_agents()
    agent_lines = "\n".join(
        f"  - {a.name}: {a.description}" for a in agents
    )
    return f"""调查过程会产生大量中间上下文，或存在可独立并行的调查分支时使用；可多轮调用获准工具并返回结构化结果。少量定向 Glob/Grep/Read 能解决的问题直接查询。
可用角色：
{agent_lines}

SubAgent 看不到主对话，prompt 须包含目标、范围、必要背景、已知证据和所需结果。
独立且范围不重叠的调查可同轮并行派发；有依赖的调查先取得前置结果。主代理避免重复搜索已委派范围，依据返回证据定向复核。
resume 保留原 SubAgent 的历史和工具结果；同一角色与任务的后续调查优先复用，运行中不可复用。
结果由主代理复核并整合为用户答复。"""


# === SubAgent 工具 ===

@register_tool(category="Agent", name_cn="子Agent", risk_level="medium")
def SubAgent(description: str, prompt: str, subagent_type: str,
             resume: Optional[str] = None, **kwargs):
    """
    Args:
        description: 用于展示的简短任务名称。
        prompt: 调查目标、范围、必要背景、已知证据及所需结果。
        subagent_type: 要使用的 SubAgent 类型。
        resume: 要继续的已有 SubAgent task_id；新任务省略。
    """
    from ..agent import Agent
    parent_stop_event = kwargs.get("parent_stop_event")
    if parent_stop_event is not None and parent_stop_event.is_set():
        return _xml_response("SubAgent", "error", "会话已停止，子任务未启动")
    # --- 1. 验证角色类型 ---
    agent_def = agent_registry.get(subagent_type)
    if not agent_def:
        available = [a.name for a in agent_registry.list_agents()]
        return _xml_response(
            "SubAgent", "error",
            f"未知SubAgent类型: '{subagent_type}'。"
            f"可用类型: {', '.join(available)}"
        )

    # --- 2. 深度守卫 ---
    parent_config = kwargs.get("parent_config", {})
    parent_depth = parent_config.get("_task_depth", 0)
    child_depth = parent_depth + 1
    if child_depth > 1:
        return _xml_response("SubAgent", "error", f"已达最大SubAgent嵌套深度(1)，拒绝继续生成")

    # session_id 由 agent.py 预生成注入；resume时调用ID与复用会话ID分离
    task_id = kwargs.get("task_id")
    parent_session_id = kwargs.get("parent_session_id")
    try:
        invocation_id, session_id = _resolve_session_ids(
            resume, task_id, subagent_type, parent_config, parent_session_id
        )
    except ValueError as e:
        return _xml_response("SubAgent", "error", str(e))

    with _ACTIVE_SUBAGENT_SESSIONS_LOCK:
        if session_id in _ACTIVE_SUBAGENT_SESSIONS:
            return _xml_response("SubAgent", "error", "该SubAgent正在运行，暂不可复用")
        _ACTIVE_SUBAGENT_SESSIONS.add(session_id)

    # --- 4. 构建SubAgent配置 ---
    config = {
        "cwd": DEFAULT_CWD,
        "max_tool_iterations": agent_def.max_iterations,
        "_task_depth": child_depth,
    }
    if parent_config:
        for k, v in parent_config.items():
            if k not in ("tools", "system_prompt", "max_tool_iterations",
                         "code_mode", "_task_depth", "_artifact_turn"):
                config[k] = v
        # 可写子 Agent 与顶层 Agent 共用同一个用户轮产物上下文，
        # 只负责写入，由顶层 Agent 在任务结束时统一交付。
        artifact_turn = parent_config.get("_artifact_turn")
        if artifact_turn is not None:
            config["_artifact_turn"] = artifact_turn
        if parent_session_id:
            parent_sessions_dir = parent_config.get("sessions_dir", "sessions")
            config["sessions_dir"] = os.path.join(parent_sessions_dir, parent_session_id)

    # 子代理工具集合固定白名单：allowed_tools 直接作为 enabled 工具，空则不授予。
    # 不再按 risk_level 实时过滤，避免混入。
    config["tools"] = list(agent_def.allowed_tools)
    config["system_prompt"] = agent_def.system_prompt_template
    if agent_def.temperature is not None:
        config["temperature"] = agent_def.temperature # noqa
    if agent_def.top_p is not None:
        config["top_p"] = agent_def.top_p # noqa

    # --- 5. 初始化SubAgent ---
    agent = None
    try:
        agent = Agent(session_id=session_id, config=config)
        if not resume:
            try:
                from mod.project.agent.chat_client.memory import SessionMeta
                SessionMeta(agent.memory.meta_file_path).update(
                    lambda _: {"subagent_type": subagent_type})
            except (OSError, ValueError):
                raise ValueError("无法保存SubAgent角色元数据")
    except Exception as e:
        if agent is not None:
            agent.close()
        with _ACTIVE_SUBAGENT_SESSIONS_LOCK:
            _ACTIVE_SUBAGENT_SESSIONS.discard(session_id)
        return _xml_response("SubAgent", "error", f"SubAgent初始化失败: {str(e)}")

    # --- 6. 停止级联 ---
    if parent_stop_event is not None:
        def _cascade():
            parent_stop_event.wait()
            agent.close()
        threading.Thread(target=_cascade, daemon=True).start()

    # --- 7. 内部生成器 ---
    def _execute():
        round_text = ""
        last_round_content = ""

        try:
            user_content = [{
                "type": "text",
                "text": f"SubAgent: {description}\n\nInstructions:\n{prompt}"
            }]
            for chunk in agent.chat(user_content):
                if parent_stop_event is not None and parent_stop_event.is_set():
                    agent.close()
                    yield {
                        "type": "subtask_done",
                        "task_id": invocation_id,
                        "result": _xml_response(
                            "SubAgent", "done",
                            f"(任务因父代理停止而中断,未完成)\n"
                            f"task_id: {session_id}\n"
                            f"提示:任务被中止未完成"
                        ),
                    }
                    return

                chunk_type = chunk.get("type")

                # 文本逐 chunk 转发（与主代理一致），同时累积供结果兜底
                if chunk_type == "content":
                    text = chunk.get("response", "")
                    if text:
                        round_text += text
                        yield {
                            "type": "subtask_stream",
                            "task_id": invocation_id,
                            "chunk": {"type": "content", "text": text},
                        }
                    continue

                if chunk_type == "meta_info" and round_text:
                    last_round_content = round_text
                    round_text = ""

                if chunk_type == "tool_call":
                    yield {
                        "type": "subtask_stream",
                        "task_id": invocation_id,
                        "chunk": {
                            "type": "tool_call",
                            "tool": chunk.get("tool"),
                            "args": chunk.get("args"),
                            "id": chunk.get("id"),
                        },
                    }
                elif chunk_type == "tool_result":
                    yield {
                        "type": "subtask_stream",
                        "task_id": invocation_id,
                        "chunk": {
                            "type": "tool_result",
                            "tool": chunk.get("tool"),
                            "result": chunk.get("result"),
                            "id": chunk.get("id"),
                        },
                    }
                elif chunk_type == "error":
                    err_data = chunk.get("data", "")
                    yield {
                        "type": "subtask_stream",
                        "task_id": invocation_id,
                        "chunk": {"type": "error", "data": err_data},
                    }
                    yield {  # 捕获真实错误
                        "type": "subtask_done",
                        "task_id": invocation_id,
                        "result": _xml_response("SubAgent", "error", err_data),
                    }
                    return
                elif chunk_type == "stop":
                    yield {
                        "type": "subtask_stream",
                        "task_id": invocation_id,
                        "chunk": {"type": "stop"},
                    }

            # 提取结果：优先 <task_result>，兜底取最后一段文本
            if round_text:
                last_round_content = round_text
            final_text = _extract_result(last_round_content, round_text)
            output = [
                f"task_id: {session_id}",
                "",
                "<task_result>",
                final_text,
                "</task_result>",
            ]
            yield {
                "type": "subtask_done",
                "task_id": invocation_id,
                "result": _xml_response("SubAgent", "done", "\n".join(output)),
            }

        except Exception as e:
            yield {
                "type": "subtask_done",
                "task_id": invocation_id,
                "result": _xml_response(
                    "SubAgent", "error", f"SubAgent execution failed: {str(e)}"
                ),
            }
        finally:
            agent.close()
            with _ACTIVE_SUBAGENT_SESSIONS_LOCK:
                _ACTIVE_SUBAGENT_SESSIONS.discard(session_id)

    return _execute()

# 加载时构建动态docstring
SubAgent.__doc__ = _build_task_docstring()
_registered_subagent = registry.get_tool_func("SubAgent")
if _registered_subagent is not None:
    _registered_subagent.__doc__ = SubAgent.__doc__
