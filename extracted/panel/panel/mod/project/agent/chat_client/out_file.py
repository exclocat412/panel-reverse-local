# coding: utf-8
"""管理一个顶层 Agent 轮的文件产物交付。"""

from contextvars import ContextVar
import os
import re
import threading
import time
import uuid


class _ArtifactTurn:
    """主 Agent 与可写子 Agent 共享的单轮产物交付状态。"""

    def __init__(self, delivery_dir):
        self.delivery_dir = delivery_dir
        # 交付名 -> 字节数；同名覆盖即天然去重
        self.delivered = {}
        self.lock = threading.Lock()


class OutputFile:
    """把模型写好的文件发布成用户可预览、下载的产物。"""

    DEFAULT_DIR = "/www/server/panel/data/agent/output"
    STAGING_NAME = "staging"
    DELIVERY_NAME = "files"
    DELIVERY_RETENTION_SECONDS = 30 * 24 * 60 * 60
    MAINTENANCE_INTERVAL_SECONDS = 60 * 60
    # 产物是文本交付物，发布时整份读入内存；上限同时约束 HTML 内联资源
    MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
    _current_artifact_turn = ContextVar(
        "bt_agent_artifact_turn", default=None
    )
    _maintenance_lock = threading.Lock()
    _last_maintenance = 0.0

    def __init__(self, output_dir=None):
        configured = output_dir.strip() if isinstance(output_dir, str) else ""
        self._root_dir = os.path.realpath(os.path.abspath(
            configured or self.DEFAULT_DIR
        ))
        self._staging_dir = os.path.join(self._root_dir, self.STAGING_NAME)
        self._delivery_dir = os.path.join(
            self._root_dir, self.DELIVERY_NAME
        )
        self._turn = None
        self.ensure()

    def ensure(self):
        """确保工作目录与交付目录是根目录内的真实目录。"""
        return (
            self._ensure_managed_dir(self._staging_dir)
            and self._ensure_managed_dir(self._delivery_dir)
        )

    def _ensure_managed_dir(self, path):
        try:
            if os.path.lexists(path):
                if os.path.islink(path) or not os.path.isdir(path):
                    return False
            else:
                os.makedirs(path, exist_ok=True)
            expected = os.path.abspath(path)
            resolved = os.path.realpath(expected)
            return (
                not os.path.islink(path)
                and os.path.isdir(path)
                and resolved == expected
                and resolved != self._root_dir
                and self._inside(self._root_dir, resolved)
            )
        except (OSError, TypeError, ValueError):
            return False

    def begin(self):
        """为一个顶层用户轮建立交付状态。"""
        if not self.ensure():
            self._turn = None
            return None
        self.maintain()
        self._turn = _ArtifactTurn(self._delivery_dir)
        return self._turn

    def attach(self, turn):
        """让子 Agent 挂到父轮的交付状态。"""
        if not isinstance(turn, _ArtifactTurn) or not self.ensure():
            return False
        self._turn = turn
        return True

    def bind(self):
        """把本轮交付状态绑定到当前工具执行上下文。"""
        return self._current_artifact_turn.set(self._turn)

    @classmethod
    def reset(cls, token):
        try:
            cls._current_artifact_turn.reset(token)
        except (LookupError, RuntimeError, ValueError):
            pass

    @classmethod
    def deliver(cls, file_path):
        """读取模型写好的源文件，快照到交付目录并登记为待发产物。"""
        turn = cls._current_artifact_turn.get()
        if turn is None:
            raise ValueError("当前无法创建可预览产物，请继续正常回复，不要尝试猜测内部位置。")
        file_name = file_path
        if isinstance(file_name, str):
            file_name = re.split(r"[/\\]", file_name)[-1]
        cls._validate_file_name(file_name)
        if not os.path.isfile(file_path):
            raise ValueError("要交付的文件不存在或不是普通文件：{}".format(file_path))
        size = os.path.getsize(file_path)
        if size > cls.MAX_ARTIFACT_BYTES:
            raise ValueError(
                "产物不能超过 {0}MB，当前 {1} 字节。".format(
                    cls.MAX_ARTIFACT_BYTES // (1024 * 1024), size)
            )
        with open(file_path, "rb") as handle:
            raw = handle.read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("产物只支持 UTF-8 文本文件。")

        final_path = cls._safe_delivery_target(turn.delivery_dir, file_name)
        with turn.lock:
            cls._write_text_file(final_path, text)
            delivered_size = os.path.getsize(final_path)
            turn.delivered[file_name] = delivered_size
        return file_name, delivered_size

    @staticmethod
    def _write_text_file(path, content):
        """原子写入：同目录临时文件落盘后再替换，避免半截产物。"""
        directory = os.path.dirname(path)
        temp_path = os.path.join(
            directory, ".artifact-{}.tmp".format(uuid.uuid4().hex)
        )
        try:
            with open(temp_path, "x", encoding="utf-8") as file_obj:
                file_obj.write(content)
                file_obj.flush()
                os.fsync(file_obj.fileno())
            os.replace(temp_path, path)
        finally:
            OutputFile._remove_path(temp_path)

    @classmethod
    def _validate_file_name(cls, file_name):
        if not isinstance(file_name, str):
            raise ValueError("产物 file_path 必须是文件名字符串，例如：报告.md。")
        if not file_name:
            raise ValueError("产物文件名不能为空，例如可填写：报告.md。")
        if file_name != file_name.strip():
            raise ValueError("产物文件名首尾不能包含空白字符，请修正文件名后重试。")
        if file_name in (".", ".."):
            raise ValueError("产物 file_path 必须是具体文件名，不能使用 . 或 ..。")
        if ("/" in file_name or "\\" in file_name
                or re.match(r"^[A-Za-z]:", file_name)):
            raise ValueError(
                "产物 file_path 只接受单个文件名，例如：报告.md；"
                "不能包含目录、斜杠或盘符。"
            )
        if any(not char.isprintable() for char in file_name):
            raise ValueError("产物文件名不能包含控制字符或不可见格式字符。")
        try:
            if len(file_name.encode("utf-8")) > 255:
                raise ValueError("产物文件名不能超过 255 个 UTF-8 字节，请缩短后重试。")
        except UnicodeError:
            raise ValueError("产物文件名必须是有效的 UTF-8 文本。")

    def collect(self):
        """取本轮待发产物事件；同名只保留一条。"""
        turn = self._turn
        if not isinstance(turn, _ArtifactTurn):
            return []
        with turn.lock:
            items = sorted(turn.delivered.items())
            turn.delivered = {}
        return [
            {"type": "message_file", "data": {"name": name, "size": size}}
            for name, size in items
        ]

    @staticmethod
    def persist(memory, message_id, events, include_path=False):
        """把文件块挂到 assistant 消息；仅会话 Plan 文件保留服务端路径。"""
        message = None
        fallback = False
        changed = False
        had_content = False
        original_content = None
        saved = False
        try:
            blocks = []
            block_names = set()
            for event in events:
                if (not isinstance(event, dict)
                        or event.get("type") != "message_file"
                        or not isinstance(event.get("data"), dict)):
                    continue
                data = event["data"]
                name, size = data.get("name"), data.get("size")
                if (not isinstance(name, str) or not name
                        or not isinstance(size, int) or isinstance(size, bool)
                        or size < 0 or name in block_names):
                    continue
                block_names.add(name)
                block_data = {"name": name, "size": size}
                if (include_path and isinstance(data.get("path"), str)
                        and data["path"]):
                    block_data["path"] = data["path"]
                blocks.append({"type": "message_file", "data": block_data})
            if not blocks:
                return True

            message = next((item for item in reversed(memory.history)
                            if item.get("role") == "assistant"
                            and item.get("id") == message_id), None)
            if message is None:
                fallback = True
                message = {
                    "id": message_id,
                    "role": "assistant",
                    "content": blocks,
                    "timestamp": time.time(),
                }
                memory.history.append(message)
            else:
                had_content = "content" in message
                original_content = message.get("content")
                content = original_content if had_content else ""
                if isinstance(content, str):
                    content = ([{"type": "text", "text": content}]
                               if content else [])
                elif isinstance(content, list):
                    content = list(content)
                else:
                    content = []
                existing = {
                    item.get("data", {}).get("name")
                    for item in content
                    if (isinstance(item, dict)
                        and item.get("type") == "message_file"
                        and isinstance(item.get("data"), dict))
                }
                content.extend(
                    block for block in blocks
                    if block["data"].get("name") not in existing
                )
                message["content"] = content
            changed = True
            saved = bool(memory.save_session())
        except Exception:
            saved = False

        if not saved and changed:
            if fallback:
                for index in range(len(memory.history) - 1, -1, -1):
                    if memory.history[index] is message:
                        del memory.history[index]
                        break
            elif had_content:
                message["content"] = original_content
            else:
                message.pop("content", None)
        return saved

    def maintain(self):
        """节流清理工作目录与交付目录中超过 30 天的产物文件。"""
        cls = type(self)
        now = time.time()
        with cls._maintenance_lock:
            if (now - cls._last_maintenance
                    < self.MAINTENANCE_INTERVAL_SECONDS):
                return
            if not self.ensure():
                return
            cls._last_maintenance = now
            self._remove_expired_files(self._staging_dir, now)
            self._remove_expired_files(self._delivery_dir, now)

    def _remove_expired_files(self, directory, now):
        """清理目录下的过期普通文件；符号链接一律删除。"""
        try:
            names = os.listdir(directory)
        except OSError:
            return
        for name in names:
            path = os.path.join(directory, name)
            try:
                if os.path.islink(path):
                    self._remove_path(path)
                    continue
                if (os.path.isfile(path)
                        and now - os.path.getmtime(path)
                        > self.DELIVERY_RETENTION_SECONDS):
                    self._remove_path(path)
            except OSError:
                continue

    @staticmethod
    def _safe_delivery_target(delivery_dir, name):
        expected_root = os.path.abspath(delivery_dir)
        resolved_root = os.path.realpath(expected_root)
        if (resolved_root != expected_root or os.path.islink(expected_root)
                or not os.path.isdir(expected_root)):
            raise ValueError("产物交付目录不可用。")
        target = os.path.abspath(os.path.join(expected_root, name))
        if (os.path.dirname(target) != expected_root
                or not OutputFile._inside(resolved_root, target)
                or os.path.islink(target)):
            raise ValueError("该产物名在交付目录中不可用，请更换文件名后重试。")
        return target

    @staticmethod
    def _remove_path(path):
        try:
            if (os.path.lexists(path)
                    and (os.path.islink(path) or not os.path.isdir(path))):
                os.unlink(path)
        except (OSError, TypeError, ValueError):
            pass

    @staticmethod
    def _inside(root, path):
        try:
            resolved_root = os.path.realpath(os.path.abspath(root))
            resolved_path = os.path.realpath(os.path.abspath(path))
            return os.path.commonpath((resolved_root, resolved_path)) == resolved_root
        except (OSError, TypeError, ValueError):
            return False
