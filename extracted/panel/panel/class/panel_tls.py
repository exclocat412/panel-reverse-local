"""隔离面板 TLS 连接的异常状态。"""
from gevent import ssl


class PanelSSLSocket(ssl.SSLSocket):
    # 部分 CPython 版本抛出 OSError 后没有清空 OpenSSL 的线程局部错误队列。
    # gevent 协程共享线程，必须在 TLS 异常产生时清理，避免污染其他连接。
    # wrap_bio 使用当前上下文所属的 SSL 运行时清空队列，不发起网络握手。
    def read(self, nbytes=1024, buffer=None):
        try:
            return super().read(nbytes, buffer)
        except OSError:
            self.context.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_side=True)
            raise

    def send(self, data, flags=0):
        try:
            return super().send(data, flags)
        except OSError:
            self.context.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_side=True)
            raise
