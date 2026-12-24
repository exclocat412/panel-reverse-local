"""工具执行期的 Harness 上下文。

事实由 Agent 在每次工具调用前绑定，工具内只读；需要运行事实的工具共用同一份，
不各自维护。
"""

import contextvars

_CTX = contextvars.ContextVar("harness", default=None)


def bind(resolver, store, project_root=None, browser_client=None):
    """供 Agent 在工具执行前绑定；返回用于 reset 的 token。"""
    return _CTX.set({  # noqa
        "resolver": resolver,
        "store": store,
        "active_project_root": project_root,
        "browser_client": browser_client,
    })


def unbind(token):
    _CTX.reset(token)


def current():
    """当前工具调用的 Harness 事实；未绑定时为空。"""
    ctx = _CTX.get()
    return ctx if isinstance(ctx, dict) else {}
