# coding: utf-8
# -------------------------------------------------------------------
# 流管理器 - 管理 Agent 后台运行和 SSE 事件分发
# -------------------------------------------------------------------
import copy
import queue
import threading
import time
from typing import Dict, List, Any, Optional


class _PendingEvent:
    """队列中可被同一工具调用的新快照原位替换的事件。"""

    __slots__ = ("key", "event")

    def __init__(self, key, event):
        self.key = key
        self.event = event


try:
    import gevent.monkey as _gevent_monkey
    _original_queue = _gevent_monkey.get_original("queue", "Queue")
except Exception:
    _original_queue = None
if _original_queue is not None and _original_queue is not queue.Queue:
    _QueueBase = _original_queue
else:
    _QueueBase = queue.Queue


class _SubscriberQueue(_QueueBase):
    """普通事件保持 FIFO；尚未消费的同一 tool_call 只保留最新版。"""

    def __init__(self, maxsize=0):
        super().__init__(maxsize=maxsize)
        self._pending = {}

    def put_latest_nowait(self, event, key):
        """加入可替换事件；已有同 key 待消费事件时原位更新。"""
        with self.not_full:
            pending = self._pending.get(key)
            if pending is not None:
                pending.event = event
                return
            if self.maxsize > 0 and self._qsize() >= self.maxsize:
                raise queue.Full
            pending = _PendingEvent(key, event)
            self._put(pending)
            self._pending[key] = pending
            self.unfinished_tasks += 1
            self.not_empty.notify()

    def _get(self):
        item = super()._get()
        if not isinstance(item, _PendingEvent):
            return item
        if self._pending.get(item.key) is item:
            del self._pending[item.key]
        return item.event


class SessionStream:
    """单个会话的流状态"""

    # 单次发布对全部 subscriber 共享该反压预算，避免慢连接数量线性放大
    # Agent 的停顿时间。真正停止读取的连接会在预算耗尽后被摘除。
    SUBSCRIBER_BACKPRESSURE_TIMEOUT = 0.05
    # content/reasoning resume 快照总预算（UTF-8 字节）
    _SNAPSHOT_CAP_BYTES = 512 * 1024

    def __init__(self, session_key: str):
        self.session_key = session_key
        self.status = "running"  # "running"：运行中 | "completed"：已完成 | "error"：出错 | "stopped"：已停止

        # content_blocks 快照（实时更新，全部是未持久化的数据）
        self.content_blocks: List[Dict] = []
        # 快照总预算占用（UTF-8 字节）
        self._snapshot_text_bytes = 0
        # 运行实例
        self.agent: Any = None
        self.thread: Optional[threading.Thread] = None
        self._manager = None
        self._stop_event = threading.Event()  # 停止信号

        # subscriber 分发（tool_call 待发送快照按调用 ID 合并）
        self.subscribers: List[queue.Queue] = []
        self._subscribers_lock = threading.Lock()
        # 串行化 chunk / 终态通知的分发顺序；实际 queue.put 在 _state_lock
        # 之外执行，慢 subscriber 不会阻塞快照读取或 Resume 注册。
        self._dispatch_lock = threading.Lock()
        # 发布事件与“订阅 + 快照”必须共享同一个顺序边界：锁释放前的
        # chunk 一定进入快照，锁释放后的 chunk 一定进入 subscriber queue。
        self._state_lock = threading.RLock()

        # 生命周期
        self.created_at: float = time.time()
        self.last_activity: float = time.time()

        # 轻量运行指标，使用独立锁，避免观测动作扩大状态临界区。
        self._metrics_lock = threading.Lock()
        self._published_events = 0
        self._published_chars = 0
        self._queue_high_watermark = 0
        self._slow_subscribers_removed = 0
        self._last_publish_at: Optional[float] = None

    @property
    def is_stopped(self) -> bool:
        """检查是否已请求停止"""
        return self._stop_event.is_set()

    def request_stop(self):
        """请求停止 Agent（设置停止标志并关闭 Agent 连接）"""
        with self._state_lock:
            if self.status != "running":
                return False
            self._stop_event.set()
            self.status = "stopped"
        # 关闭 Agent 连接，使流式请求中断
        if self.agent:
            try:
                self.agent.close()
            except Exception:
                pass
        return True

    def update_blocks(self, chunk: Dict):
        """根据 Agent yield 的 chunk 类型维护 content_blocks 列表

        content_blocks 保存当前正在生成的、尚未持久化的内容块。
        清空时机：
        1. persisted 事件：_process_tool_calls 完成后，assistant/tool 消息已持久化
        2. stop 事件：afterloop 完成后，最终 assistant 消息已持久化

        订阅在线时：content_blocks 正常被 SSE 推送给 subscriber
        订阅不在线时：content_blocks 保留未持久化的内容，供 resume 时回放
                     stop 时清空（因为已持久化，不需要再保留）
        """
        with self._state_lock:
            self._update_blocks_locked(chunk)

    def _update_blocks_locked(self, chunk: Dict):
        """更新快照；调用方必须持有 ``_state_lock``。"""
        chunk_type = chunk.get("type")
        self.last_activity = time.time()

        if chunk_type == "reasoning":
            # 思考块：累积到当前 think block（快照封顶，在线流式不受影响）
            if (not self.content_blocks or
                    self.content_blocks[-1]["type"] != "reasoning"):
                self.content_blocks.append({
                    "type": "reasoning",
                    "response": ""
                })
            self._append_snapshot(
                self.content_blocks[-1], chunk.get("response", ""))

        elif chunk_type == "content":
            # 内容块：累积到当前 message block（快照封顶，在线流式不受影响）
            if (not self.content_blocks or
                    self.content_blocks[-1]["type"] != "content"):
                self.content_blocks.append({
                    "type": "content",
                    "response": ""
                })
            self._append_snapshot(
                self.content_blocks[-1], chunk.get("response", ""))

        elif chunk_type == "tool_call":
            # 快照只留同一调用最新版，防 Write 大参数平方级放大
            block = {
                "type": "tool_call",
                "tool": chunk.get("tool"),
                "args": chunk.get("args", ""),
                "id": chunk.get("id")
            }
            # 注入的 task_id,透传进快照供 resume 回放配对
            if chunk.get("task_id"):
                block["task_id"] = chunk["task_id"]
            replaced = False
            call_id = block.get("id")
            if call_id is not None:
                for index in range(len(self.content_blocks) - 1, -1, -1):
                    current = self.content_blocks[index]
                    if (current.get("type") == "tool_call"
                            and current.get("id") == call_id):
                        self.content_blocks[index] = block
                        replaced = True
                        break
            if not replaced:
                self.content_blocks.append(block)

        elif chunk_type == "tool_result":
            # 工具结果块
            self.content_blocks.append({
                "type": "tool_result",
                "id": chunk.get("id"),
                "result": chunk.get("result", "")
            })

        elif chunk_type == "interaction":
            self.content_blocks.append(dict(chunk))

        elif chunk_type == "subtask_stream":
            # id=call_id 供 resume 回放配对 tool_call(与在线实时一致),task_id 标识子会话
            inner = chunk.get("chunk")
            task_id = chunk.get("task_id")
            block = {
                "type": "subtask_stream",
                "id": chunk.get("id"),
                "task_id": task_id,
                "chunk": inner,
            }
            if isinstance(inner, dict) and inner.get("type") == "content":
                # 连续同一子会话的正文合并进同一块，避免逐 chunk 转发放大快照
                tail = self.content_blocks[-1] if self.content_blocks else None
                tail_inner = tail.get("chunk") if isinstance(tail, dict) else None
                if (not isinstance(tail_inner, dict)
                        or tail.get("type") != "subtask_stream"
                        or tail.get("task_id") != task_id
                        or tail_inner.get("type") != "content"):
                    # 新块同样受总预算约束：先落空文本，再按预算追加
                    block["chunk"] = dict(inner, text="")
                    self.content_blocks.append(block)
                    tail_inner = block["chunk"]
                self._append_snapshot(
                    tail_inner, inner.get("text", ""), key="text")
                return
            if (isinstance(inner, dict) and inner.get("type") == "tool_call"
                    and inner.get("id")):
                # 子代理工具卡按 (task_id, call_id) 原位替换，只留最新累计参数
                for index in range(len(self.content_blocks) - 1, -1, -1):
                    current = self.content_blocks[index]
                    current_inner = current.get("chunk")
                    if (current.get("type") == "subtask_stream"
                            and current.get("task_id") == task_id
                            and isinstance(current_inner, dict)
                            and current_inner.get("type") == "tool_call"
                            and current_inner.get("id") == inner["id"]):
                        self.content_blocks[index] = block
                        return
            self.content_blocks.append(block)

        elif chunk_type == "persisted":
            # _process_tool_calls 完成，assistant 和 tool 消息已持久化到 sessions.json
            # 清空 content_blocks，避免 resume 时重复推送已持久化的内容
            self.content_blocks = []
            self._snapshot_text_bytes = 0

        elif chunk_type == "compressing":
            # 自动压缩提示事件，不产生 visible block，仅透传给在线 subscriber
            pass

        elif chunk_type == "stop":
            # agent.chat() 的 stop 事件，在 afterloop 持久化完成之后触发
            # 此时所有内容已写入 memory，可以安全清空 content_blocks
            self.content_blocks = []
            self._snapshot_text_bytes = 0

        elif chunk_type == "error":
            # 错误信息作为 block 记录
            self.content_blocks.append({
                "type": "error",
                "data": chunk.get("data", "")
            })

    def _append_snapshot(self, block, text, key="response"):
        """追加流式文本到快照块；content/reasoning/子代理正文保留量受总预算约束，
        超出的计入 truncated。在线流式不受影响（publish 原样转发）。"""
        if not text:
            return
        text_bytes = len(text.encode("utf-8"))
        room = self._SNAPSHOT_CAP_BYTES - self._snapshot_text_bytes
        if room <= 0:
            block["truncated"] = block.get("truncated", 0) + text_bytes
            return
        # 按 UTF-8 字节预算；按字符切片，避免截断半个字符。
        take = 0
        used = 0
        for ch in text:
            cb = len(ch.encode("utf-8"))
            if used + cb > room:
                break
            used += cb
            take += 1
        if take:
            block[key] = block.get(key, "") + text[:take]
            self._snapshot_text_bytes += used
        overflow = text_bytes - used
        if overflow > 0:
            block["truncated"] = block.get("truncated", 0) + overflow

    def publish(self, chunk: Dict, event: str):
        """原子更新快照并发布对应 SSE 事件。"""
        with self._dispatch_lock:
            with self._state_lock:
                self._update_blocks_locked(chunk)
                subscribers = self._subscriber_snapshot_locked()
            if event is not None:
                self._record_publish(chunk)
                replace_key = None
                chunk_type = chunk.get("type")
                if chunk_type == "tool_call" and chunk.get("id"):
                    replace_key = ("tool_call", chunk["id"])
                elif chunk_type == "subtask_stream":
                    # 子代理工具卡同样按调用 ID 合并待发送版本
                    inner = chunk.get("chunk")
                    if (isinstance(inner, dict)
                            and inner.get("type") == "tool_call"
                            and inner.get("id")):
                        replace_key = ("subtask_tool_call",
                                       chunk.get("task_id"), inner["id"])
                self._dispatch_to_subscribers(subscribers, event, replace_key=replace_key)

    def notify_subscribers(self, event: str):
        """推送 SSE 事件给所有在线 subscriber。"""
        with self._dispatch_lock:
            with self._state_lock:
                subscribers = self._subscriber_snapshot_locked()
            if event is not None:
                self._record_publish()
            self._dispatch_to_subscribers(subscribers, event)

    def _subscriber_snapshot_locked(self):
        """复制订阅者；调用方必须持有 ``_state_lock``。"""
        with self._subscribers_lock:
            return tuple(self.subscribers)

    @staticmethod
    def _put_subscriber_event(q, event, replace_key=None,
                              block=False, timeout=None):
        if (replace_key is not None and not block
                and hasattr(q, "put_latest_nowait")):
            q.put_latest_nowait(event, replace_key)
            return
        if block:
            q.put(event, timeout=timeout)
        else:
            q.put_nowait(event)

    def _dispatch_to_subscribers(self, subscribers, event, replace_key=None):
        """在状态锁外分发；所有慢订阅者共享一次总等待预算。"""
        deadline = time.monotonic() + self.SUBSCRIBER_BACKPRESSURE_TIMEOUT
        dead_subs = []
        high_watermark = 0
        for q in subscribers:
            try:
                self._put_subscriber_event(q, event, replace_key=replace_key)
            except queue.Full:
                remaining = max(0.0, deadline - time.monotonic())
                if remaining <= 0:
                    dead_subs.append(q)
                    continue
                try:
                    # 瞬时突发允许在本次发布的剩余总预算内等待 consumer。
                    self._put_subscriber_event(
                        q, event, replace_key=replace_key,
                        block=True, timeout=remaining)
                except queue.Full:
                    dead_subs.append(q)
                    continue
            try:
                high_watermark = max(high_watermark, q.qsize())
            except (AttributeError, NotImplementedError):
                pass

        removed = 0
        if dead_subs:
            with self._subscribers_lock:
                for q in dead_subs:
                    if q not in self.subscribers:
                        continue
                    self.subscribers.remove(q)
                    removed += 1
                    # 被摘除的 consumer 仍持有 queue；腾出一个位置并写入
                    # 结束信号，避免其排空旧事件后继续每 30 秒空等。
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(None)
                    except queue.Full:
                        pass

        if high_watermark or removed:
            with self._metrics_lock:
                self._queue_high_watermark = max(self._queue_high_watermark, high_watermark)
                self._slow_subscribers_removed += removed

    def _record_publish(self, chunk=None):
        visible_chars = 0
        if chunk and chunk.get("type") in ("content", "reasoning"):
            visible_chars = len(chunk.get("response", ""))
        now = time.time()
        with self._metrics_lock:
            self._published_events += 1
            self._published_chars += visible_chars
            self._last_publish_at = now

    def add_subscriber(self) -> queue.Queue:
        """添加一个新的 subscriber，返回其 queue"""
        q = _SubscriberQueue(maxsize=1000)
        with self._state_lock:
            with self._subscribers_lock:
                self.subscribers.append(q)
        return q

    def subscribe_with_snapshot(self):
        """原子注册 subscriber，并返回此刻未持久化快照和运行状态。

        返回 ``(queue, blocks, running)``。若 ``running`` 为 False，调用方
        不应进入实时消费；这覆盖运行结束与 resume 注册之间的边界竞态。
        """
        q = _SubscriberQueue(maxsize=1000)
        with self._state_lock:
            running = self.status == "running"
            if running:
                with self._subscribers_lock:
                    self.subscribers.append(q)
            blocks = copy.deepcopy(self.content_blocks)
        return q, blocks, running

    def remove_subscriber(self, q: queue.Queue):
        """移除一个 subscriber"""
        with self._state_lock:
            with self._subscribers_lock:
                if q in self.subscribers:
                    self.subscribers.remove(q)

    def get_content_blocks(self) -> List[Dict]:
        """获取 content_blocks 快照（深拷贝，避免外部修改）"""
        with self._state_lock:
            return copy.deepcopy(self.content_blocks)

    def clear_blocks(self):
        """清空 content_blocks（Agent 已持久化后调用）"""
        with self._state_lock:
            self.content_blocks = []
            self._snapshot_text_bytes = 0

    def release_resources(self):
        """终态后立即断开对 Agent、线程、快照和 subscriber 的强引用。"""
        with self._state_lock:
            self.content_blocks = []
            self._snapshot_text_bytes = 0
            self.agent = None
            self.thread = None
            self._manager = None
            self.last_activity = time.time()
            with self._subscribers_lock:
                self.subscribers = []

    def mark_completed(self):
        """标记为完成"""
        with self._state_lock:
            self.status = "completed"

    def mark_error(self):
        """标记为错误"""
        with self._state_lock:
            self.status = "error"

    def get_status_summary(self) -> Dict:
        """获取线程安全的运行状态与队列健康摘要。"""
        with self._state_lock:
            status = self.status
            blocks_count = len(self.content_blocks)
            created_at = self.created_at
            with self._subscribers_lock:
                subscribers = tuple(self.subscribers)
        current_max_backlog = 0
        for q in subscribers:
            try:
                current_max_backlog = max(current_max_backlog, q.qsize())
            except (AttributeError, NotImplementedError):
                pass
        with self._metrics_lock:
            return {
                "status": status,
                "blocks_count": blocks_count,
                "subscribers_count": len(subscribers),
                "created_at": created_at,
                "published_events": self._published_events,
                "published_chars": self._published_chars,
                "queue_high_watermark": self._queue_high_watermark,
                "current_max_backlog": current_max_backlog,
                "slow_subscribers_removed": self._slow_subscribers_removed,
                "last_publish_at": self._last_publish_at,
            }


class StreamManager:
    """单例，管理所有活跃的聊天流"""

    # 正常终态立即 release；这里只给异常漏网状态保留短兜底。
    CLEANUP_DELAY = 60

    def __init__(self):
        self._sessions: Dict[str, SessionStream] = {}
        self._lock = threading.Lock()
        self._cleanup_timer: Optional[threading.Timer] = None
        self._start_cleanup_loop()

    def get(self, session_key: str) -> Optional[SessionStream]:
        """获取指定 session 的 SessionStream"""
        with self._lock:
            return self._sessions.get(session_key)

    def create(self, session_key: str) -> SessionStream:
        """创建新的 SessionStream（如果已存在则返回已有的）"""
        stream, _ = self.create_with_status(session_key)
        return stream

    def create_with_status(self, session_key: str):
        """原子获取或创建流，返回 ``(stream, created)``。"""
        stale = None
        with self._lock:
            if session_key in self._sessions:
                existing = self._sessions[session_key]
                # 如果已有的已完成、出错或已停止，创建新的
                if existing.status in ("completed", "error", "stopped"):
                    del self._sessions[session_key]
                    stale = existing
                else:
                    return existing, False

            stream = SessionStream(session_key)
            stream._manager = self
            self._sessions[session_key] = stream
        if stale is not None:
            stale.notify_subscribers(None)
            stale.release_resources()
        return stream, True

    def release(self, session_key: str, stream: SessionStream):
        """后台任务终止后立即移除；身份校验避免误删同 key 的新请求。"""
        with self._lock:
            if self._sessions.get(session_key) is stream:
                del self._sessions[session_key]
        stream.release_resources()

    def remove(self, session_key: str):
        """移除指定 session（先停止运行中的 Agent）"""
        with self._lock:
            stream = self._sessions.pop(session_key, None)
        if stream:
            stream.request_stop()
            stream.notify_subscribers(None)
            stream.release_resources()

    def stop_session(self, session_key: str) -> bool:
        """停止指定 session 的运行"""
        with self._lock:
            stream = self._sessions.get(session_key)
        if stream and stream.request_stop():
            # 通知所有 subscriber 停止
            stream.notify_subscribers(None)  # None 作为结束信号
            # 模型读取桥会响应停止信号；等旧轮次释放会话锁后再答复停止请求，
            # 避免前端立刻发送下一条消息时撞上尚未退出的后台线程。
            worker = stream.thread
            if (isinstance(worker, threading.Thread)
                    and worker is not threading.current_thread()
                    and worker.is_alive()):
                worker.join(timeout=3.0)
            self.release(session_key, stream)
            return True
        return False

    def _start_cleanup_loop(self):
        """启动定期清理循环"""
        self._cleanup()

    def _cleanup(self):
        """清理过期的 SessionStream"""
        now = time.time()
        with self._lock:
            expired = [
                (key, stream) for key, stream in self._sessions.items()
                if stream.status in ("completed", "error", "stopped")
                and (now - stream.last_activity) > self.CLEANUP_DELAY
            ]
            for key, _stream in expired:
                del self._sessions[key]
        for _key, stream in expired:
            stream.notify_subscribers(None)
            stream.release_resources()

        # 每分钟检查一次
        self._cleanup_timer = threading.Timer(60, self._cleanup)
        self._cleanup_timer.daemon = True
        self._cleanup_timer.start()

    def get_all_status(self) -> Dict[str, Dict]:
        """获取所有活跃 session 的状态摘要（调试用）"""
        with self._lock:
            sessions = tuple(self._sessions.items())
        return {
            key: stream.get_status_summary()
            for key, stream in sessions
        }


# -------------------------------------------------------------------
# 单例管理
# -------------------------------------------------------------------
_instance: Optional[StreamManager] = None
_instance_lock = threading.Lock()


def get_stream_manager() -> StreamManager:
    """获取 StreamManager 单例"""
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = StreamManager()
    return _instance
