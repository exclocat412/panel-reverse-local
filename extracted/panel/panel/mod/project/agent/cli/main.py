# coding: utf-8
"""agent_aics 聊天 CLI。

用法
----
    # 新建会话并发送首条消息（自动生成 session_id）
    btpython -m mod.project.agent.cli new --message "读取 /www/wwwroot/x/index.html"

    # 不带 --message 进入交互式 REPL，逐条输入，空行退出
    btpython -m mod.project.agent.cli new

    # 继续已有会话（同一 session_id 自动重放历史，实现续聊）
    btpython -m mod.project.agent.cli continue --session cli_1787910347935 \
        --message "检查 http://wctest.pppcat.top:8878/"

    # Plan 模式须显式指定；不指定时为 Build
    btpython -m mod.project.agent.cli new --plan --message "修改测试目录中的配置"
    btpython -m mod.project.agent.cli continue --plan --session SESSION_ID \
        --message "调整刚才的方案"

    # 列出 aics_sessions 下已有会话及标题
    btpython -m mod.project.agent.cli list

    # 批准已有会话中当前待审批的 Plan，并继续实施
    btpython -m mod.project.agent.cli approve --session SESSION_ID

    # 全局参数
    --model qwen3.7-plus   # 模型名，缺省 deepseek-v4-flash
    --provider xxx         # 自定义 provider（custom_providers.json 中的模型），缺省 bt.cn 官方
    --verbose              # 额外打印 reasoning 思考内容
    --full-result          # 工具结果输出完整原文，不截断为首行 200 字

会话目录：CLI 复用面板的 aics_sessions，与首页 AI 助手共享会话。session_id 形如 cli_<毫秒时间戳>。
"""

import argparse
import json
import os
import sys
import time

from mod.project.agent.chat_client.alpha_runtime.config import (
    filter_coding_harness_tools,
    resolve_coding_harness_config,
)

DEFAULT_PROMPT_ID = "agent_aics"
DEFAULT_MODEL = "deepseek-v4-flash"
SESSIONS_SUBDIR = "aics_sessions"
DEFAULT_PANEL_PATH = "/www/server/panel"


def _ensure_env(panel_path=None):
    """把面板路径与 class 目录注入 sys.path，供 import public/comMod。"""
    panel = panel_path or os.environ.get("BT_PANEL") or DEFAULT_PANEL_PATH
    for item in (panel, os.path.join(panel, "class")):
        if item and item not in sys.path:
            sys.path.insert(0, item)


def _parse_list(value):
    """把字符串形式的 JSON 列表（或真 list）解析为字符串列表；失败返回 []。"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _new_com_mod(panel_path=None):
    """延迟创建 comMod.main 实例。"""
    _ensure_env(panel_path)
    from mod.project.agent.comMod import main as ComMod
    return ComMod()


def _merged_tools(get, template_config, com_mod):
    """确定传给模型的工具列表；请求显式传入 tools 时以请求为准。"""
    final_tools = list(_parse_list(get.get("tools")))
    if final_tools:
        return final_tools
    try:
        from mod.project.agent.chat_client.tools import registry
        return registry.get_visible_tool_ids()
    except Exception:
        return []


def _build_agent_config(get, com_mod=None):
    """复用 comMod 组装 agent_config，供 Agent 构造使用。"""
    if com_mod is None:
        com_mod = _new_com_mod()
    system_prompt, template_config = com_mod._load_template_config(
        DEFAULT_PROMPT_ID, "prompt")
    if not system_prompt:
        system_prompt = com_mod.config.get("system_prompt", "")
    model = get.get("model") or DEFAULT_MODEL
    provider = get.get("provider") or ""
    try:
        api_cfg = com_mod._resolve_api_config(provider, model)
    except ValueError as error:
        raise SystemExit("错误：%s" % error) from None
    model = api_cfg["model_name"]  # 透传最终生效的模型名
    is_bt = api_cfg.get("is_bt", False)
    is_official = (not provider) or provider == "BaoTa"
    vision_on = is_official and is_bt
    supports_vision = (
        com_mod._get_model_supports_vision(model) if vision_on else None
    )

    if is_bt:
        headers = com_mod.config.get("default_headers", {}).copy()
        appid = com_mod._get_priority_value(
            "appid", get, template_config, headers.get("appid", ""))
        if appid:
            headers["appid"] = appid
        custom = com_mod._merge_custom_headers(get, template_config)
        headers.update(custom)
    else:
        headers = {}

    sessions_dir = com_mod._get_priority_value(
        "sessions_dir", get, template_config, SESSIONS_SUBDIR)
    full_sessions_dir = os.path.join(com_mod.data_path, sessions_dir)

    final_tools = _merged_tools(get, template_config, com_mod)
    disabled_tools = _parse_list(template_config.get("disabled_tools"))
    if disabled_tools:
        disabled_set = {tool.lower() for tool in disabled_tools}
        final_tools = [
            tool for tool in final_tools if tool.lower() not in disabled_set
        ]
    if not is_bt:
        final_tools = [tool for tool in final_tools if tool.lower() != "websearch"]
    if any(tool.lower() == "bash" for tool in final_tools):
        final_tools = [
            tool for tool in final_tools if tool.lower() != "readonlybash"
        ]

    harness_config = resolve_coding_harness_config(
        com_mod.config.get("coding_harness"), "prompt", DEFAULT_PROMPT_ID)
    final_tools = filter_coding_harness_tools(final_tools, harness_config)

    max_iterations = com_mod._get_priority_value(
        "max_tool_iterations", get, template_config,
        com_mod.config.get("agent", {}).get("max_tool_iterations", 150))
    return {
        "api_key": api_cfg.get("api_key"),
        "base_url": api_cfg.get("base_url"),
        "model_name": model,
        "provider": provider,
        "small_model_name": "",
        "compactor_model": "qwen3.5-flash" if is_bt else model,
        "compactor_max_context_tokens": (
            com_mod._get_model_max_context_tokens("qwen3.5-flash")
            if is_bt else api_cfg.get("max_context_tokens", 131072)
        ),
        "default_headers": headers,
        "_agent_config": {
            "provider": provider,
            "base_url": api_cfg.get("base_url"),
            "default_headers": headers,
        },
        "max_tool_iterations": int(max_iterations),
        "tools": final_tools,
        "disabled_tools": disabled_tools,
        "system_prompt": system_prompt,
        "temperature": float(com_mod._get_priority_value(
            "temperature", get, template_config, 1.0)),
        "top_p": float(com_mod._get_priority_value(
            "top_p", get, template_config, 1.0)),
        "thinking": com_mod._thinking_level(get),
        "web_search": False,
        "max_context_tokens": api_cfg.get("max_context_tokens", 131072),
        "coding_harness": harness_config,
        "sessions_dir": full_sessions_dir,
        "use_external_kb": False,
        "skill_agent_id": None,
        "vision_on": vision_on,
        "supports_vision": supports_vision,
    }


def _compact(value, limit=200):
    """工具调用参数/结果截断为单行摘要，便于终端阅读。"""
    if isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(value)
    else:
        text = str(value)
    text = text.replace("\n", " ").strip()
    if len(text) > limit:
        return text[:limit] + "..."
    return text


def _consume_events(agent, user_input, verbose=False, full_result=False):
    """消费 Agent.chat 事件流并按类型打印（content/工具调用/结果/错误/完成）。"""
    pending_calls = {}

    def flush_calls():
        for tid in sorted(pending_calls):
            tool, args = pending_calls[tid]
            print("\n[调用] %s(%s)" % (tool, _compact(args)), flush=True)
        pending_calls.clear()

    for event in agent.chat(user_input):
        etype = event.get("type")
        if etype == "content":
            print(event.get("response", ""), end="", flush=True)
        elif etype == "reasoning":
            if verbose:
                print("\n[思考] %s" % event.get("response", ""), flush=True)
        elif etype == "tool_call":
            tid = event.get("id")
            if tid:
                pending_calls[tid] = (event.get("tool"), event.get("args") or "")
        elif etype == "tool_result":
            flush_calls()
            result = event.get("result", "")
            if full_result:
                print("\n[结果] %s:\n%s" % (
                    event.get("tool"), result), flush=True)
            else:
                if isinstance(result, str):
                    result = result.split("\n", 1)[0]
                print("\n[结果] %s: %s" % (
                    event.get("tool"), _compact(result)), flush=True)
        elif etype == "error":
            print("\n[错误] %s" % event.get("data", ""), flush=True)
        elif etype == "stop":
            flush_calls()
            usage = event.get("usage") or {}
            print("\n[完成] total_tokens=%s" % usage.get("total_tokens", 0),
                  flush=True)
        elif etype == "message_file":
            data = event.get("data") or {}
            print("\n[文件] %s (%s)" % (data.get("name"), data.get("size")),
                  flush=True)
    flush_calls()
    print(flush=True)


def _new_session_id():
    """生成唯一 session_id：cli_<毫秒时间戳>，与面板会话同目录共存。"""
    return "cli_%d" % int(time.time() * 1000)


def _consume_chat_stream(chunks, verbose=False, full_result=False):
    """打印 comMod.chat 的 SSE；Plan 与跨模式续聊共用真实聊天入口。"""
    buffer = ""
    pending_calls = {}
    for chunk in chunks:
        buffer += chunk
        while "\n\n" in buffer:
            frame, buffer = buffer.split("\n\n", 1)
            lines = frame.splitlines()
            event = next((line[7:] for line in lines
                          if line.startswith("event: ")), "")
            data = next((line[6:] for line in lines
                         if line.startswith("data: ")), "")
            if event == "message":
                print(data.replace("\\n", "\n"), end="", flush=True)
            elif event == "message_think" and verbose:
                print("\n[思考] %s" % data.replace("\\n", "\n"), flush=True)
            elif event == "tool_call":
                call = json.loads(data)
                if call.get("id"):
                    pending_calls[call["id"]] = (call.get("tool"), call.get("args"))
            elif event == "tool_result":
                result = json.loads(data)
                call = pending_calls.pop(result.get("id"), None)
                if call:
                    print("\n[调用] %s(%s)" % (call[0], _compact(call[1])), flush=True)
                value = result.get("result", "")
                if full_result:
                    print("\n[结果] %s:\n%s" % (result.get("tool"), value), flush=True)
                else:
                    if isinstance(value, str):
                        value = value.split("\n", 1)[0]
                    print("\n[结果] %s: %s" % (
                        result.get("tool"), _compact(value)), flush=True)
            elif event == "message_file":
                file_data = json.loads(data)
                print("\n[文件] %s (%s)" % (
                    file_data.get("name"), file_data.get("size")), flush=True)
            elif event == "interaction":
                card = json.loads(data)
                print("\n[待审批] %s" % card.get("id", ""), flush=True)
            elif event == "usage":
                usage = json.loads(data).get("usage") or {}
                print("\n[用量] total_tokens=%s" % usage.get("total_tokens", 0),
                      flush=True)
            elif event == "error":
                try:
                    data = json.loads(data).get("msg", data)
                except ValueError:
                    pass
                raise RuntimeError(data)
            elif event == "message_end":
                for tool, args in pending_calls.values():
                    print("\n[调用] %s(%s)" % (tool, _compact(args)), flush=True)
                pending_calls.clear()
                print("\n[完成]", flush=True)


def _session_list(com_mod=None):
    """列出 aics_sessions 下会话目录与 meta.json 标题。"""
    if com_mod is None:
        com_mod = _new_com_mod()
    root = os.path.join(com_mod.data_path, SESSIONS_SUBDIR)
    if not os.path.isdir(root):
        return []
    from mod.project.agent.chat_client.memory import SessionMeta
    items = []
    for name in sorted(os.listdir(root)):
        meta = os.path.join(root, name, "meta.json")
        title = SessionMeta(meta).read().get("ai_title") or ""
        items.append({"session_id": name, "title": title})
    return items


def _approve_plan(com_mod, session_id, model="", provider="",
                  verbose=False, full_result=False):
    """读取当前待审批卡片，并复用 chat 的审批与续跑流程。"""
    from mod.project.agent.chat_client.plan_mode import PlanMode
    from mod.project.agent.chat_client.memory import SessionMeta

    session_dir = PlanMode.checked_session_dir(
        com_mod.data_path, SESSIONS_SUBDIR, session_id)
    meta_file = os.path.join(session_dir, "meta.json")
    meta = SessionMeta(meta_file).read_required()
    pending = meta.get("pending_plan_interaction")
    if (meta.get("plan_mode") is not True
            or not isinstance(pending, dict)
            or pending.get("kind") != "confirm"
            or pending.get("name") != "plan_exit"
            or not pending.get("id")):
        raise ValueError("该会话没有待批准的 Plan")

    request = {
        "interaction_action": "approve",
        "session_id": session_id,
        "sessions_dir": SESSIONS_SUBDIR,
        "interaction_id": pending["id"],
        "prompt_id": DEFAULT_PROMPT_ID,
        "model": model or meta.get("model_name") or DEFAULT_MODEL,
        "provider": provider or meta.get("provider", ""),
    }
    print("批准 Plan：会话 %s，审批卡 %s" % (
        session_id, pending["id"]), flush=True)
    _consume_chat_stream(com_mod.chat(request), verbose, full_result)


def _run_repl(com_mod, session_id, verbose, model=None, provider=None,
              full_result=False, plan=False):
    """交互式逐条输入；空行退出（EOF/Ctrl+C 同样退出）。"""
    print("会话 %s 已就绪，输入消息，空行退出。" % session_id)
    while True:
        try:
            line = input(">>> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not line:
            break
        _run_once(com_mod, session_id, line, verbose, model=model,
                  provider=provider, full_result=full_result, plan=plan)


def _session_meta(com_mod, session_id):
    """读会话 meta.json；不存在返回空 dict。"""
    from mod.project.agent.chat_client.plan_mode import PlanMode
    from mod.project.agent.chat_client.memory import SessionMeta

    session_dir = PlanMode.checked_session_dir(
        com_mod.data_path, SESSIONS_SUBDIR, session_id)
    meta_file = os.path.join(session_dir, "meta.json")
    if not os.path.isfile(meta_file):
        return {}
    return SessionMeta(meta_file).read_required()


def _run_once(com_mod, session_id, message, verbose, model=None,
              provider=None, full_result=False, plan=False):
    """消费一轮事件；Plan 和跨模式续聊走 comMod.chat。"""
    meta = _session_meta(com_mod, session_id)
    if not provider or not model:
        provider = provider or meta.get("provider", "")
        model = model or meta.get("model_name", "")
    if plan or meta.get("plan_mode") is True or meta.get("plan_context_seen") is True:
        request = {
            "message": message,
            "session_id": session_id,
            "sessions_dir": SESSIONS_SUBDIR,
            "prompt_id": DEFAULT_PROMPT_ID,
            "model": model or DEFAULT_MODEL,
            "provider": provider or "",
            "plan_mode": plan,
        }
        _consume_chat_stream(com_mod.chat(request), verbose, full_result)
        return
    from mod.project.agent.chat_client.agent import Agent
    from mod.project.agent.chat_client.plan_mode import PlanMode

    agent_config = _build_agent_config(
        {"message": message, "model": model or DEFAULT_MODEL,
         "provider": provider or ""},
        com_mod=com_mod)
    agent = Agent(session_id=session_id, config=agent_config)
    try:
        PlanMode(agent.memory.session_dir).begin_message(False, False, agent.memory)
        _consume_events(agent, message, verbose=verbose,
                        full_result=full_result)
    finally:
        agent.close()


def main(argv=None):
    """CLI 入口。

    子命令：
        new       新建会话（生成 cli_<ms> session_id）；带 --message 跑一轮，不带则进入 REPL
        continue  继续已有会话（--session 必填）；带 --message 跑一轮，不带则进入 REPL
        list      列出 aics_sessions 下会话与标题
        approve   批准已有会话当前待审批的 Plan，并继续实施
    全局参数：
        --model       模型名，缺省 deepseek-v4-flash
        --provider    自定义 provider，缺省 bt.cn 官方
        --verbose     同时打印 reasoning 思考内容
        --full-result 工具结果输出完整原文，不截断为首行 200 字
    """
    parser = argparse.ArgumentParser(
        prog="agent-cli", description="agent_aics 聊天 CLI")
    parser.add_argument("--model", default="", help="模型名，缺省用模板")
    parser.add_argument("--provider", default="", help="provider，缺省 bt.cn")
    parser.add_argument("--verbose", action="store_true",
                        help="同时打印 reasoning 等调试信息")
    parser.add_argument("--full-result", action="store_true",
                        help="工具结果输出完整原文，不截断为首行 200 字")
    sub = parser.add_subparsers(dest="command")

    p_new = sub.add_parser("new", help="新建会话")
    p_new.add_argument("-m", "--message", default="", help="首条消息")
    p_new.add_argument("--plan", action="store_true", help="使用 Plan 模式；默认 Build")

    p_cont = sub.add_parser("continue", help="继续已有会话")
    p_cont.add_argument("-s", "--session", required=True, help="会话 ID")
    p_cont.add_argument("-m", "--message", default="", help="本条消息")
    p_cont.add_argument("--plan", action="store_true", help="使用 Plan 模式；默认 Build")

    sub.add_parser("list", help="列出会话")

    p_approve = sub.add_parser("approve", help="批准待审批的 Plan 并继续实施")
    p_approve.add_argument("-s", "--session", required=True, help="会话 ID")

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return

    com_mod = _new_com_mod()

    if args.command == "list":
        for item in _session_list(com_mod):
            print("%s\t%s" % (item["session_id"], item["title"]))
        return

    if args.command == "approve":
        try:
            _approve_plan(com_mod, args.session, args.model, args.provider,
                          args.verbose, args.full_result)
        except (OSError, ValueError, RuntimeError) as error:
            parser.exit(1, "审批失败：%s\n" % error)
        return

    if args.command == "new":
        session_id = _new_session_id()
        message = args.message
        print("新会话 %s" % session_id)
    else:  # continue
        session_id = args.session
        message = args.message

    try:
        if not message:
            _run_repl(com_mod, session_id, args.verbose, model=args.model,
                      provider=args.provider, full_result=args.full_result,
                      plan=args.plan)
        else:
            _run_once(com_mod, session_id, message, args.verbose,
                      model=args.model, provider=args.provider,
                      full_result=args.full_result, plan=args.plan)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, "聊天失败：%s\n" % error)


if __name__ == "__main__":
    main()
