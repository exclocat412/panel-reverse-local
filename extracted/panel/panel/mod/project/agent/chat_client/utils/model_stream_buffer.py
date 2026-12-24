"""模型 reader 原生线程与 Agent greenlet 之间的单生产者有界缓存。"""

from collections import deque
from queue import Empty, Full
from time import monotonic

from gevent.monkey import get_original


class ModelStreamBuffer:
    """缓存操作不让出 hub；仅原生 reader 在容量用尽时阻塞等空间。"""

    def __init__(self, maxsize):
        self.maxsize = maxsize
        self._items = deque()
        allocate_lock = get_original("_thread", "allocate_lock")
        self._lock = allocate_lock()
        # 单个 reader 的空间通知：通知发生在等待前也保留一个唤醒令牌。
        self._space_available = allocate_lock()
        self._space_available.acquire()

    def put(self, item, timeout):
        deadline = monotonic() + timeout
        while True:
            with self._lock:
                if len(self._items) < self.maxsize:
                    self._items.append(item)
                    return
            remaining = deadline - monotonic()
            if remaining <= 0 or not self._space_available.acquire(timeout=remaining):
                raise Full

    def get_nowait(self):
        with self._lock:
            if not self._items:
                raise Empty
            item = self._items.popleft()
            if self._space_available.locked():
                self._space_available.release()
            return item

    def empty(self):
        with self._lock:
            return not self._items
