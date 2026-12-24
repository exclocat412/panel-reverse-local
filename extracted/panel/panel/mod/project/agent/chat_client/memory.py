import datetime
import fcntl
import json
import os
import platform
import threading
import time
import uuid
from contextlib import contextmanager
from typing import List, Dict, Any, Union

from mod.project.agent.chat_client.out_file import OutputFile
from mod.project.agent.chat_client.utils.token_utils import estimate_message_tokens


def compact_summary_id(messages):
    """取已落盘的压缩摘要修订 id; 没有则返回 None"""
    if not isinstance(messages, list):
        return None
    for message in messages:
        if isinstance(message, dict) and message.get("is_compact_summary"):
            value = message.get("id")
            return str(value) if value else None
    return None


def build_env_meta_message(model_name=None):
    """构造环境信息消息（role=user、ismeta）；每次调用取当前日期与面板版本。

    首轮注入与压缩后重建共用，保证环境信息始终是当前值。
    """
    try:
        import public
    except ImportError:  # 测试机无面板 public 模块
        public = None
    getter = getattr(public, "version", None)
    panel_version = getter() if callable(getter) else "unknown"

    staging_dir = os.path.join(
        OutputFile.DEFAULT_DIR, OutputFile.STAGING_NAME)

    text = (
        f"<system-reminder>\n"
        f"以下是当前系统环境信息，请在执行任务时参考：\n"
        f"- 操作系统: {platform.platform()}\n"
        f"- 系统日期: {datetime.date.today().strftime('%Y-%m-%d')}\n"
        f"- 当前模型: {model_name or 'unknown'}\n"
        f"- 面板版本: {panel_version}\n"
        f"- 产物工作目录: {staging_dir}\n"
        f"</system-reminder>"
    )
    return {
        "id": str(uuid.uuid4()),
        "role": "user",
        "timestamp": time.time(),
        "content": [{"type": "text", "text": text, "ismeta": True}],
        "ismeta": True,
    }


_meta_locks = {}
_meta_locks_guard = threading.Lock()


@contextmanager
def meta_file_lock(meta_file_path):
    """串行化同一 meta 的读改写；Linux 面板进程间也使用文件锁。"""
    key = os.path.abspath(meta_file_path)
    with _meta_locks_guard:
        lock = _meta_locks.setdefault(key, threading.RLock())
    with lock:
        parent = os.path.dirname(key)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(key + ".lock", "a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def repair_meta(meta_file_path, defaults=None, estimated_tokens=0, updates=None,
                expected_compact_id=None):
    with meta_file_lock(meta_file_path):
        return _repair_meta_unlocked(
            meta_file_path, defaults, estimated_tokens, updates, expected_compact_id
        )


def update_meta_fields(meta_file_path, change, defaults=None):
    """在一个 meta 事务内验证当前状态并提交字段更新。"""
    with meta_file_lock(meta_file_path):
        meta, persisted = _repair_meta_unlocked(meta_file_path, defaults=defaults)
        if not persisted:
            raise OSError("会话状态保存失败")
        updates = change(dict(meta))
        if not updates:
            return meta
        updated, persisted = _repair_meta_unlocked(meta_file_path, updates=updates)
        if not persisted:
            raise OSError("会话状态保存失败")
        return updated


def _repair_meta_unlocked(meta_file_path, defaults=None, estimated_tokens=0, updates=None,
                          expected_compact_id=None):
    """读取并规范化 meta 文件, 原子修复后落盘; 不抛异常"""
    defaults = defaults if isinstance(defaults, dict) else {}
    updates = updates if isinstance(updates, dict) else {}
    changed = False

    try:
        with open(meta_file_path, 'r', encoding='utf-8') as f:
            meta = json.load(f)
        if not isinstance(meta, dict):
            meta = {}
            changed = True
    except Exception:
        meta = {}
        changed = True

    for key, value in defaults.items():
        if key not in meta or meta[key] is None:
            meta[key] = value
            changed = True

    def token_value(value):
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value >= 0 else None
        if isinstance(value, float):
            return int(value) if value >= 0 and value.is_integer() else None
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
        return None

    has_token_updates = any(
        token_value(updates.get(key)) is not None
        for key in ("total_tokens", "input_tokens", "output_tokens")
    )

    if updates:
        for key, value in updates.items():
            if meta.get(key) != value:
                meta[key] = value
                changed = True

    if (expected_compact_id is not None
            and meta.get("compact_summary_id") != expected_compact_id):
        meta["compact_summary_id"] = expected_compact_id
        if not has_token_updates:
            meta["total_tokens"] = estimated_tokens
            meta["input_tokens"] = estimated_tokens
            meta["output_tokens"] = 0
        changed = True

    estimated = token_value(estimated_tokens) or 0
    total = token_value(meta.get("total_tokens"))
    input_tokens = token_value(meta.get("input_tokens"))
    output_tokens = token_value(meta.get("output_tokens"))

    if total is None:
        total = ((input_tokens or 0) + (output_tokens or 0)
                 if input_tokens is not None or output_tokens is not None else estimated)
    if output_tokens is None:
        output_tokens = max(0, total - input_tokens) if input_tokens is not None else 0
    if input_tokens is None:
        input_tokens = max(0, total - output_tokens)
    total = max(total, input_tokens + output_tokens)

    normalized_tokens = {
        "total_tokens": total,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
    for key, value in normalized_tokens.items():
        if meta.get(key) != value or isinstance(meta.get(key), bool):
            meta[key] = value
            changed = True

    created_at = meta.get("created_at")
    if isinstance(created_at, bool) or not isinstance(created_at, (int, float)) or created_at <= 0:
        meta["created_at"] = time.time()
        changed = True

    persisted = not changed
    if changed:
        parent_dir = os.path.dirname(meta_file_path)
        try:
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
        except Exception:
            pass

        for attempt in range(3):
            temp_path = meta_file_path + "." + uuid.uuid4().hex + ".tmp"
            try:
                with open(temp_path, 'w', encoding='utf-8') as f:
                    json.dump(meta, f, ensure_ascii=False, indent=2)
                os.replace(temp_path, meta_file_path)
                persisted = True
                break
            except Exception:
                try:
                    if os.path.exists(temp_path):
                        os.remove(temp_path)
                except OSError:
                    pass
                if attempt < 2:
                    time.sleep(0.02 * (attempt + 1))

    return meta, persisted


class SessionMeta:
    """会话 meta 的字段更新与一致性快照入口。"""

    def __init__(self, path):
        self.path = path

    def read_required(self):
        with open(self.path, 'r', encoding='utf-8') as handle:
            meta = json.load(handle)
        if not isinstance(meta, dict):
            raise ValueError("会话元数据格式错误")
        return meta

    def read(self):
        """只读快照；运行中的会话也可调用，不触发自愈写盘。"""
        try:
            return self.read_required()
        except (OSError, ValueError):
            return {}

    def repair(self, defaults=None, estimated_tokens=0, updates=None,
               expected_compact_id=None):
        return repair_meta(
            self.path, defaults=defaults, estimated_tokens=estimated_tokens,
            updates=updates, expected_compact_id=expected_compact_id,
        )

    def update(self, change, defaults=None):
        return update_meta_fields(self.path, change, defaults=defaults)

    def set_title(self, title, only_if_empty=False):
        return self.update(
            lambda meta: ({'ai_title': title}
                          if not only_if_empty or not meta.get('ai_title') else {})
        )

    @contextmanager
    def history_read_guard(self):
        """空闲时保护历史与 meta 的联合修复；忙碌时只读。"""
        with open(self.path + '.run.lock', 'a+b') as run_lock:
            try:
                fcntl.flock(run_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                can_repair = True
            except BlockingIOError:
                can_repair = False
            yield can_repair

    def history_snapshot(self, history, session_id, can_repair):
        if can_repair:
            return self.repair(
                defaults={'session_id': session_id},
                estimated_tokens=estimate_message_tokens(history),
                expected_compact_id=compact_summary_id(history),
            )[0]
        return self.read()

    def load_history_snapshot(self, session_file, session_id, normalize_message):
        """读取历史和对应 meta；运行中不根据旧历史写回任何文件。"""
        with self.history_read_guard() as can_repair:
            with open(session_file, 'r', encoding='utf-8') as handle:
                history = json.load(handle)
            if isinstance(history, list):
                normalized = [message for message in
                              (normalize_message(message) for message in history)
                              if message is not None]
                if len(normalized) != len(history):
                    history = normalized
                    if can_repair:
                        temp_file = session_file + '.' + uuid.uuid4().hex + '.tmp'
                        try:
                            with open(temp_file, 'w', encoding='utf-8') as handle:
                                json.dump(history, handle, ensure_ascii=False, indent=2)
                            os.replace(temp_file, session_file)
                        except Exception:
                            pass
                        finally:
                            try:
                                if os.path.exists(temp_file):
                                    os.remove(temp_file)
                            except OSError:
                                pass
            return history, self.history_snapshot(history, session_id, can_repair)

    @staticmethod
    def token_value(meta, key):
        try:
            return max(0, int(meta.get(key, 0)))
        except (TypeError, ValueError):
            return 0


class MemoryManager:
    def __init__(self, session_id: str, sessions_dir: str = "sessions", sliding_window_size: int = 10, skill_agent_id: str = None, model_name: str = None, provider: str = None):
        self.session_id = session_id
        self.sliding_window_size = sliding_window_size
        self.skill_agent_id = skill_agent_id
        self.model_name = model_name
        self.provider = provider or ""

        self.session_dir = os.path.join(sessions_dir, session_id)
        self.file_path = os.path.join(self.session_dir, "sessions.json")
        self.meta_file_path = os.path.join(self.session_dir, "meta.json")
        self.meta = SessionMeta(self.meta_file_path)
        self.history: List[Dict[str, Any]] = []
        self._ensure_sessions_dir()
        self.load_session()
        self._load_or_create_meta()

    def _ensure_sessions_dir(self):
        if not os.path.exists(self.session_dir):
            os.makedirs(self.session_dir)

    def _load_or_create_meta(self):
        defaults = {
            "session_id": self.session_id,
            "skill_agent_id": self.skill_agent_id,
            "model_name": self.model_name,
            "provider": self.provider,
        }
        updates = ({"model_name": self.model_name, "provider": self.provider}
                   if self.model_name else None)
        self.meta.repair(
            defaults=defaults,
            estimated_tokens=estimate_message_tokens(self.history),
            updates=updates,
            expected_compact_id=compact_summary_id(self.history),
        )

    def update_meta_tokens(self, total_tokens: int, input_tokens: int, output_tokens: int):
        try:
            _, persisted = self.meta.repair(
                defaults={
                    "session_id": self.session_id,
                    "skill_agent_id": self.skill_agent_id,
                    "model_name": self.model_name,
                    "provider": self.provider,
                },
                estimated_tokens=estimate_message_tokens(self.history),
                updates={
                    "total_tokens": total_tokens,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "updated_at": time.time(),
                },
                expected_compact_id=compact_summary_id(self.history),
            )
            return persisted
        except Exception:
            return False

    def get_meta_values(self, keys, default=None):
        """一次读取多个字段，避免初始化 Agent 时重复抢同一把锁。"""
        try:
            meta, _ = self.meta.repair(
                defaults={"session_id": self.session_id},
                estimated_tokens=estimate_message_tokens(self.history),
                expected_compact_id=compact_summary_id(self.history),
            )
            return {key: meta.get(key, default) for key in keys}
        except Exception:
            return {key: default for key in keys}

    def get_meta_value(self, key: str, default=None):
        """从 meta.json 读取指定字段"""
        return self.get_meta_values((key,), default)[key]

    @staticmethod
    def normalize_message(msg: Any) -> Union[Dict[str, Any], None]:
        """规范化单条消息结构，自愈历史数据中的结构性问题。

        返回规范化后的消息 dict；结构不可修复（非 dict / role 非法）返回 None 表示丢弃。
        修复项：
        - content 缺失或类型非法 → 补空字符串
        - reasoning_content 非 str（None/list/dict 等脏数据）→ 删除该键
        - tool_calls 非 list → 删除该键
        - tool 消息缺 tool_call_id → 用消息 id 兜底
        """
        if not isinstance(msg, dict):
            return None
        role = msg.get("role")
        if role not in ("user", "assistant", "tool", "system"):
            return None
        content = msg.get("content")
        # 类型非法（dict/int 等）与缺失同等对待：置空，避免垃圾 repr 被模型吃下
        if not isinstance(content, (str, list)):
            msg["content"] = ""
        if "reasoning_content" in msg and not isinstance(msg.get("reasoning_content"), str):
            msg.pop("reasoning_content", None)
        tcs = msg.get("tool_calls")
        if tcs is not None and not isinstance(tcs, list):
            msg.pop("tool_calls", None)
        if role == "tool" and not msg.get("tool_call_id"):
            msg["tool_call_id"] = msg.get("id", "")
        # thinking 协议：带 tool_calls 的 assistant 轮必须回传 reasoning_content，
        # 缺失时补空串占位，防止网关 400
        if (role == "assistant" and isinstance(tcs, list) and tcs
                and "reasoning_content" not in msg):
            msg["reasoning_content"] = ""
        return msg

    def load_session(self):
        if os.path.exists(self.file_path):
            try:
                with open(self.file_path, 'r', encoding='utf-8') as f:
                    history = json.load(f)
                if not isinstance(history, list):
                    history = []
                normalized = []
                for msg in history:
                    m = self.normalize_message(msg)
                    if m is not None:
                        normalized.append(m)
                self.history = normalized
                # 有结构性问题被修复时落盘，避免脏数据持续存在
                if len(normalized) != len(history):
                    self.save_session()
            except Exception:
                self.history = []
        else:
            self.history = []

    def save_session(self):
        """原子保存当前历史，返回是否写入成功。"""
        for attempt in range(3):
            tmp = self.file_path + "." + uuid.uuid4().hex + ".tmp"
            try:
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(self.history, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.file_path)
                return True
            except Exception:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                if attempt < 2:
                    time.sleep(0.02 * (attempt + 1))
        return False

    def add_message(self, role: str, content: Union[str, List[Dict[str, Any]]], id: str = None, **kwargs):
        if content is None:
            content = ""
        # 防脏数据落盘后污染后续加载
        if "reasoning_content" in kwargs and not isinstance(kwargs.get("reasoning_content"), str):
            kwargs.pop("reasoning_content", None)
        msg = {
            "id": id if id else str(uuid.uuid4()),
            "role": role,
            "content": content,
            "timestamp": time.time(),
            **kwargs
        }
        self.history.append(msg)
        self.save_session()
        return msg

    def _split_into_rounds(self) -> List[List[Dict[str, Any]]]:
        """
        将历史消息分割为对话轮次。
        一轮对话定义为：从一个 'user' 消息开始，包含随后的所有 'assistant'/'tool' 消息，
        直到遇到下一个 'user' 消息或历史结束。
        """
        rounds = []
        current_round = []
        
        for msg in self.history:
            # 过滤掉 reasoning_content
            clean_msg = msg.copy()
            # if "reasoning_content" in clean_msg:
                # del clean_msg["reasoning_content"]

            # 消息级 ismeta 的系统注入消息（环境/摘要/运行上下文）不算"用户提问"，不开启新轮。
            if clean_msg['role'] == 'user' and not clean_msg.get('ismeta'):
                if current_round:
                    rounds.append(current_round)
                current_round = [clean_msg]
            else:
                # 兼容性：如果历史记录不是以 user 开头（罕见），也归入当前轮次（或创建新轮次）
                if not current_round and not rounds:
                    # 孤立的非 user 消息，作为第一轮
                    current_round = [clean_msg]
                else:
                    current_round.append(clean_msg)
        
        if current_round:
            rounds.append(current_round)
        
        return rounds
    
    def get_sliding_window(self) -> List[Dict[str, Any]]:
        """
        返回最后 N 轮对话中的所有消息。
        配置项 SLIDING_WINDOW_SIZE 现在表示轮次数，而非单条消息数。
        当 sliding_window_size <= 0 时，返回全部轮次（不截断）。
        """
        rounds = self._split_into_rounds()
        
        if self.sliding_window_size <= 0:
            last_n_rounds = rounds
        else:
            last_n_rounds = rounds[-self.sliding_window_size:]
        
        # 展平为消息列表
        window_messages = []
        for r in last_n_rounds:
            window_messages.extend(r)
        
        return window_messages

    def get_full_history(self) -> List[Dict[str, Any]]:
        return self.history

    def get_total_rounds(self) -> int:
        return len(self._split_into_rounds())

    def get_message_rounds(self) -> int:
        """
        获取当前对话轮数
        Returns:
            int: 对话轮次数量
        """
        return len(self._split_into_rounds())

    def estimate_total_tokens(self) -> int:
        """
        估算当前消息总 token 数
        使用启发式算法：统计所有文本和工具调用的字符数，乘以 0.3 系数
        适用于 qwen 模型的近似估算
        Returns:
            int: 估算的 token 总数
        """
        return estimate_message_tokens(self.history)

    def compact_messages(self, summary_msg: Dict, env_meta: Dict = None) -> bool:
        """
        执行消息压缩，将全部历史替换为摘要消息；env_meta 非空时置于摘要之前，
        维持「系统提示词 + 环境 + 压缩摘要」的顺序。
        参数:
            summary_msg: 压缩摘要消息字典，role为user，包含历史摘要
            env_meta: 重建的环境信息消息
        """
        old_history = self.history
        self.history = ([env_meta] if env_meta else []) + [summary_msg]
        if self.save_session():
            return True
        self.history = old_history
        return False

    def check_auto_compact(self, max_context_tokens: int, threshold_ratio: float = 0.75) -> bool:
        """
        检查是否需要自动压缩（预留方法，当前不启用）
        Args:
            max_context_tokens: 最大上下文token数
            threshold_ratio: 触发压缩的阈值比例（已使用token / 最大token）
        Returns:
            bool: 是否需要压缩
        Note: 此方法当前仅作为预留入口，自动压缩功能未启用
        """
        # 自动压缩功能当前未启用，此方法仅作为预留代码位置
        # TODO: 实现自动压缩检查逻辑
        # 1. 估算当前token使用量: estimated = self.estimate_total_tokens()
        # 2. 计算使用比例: ratio = estimated / max_context_tokens
        # 3. 如果 ratio >= threshold_ratio，返回 True
        # 4. 考虑电路断路器：连续失败次数超过上限则暂停自动压缩
        return False
