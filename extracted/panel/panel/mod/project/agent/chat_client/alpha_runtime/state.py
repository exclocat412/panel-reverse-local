"""项目识别、文件观察版本与修改序号。"""

import hashlib
import json
import mimetypes
import os
import re
import stat
import tempfile
import threading
from typing import Dict, List, Optional


SCHEMA_VERSION = 1
FILE_TOOLS = frozenset({"Read", "Glob", "Grep", "LS", "Write", "Edit", "DeleteFile"})
MUTATION_TOOLS = frozenset({"Write", "Edit", "DeleteFile"})


def _is_image_path(path):
    """按文件扩展名豁免图片保护，不读取或验证图片内容。"""
    extension = os.path.splitext(path)[1].lower()
    mime = mimetypes.guess_type("file" + extension, strict=False)[0] or ""
    return mime.startswith("image/") or extension in {
        ".apng", ".jxl", ".psd", ".dng", ".raw", ".cr2", ".cr3",
        ".nef", ".arw", ".orf", ".raf", ".rw2", ".pef", ".srw",
    }


def _empty_state() -> Dict:
    return {"schema_version": SCHEMA_VERSION, "projects": {}}


class CodingStateStore:
    """会话级、失败可降级的 versioned JSON 状态。"""

    def __init__(self, session_dir: str):
        self.session_dir = session_dir
        self.file_path = os.path.join(session_dir, "coding_state.json")
        self.state = _empty_state()
        self._lock = threading.RLock()
        self._load()

    def _log_degraded(self, action: str, error: Exception) -> None:
        try:
            import public  # noqa
            public.print_log("coding_state {} degraded: {}".format(action, error))
        except Exception:
            pass

    def _load(self) -> None:
        if not os.path.exists(self.file_path):
            return
        try:
            with open(self.file_path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if not isinstance(loaded, dict):
                raise ValueError("state root must be an object")
            if loaded.get("schema_version") != SCHEMA_VERSION:
                raise ValueError("unknown schema version")
            if not isinstance(loaded.get("projects"), dict):
                raise ValueError("projects must be an object")
            self.state = loaded
        except Exception as error:
            self.state = _empty_state()
            self._log_degraded("load", error)

    def _save_locked(self) -> bool:
        temp_path = None
        try:
            if not os.path.isdir(self.session_dir):
                os.makedirs(self.session_dir)
            fd, temp_path = tempfile.mkstemp(prefix=".coding_state.", suffix=".tmp", dir=self.session_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.state, handle, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(temp_path, self.file_path)
            temp_path = None
            return True
        except Exception as error:
            self._log_degraded("save", error)
            return False
        finally:
            if temp_path:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    @staticmethod
    def _project_context(context: Dict) -> Dict:
        """保留有限的发现事实；开发配置由生成快照时另行读取。"""
        result = {
            "project_type": context.get("project_type"),
            "confidence": context.get("confidence", "low"),
            "git_root": context.get("git_root"),
            "manifests": list(context.get("manifests") or [])[:16],
            "source": context.get("source"),
        }
        for key in ('php_markers', 'wordpress_root'):
            if context.get(key):
                result[key] = context[key]
        return result

    @staticmethod
    def _new_project(context: Dict) -> Dict:
        return {
            "context": CodingStateStore._project_context(context),
            "state": "project_discovered",
            "change_seq": 0,
            "files": {},
            "conflict": None,
        }

    def _upsert_project_locked(self, context: Dict):
        """返回 ``(project, changed)``；changed 只表示持久化内容真实变化。"""
        root = context["project_root"]
        projects = self.state.get("projects")
        changed = False
        if not isinstance(projects, dict):
            projects = {}
            self.state["projects"] = projects
            changed = True
        project = projects.get(root)
        if not isinstance(project, dict):
            project = self._new_project(context)
            projects[root] = project
            return project, True

        old_context = project.get("context")
        if not isinstance(old_context, dict):
            old_context = {}
            project["context"] = old_context
            changed = True
        old_rank = 1 if old_context.get("confidence") == "high" else 0
        new_rank = 1 if context.get("confidence") == "high" else 0
        if new_rank >= old_rank:
            updated_context = self._project_context(context)
            for key in ('php_markers', 'wordpress_root'):
                if key in old_context and key not in updated_context:
                    del old_context[key]
                    changed = True
            if any(key not in old_context or old_context.get(key) != value
                   for key, value in updated_context.items()):
                old_context.update(updated_context)
                changed = True
        if "state" not in project:
            project["state"] = "project_discovered"
            changed = True
        if not isinstance(project.get("change_seq"), int):
            project["change_seq"] = 0
            changed = True
        if not isinstance(project.get("files"), dict):
            project["files"] = {}
            changed = True
        if "conflict" not in project:
            project["conflict"] = None
            changed = True
        return project, changed


class ChangeTracker:
    """Agent 私有 tracker；只观察事实，从不改变工具执行结果。"""

    def __init__(self, resolver, store: CodingStateStore, mode: str = "off"):
        self.resolver = resolver
        self.store = store
        self.mode = mode if mode in ("observe", "protect") else "off"
        self.active_project_root = None
        self._lock = threading.RLock()
        self._turn_seq = 0
        self._round_seq = 0
        self._active_order = (0, 0, -1)
        self._context_generation = 0
        self._round_contexts = {}
        self._round_high_by_directory = {}
        self._running_commands = {}

    def begin_turn(self) -> None:
        """开始新的用户轮，不沿用上一轮活动项目。"""
        with self._lock:
            self.active_project_root = None
            self._turn_seq += 1
            self._round_seq = 0
            self._active_order = (self._turn_seq, 0, -1)
            self._context_generation += 1
            self._round_contexts = {}
            self._round_high_by_directory = {}

    def begin_tool_round(self) -> None:
        """开始新的模型工具轮；保留 active，禁止旧轮回调切换项目。"""
        with self._lock:
            self._round_seq += 1
            self._active_order = (self._turn_seq, self._round_seq, -1)
            self._context_generation += 1
            self._round_contexts = {}
            self._round_high_by_directory = {}

    @staticmethod
    def _is_done(result) -> bool:
        return (
            isinstance(result, str)
            and "<toolcall_status>done</toolcall_status>" in result
        )

    @staticmethod
    def _read_success_kind(result) -> Optional[str]:
        """识别 Read 成功结果头部的 type；只解析输出结构，不进入正文。

        - done 状态只认 ``<toolcall_result>`` 之前的壳层；
        - type 只认 ``<content>``/``<entries>`` 或结果壳结束之前的字段区。
        文件正文或错误消息中伪造的 XML/状态片段不参与判断。
        """
        if not isinstance(result, str):
            return None
        shell_end = result.find("<toolcall_result>")
        if shell_end == -1:
            shell_end = 0  # 无壳文本：全文视为头部
        head = result[:shell_end]
        if "<toolcall_status>done</toolcall_status>" not in head:
            return None
        if shell_end:
            body = result[shell_end:]
            for marker in ("<content>", "<entries>", "</toolcall_result>"):
                cut = body.find(marker)
                if cut != -1:
                    body = body[:cut]
                    break
        else:
            body = result
        match = re.search(r"<type>([^<]+)</type>", body)
        return match.group(1) if match else None

    @staticmethod
    def _hash_file(path: str) -> Optional[str]:
        digest = hashlib.sha256()
        try:
            with open(path, "rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
            return "sha256:" + digest.hexdigest()
        except (OSError, IOError):
            return None

    @classmethod
    def _snapshot(cls, path: str) -> Dict:
        absolute = os.path.abspath(path)
        try:
            info = os.lstat(absolute)
        except (OSError, ValueError):
            return {
                "path": absolute, "exists": False, "hash": None,
                "special": False, "special_fingerprint": None,
            }
        special = stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
        file_hash = None if special else cls._hash_file(absolute)
        special_fingerprint = None
        if special:
            try:
                special_fingerprint = (
                    "link:{}:{}".format(os.readlink(absolute), cls._hash_file(absolute))
                    if stat.S_ISLNK(info.st_mode) else "stat:{}:{}:{}".format(
                        info.st_mode, info.st_size,
                        getattr(info, "st_mtime_ns", int(info.st_mtime * 1000000000)),
                    )
                )
            except (OSError, ValueError):
                special_fingerprint = "unknown"
        return {
            "path": absolute, "exists": True, "hash": file_hash,
            "special": special, "special_fingerprint": special_fingerprint,
        }

    @staticmethod
    def _paths_for_tool(name: str, args: Dict) -> List[str]:
        if name == "DeleteFile":
            values = args.get("file_paths")
            return [item for item in (values or []) if isinstance(item, str) and os.path.isabs(item)]
        key = "file_path" if name in ("Read", "Write", "Edit") else "path"
        value = args.get(key)
        return [value] if isinstance(value, str) and os.path.isabs(value) else []

    @staticmethod
    def _inside(root: str, path: str) -> bool:
        try:
            canonical = os.path.normcase(os.path.realpath(os.path.abspath(path)))
            return os.path.commonpath([root, canonical]) == root
        except (OSError, ValueError):
            return False

    @staticmethod
    def _context_start(path: str) -> Optional[str]:
        """与 Resolver 一致保留词法父链；软链别名可能属于不同项目。"""
        if not isinstance(path, str) or not os.path.isabs(path):
            return None
        absolute = os.path.normcase(os.path.abspath(path))
        try:
            return absolute if os.path.isdir(absolute) else os.path.dirname(absolute)
        except OSError:
            return os.path.dirname(absolute)

    def _resolve_context(self, path: str, source: str,
                         call_order=None) -> Optional[Dict]:
        """解析项目；生产工具轮内复用相同路径及同目录的高置信度结果。"""
        order = call_order[2] if isinstance(call_order, tuple) else call_order
        if order is None:
            try:
                return self.resolver.resolve(path, source=source)
            except Exception:
                return None

        absolute = os.path.normcase(os.path.abspath(path))
        # 不能用 realpath 合并不同项目内的软链入口；Shell 后统一失效。
        exact_key = (source, absolute)
        start = self._context_start(path)
        directory_key = (source, start) if start else None
        with self._lock:
            if exact_key in self._round_contexts:
                return self._round_contexts[exact_key]
            if (directory_key is not None
                    and directory_key in self._round_high_by_directory):
                context = self._round_high_by_directory[directory_key]
                self._round_contexts[exact_key] = context
                return context
            try:
                context = self.resolver.resolve(path, source=source)
            except Exception:
                context = None
            self._round_contexts[exact_key] = context
            if (directory_key is not None and isinstance(context, dict)
                    and context.get("confidence") == "high"):
                self._round_high_by_directory[directory_key] = context
            return context

    def _invalidate_context_locked(self) -> None:
        """Shell 可修改祖先、兄弟目录或软链目标；整轮发现缓存一并失效。"""
        self._round_contexts.clear()
        self._round_high_by_directory.clear()
        self._context_generation += 1

    @staticmethod
    def _token_order(token):
        origin = token.get("origin")
        if isinstance(origin, tuple) and len(origin) == 2:
            return origin + (token.get("call_order"),)
        return token.get("call_order")

    def _activate(self, root: str, call_order=None) -> None:
        """active 服从模型声明顺序，不服从并发工具的完成速度。"""
        if isinstance(call_order, tuple):
            turn, tool_round, order = call_order
        else:
            turn, tool_round, order = self._turn_seq, self._round_seq, call_order
        if turn != self._turn_seq:
            return
        try:
            # 无声明顺序的旧调用仍按完成顺序激活，但不能覆盖更新轮次。
            order = (self._active_order[2] if (turn, tool_round) == self._active_order[:2]
                     else -1) if order is None else int(order)
        except (TypeError, ValueError):
            return
        priority = (turn, tool_round, order)
        if priority >= self._active_order:
            self._active_order = priority
            self.active_project_root = root

    def _protect_plan(self, name: str, snapshots: List[Dict],
                      contexts: Dict) -> Dict:
        targets = {}
        blocks = []
        if self.mode != "protect" or name not in MUTATION_TOOLS:
            return {"targets": targets, "blocks": blocks}
        with self._lock, self.store._lock:
            projects = self.store.state.get("projects", {})
            for before in snapshots:
                path = before.get("path")
                context = contexts.get(path) if isinstance(path, str) else None
                if not isinstance(context, dict) or context.get("confidence") != "high":
                    continue
                root = context.get("project_root")
                project = projects.get(root) if isinstance(projects, dict) else None
                if before.get("special") or _is_image_path(path):
                    continue

                absolute = os.path.normcase(os.path.abspath(path))
                canonical = self.resolver.canonical_path(path) or absolute
                files = project.get("files", {}) if isinstance(project, dict) else {}
                file_state = files.get(absolute) if isinstance(files, dict) else None
                if not isinstance(file_state, dict) and isinstance(files, dict):
                    file_state = files.get(canonical)
                if not isinstance(file_state, dict):
                    file_state = {}
                observed_hash = file_state.get("observed_hash")
                reason = None
                if name == "Write" and before.get("exists"):
                    if not observed_hash:
                        reason = "existing_file_not_read"
                    elif observed_hash != before.get("hash"):
                        reason = "stale_observation"
                elif name == "DeleteFile" and before.get("exists"):
                    if not observed_hash:
                        reason = "existing_file_not_read"
                    elif observed_hash != before.get("hash"):
                        reason = "stale_observation"

                targets[absolute] = {
                    "eligible": True,
                    "require_observed": bool(
                        name in ("Write", "DeleteFile")
                        and before.get("exists")
                    ),
                    "observed": ({
                        "exists": True,
                        "special": False,
                        "hash": observed_hash,
                    } if observed_hash else None),
                    "before": {
                        "exists": bool(before.get("exists")),
                        "special": bool(before.get("special")),
                        "hash": before.get("hash"),
                    },
                }
                if reason:
                    blocks.append({"tool": name, "reason": reason, "path": absolute})
        return {"targets": targets, "blocks": blocks}

    def protect_failure_token(self, name: str, args: Dict) -> Optional[Dict]:
        """Protect 前置建立异常时，只阻断已知受保护范围的普通文件。"""
        if self.mode != "protect" or name not in MUTATION_TOOLS:
            return None
        paths = self._paths_for_tool(name, args)
        blocks = []
        with self._lock, self.store._lock:
            projects = self.store.state.get("projects", {})
            for path in paths:
                if _is_image_path(path):
                    continue
                snapshot = self._snapshot(path)
                if snapshot.get("special"):
                    continue
                for root, project in (
                        projects.items() if isinstance(projects, dict) else ()):
                    context = (
                        project.get("context")
                        if isinstance(project, dict) else None
                    )
                    if (not isinstance(context, dict)
                            or context.get("confidence") != "high"
                            or not self._inside(root, path)):
                        continue
                    blocks.append({
                        "tool": name,
                        "reason": "safety_context_unavailable",
                        "path": os.path.normcase(os.path.abspath(path)),
                    })
                    break
        if not blocks:
            return None
        return {
            "kind": "protect_failure",
            "name": name,
            "paths": paths,
            "protect_targets": {},
            "protect_blocks": blocks,
        }

    def before_tool(self, name: str, args: Dict,
                    call_order=None) -> Optional[Dict]:
        if self.mode == "off":
            return None
        with self._lock:
            origin = (self._turn_seq, self._round_seq)
            generation = self._context_generation
        if name in ("Bash", "ReadOnlyBash"):
            cwd = args.get("cwd")
            if (not isinstance(cwd, str) or not os.path.isabs(cwd)
                    or not os.path.isdir(cwd)):
                return None
            # cwd 只提供目录线索，置信度由项目事实确定；不建立文件保护。
            return {
                "kind": "project", "name": name, "paths": [cwd],
                "call_order": call_order, "origin": origin,
            }
        if name not in FILE_TOOLS:
            return None

        paths = self._paths_for_tool(name, args)
        # Read 的观察版本必须在工具执行前冻结。若在 after_tool 才重新取哈希，
        # 外部写入可能落在“内容已返回、after hook 尚未运行”的窗口内，并被
        # 错记为模型已经读过的版本，随后 Write/DeleteFile 就会漏掉冲突。
        snapshots = (
            [self._snapshot(path) for path in paths]
            if name in MUTATION_TOOLS or name == "Read" else []
        )
        contexts = {}
        if name in MUTATION_TOOLS and self.mode != "off":
            for path in paths:
                context = self._resolve_context(path, "file", call_order=call_order)
                if context:
                    contexts[os.path.abspath(path)] = context
        protect = self._protect_plan(name, snapshots, contexts)
        return {
            "kind": "file", "name": name, "paths": paths,
            "before": snapshots, "contexts": contexts,
            "protect_targets": protect["targets"],
            "protect_blocks": protect["blocks"],
            "call_order": call_order,
            "origin": origin, "context_generation": generation,
        }

    def _discover_locked(self, path: str, source: str, call_order=None):
        context = self._resolve_context(path, source, call_order=call_order)
        if not context or not context.get("project_root"):
            return None, False
        if context.get("confidence") != "high":
            return None, False
        project, changed = self.store._upsert_project_locked(context)
        self._activate(context["project_root"], call_order)
        return project, changed

    @staticmethod
    def _relative(root: str, path: str) -> str:
        try:
            return os.path.relpath(path, root)
        except ValueError:
            return path

    def _observe_read_locked(self, path: str, snapshot=None,
                             call_order=None) -> bool:
        if not isinstance(snapshot, dict):
            snapshot = self._snapshot(path)
        if not snapshot["exists"] or snapshot["special"] or snapshot["hash"] is None:
            return False
        context = self._resolve_context(path, "file", call_order=call_order)
        if not context or not context.get("project_root"):
            return False
        root = context["project_root"]
        if context.get("confidence") == "high":
            project, changed = self.store._upsert_project_locked(context)
        else:
            # 低置信度读取只能确认已成功修改并激活的项目，不能新建项目。
            project = self.store.state.get("projects", {}).get(root)
            if not isinstance(project, dict) or project.get("state") != "coding_active":
                return False
            changed = False
        self._activate(root, call_order)
        canonical = self.resolver.canonical_path(path)
        if canonical is None:
            return changed
        conflict = project.get("conflict")
        same_conflict = (isinstance(conflict, dict)
                         and conflict.get("path") == self._relative(root, canonical))
        if same_conflict and self._snapshot(path)["hash"] != snapshot["hash"]:
            return changed  # 读取期间文件已变化，不能确认旧版本。
        file_state = {
            "observed_hash": snapshot["hash"],
        }
        if project["files"].get(canonical) != file_state:
            project["files"][canonical] = file_state
            changed = True
        if same_conflict:
            project["conflict"] = None
            changed = True
        return changed

    @staticmethod
    def _mutation_task_type(name: str, before: Dict) -> str:
        if before.get("special"):
            return "special_target"
        if name == "Write":
            return "overwrite_file" if before.get("exists") else "create_file"
        if name == "Edit":
            return "edit_existing" if before.get("exists") else "edit_missing"
        if name == "DeleteFile":
            return "delete_existing" if before.get("exists") else "delete_missing"
        return "mutation"

    @staticmethod
    def _log_observe_event(event: Dict) -> None:
        """写入无内容、无路径的 observe 事件；日志故障不得影响文件工具。"""
        try:
            import public  # noqa
            public.print_log("coding_file_observe {}".format(json.dumps(
                event, ensure_ascii=True, sort_keys=True,
                separators=(",", ":"),
            )))
        except Exception:
            pass

    def _observe_mutation_locked(self, token: Dict, result,
                                 observe_events: List[Dict]) -> bool:
        before_by_path = {item["path"]: item for item in token.get("before", [])}
        contexts = token.get("contexts") if isinstance(token.get("contexts"), dict) else {}
        if token.get("context_generation") != self._context_generation:
            # 执行前快照与保护计划仍有效；发现事实必须在失效后重新解析。
            contexts = {}
        changed_roots = set()
        dirty = False
        call_order = self._token_order(token)
        for path in token.get("paths", []):
            before = before_by_path.get(os.path.abspath(path))
            if before is None:
                before = self._snapshot(path)
            after = self._snapshot(path)
            changed = (
                before["exists"] != after["exists"]
                or before["hash"] != after["hash"]
                or before["special"] != after["special"]
                or before.get("special_fingerprint") != after.get("special_fingerprint")
            )
            context = contexts.get(os.path.abspath(path))
            if context is None:
                context = self._resolve_context(path, "file", call_order=call_order)
            if context is None:
                continue
            # 低置信度 source 只在一次成功且真实改变磁盘的 mutation 后激活。
            root = context["project_root"]
            if context.get("confidence") != "high" and not (changed and self._is_done(result)):
                existing = self.store.state.get("projects", {}).get(root)
                if not (isinstance(existing, dict) and existing.get("state") == "coding_active"):
                    continue
            project, project_changed = self.store._upsert_project_locked(context)
            dirty = project_changed or dirty
            self._activate(root, call_order)
            canonical = os.path.normcase(os.path.abspath(path))
            previous = project["files"].get(canonical) or {}
            observed_hash = previous.get("observed_hash")
            conflict = bool(
                before["exists"] and observed_hash and before["hash"]
                and observed_hash != before["hash"]
            )
            need_read = bool(before["exists"] and not observed_hash)
            special = bool(before["special"] or after["special"])
            file_state = {
                "observed_hash": after["hash"] if changed else observed_hash,
            }
            if previous != file_state:
                project["files"][canonical] = file_state
                dirty = True
            if self.mode == "observe":
                project_context = (
                    project.get("context")
                    if isinstance(project.get("context"), dict) else {}
                )
                observe_events.append({
                    "tool": token.get("name") or "unknown",
                    "task_type": self._mutation_task_type(token.get("name"), before),
                    "project_type": project_context.get("project_type"),
                    "project_confidence": project_context.get("confidence", "low"),
                    "tool_status": "done" if self._is_done(result) else "error",
                    "changed": changed,
                    "conflict": conflict,
                    "need_read": need_read,
                    "special_file": special,
                })
            if conflict or need_read or special:
                conflict_state = {
                    "path": self._relative(root, canonical),
                    "conflict": conflict,
                    "need_read": need_read,
                    "special_file": special,
                }
                if project.get("conflict") != conflict_state:
                    project["conflict"] = conflict_state
                    dirty = True
            if changed:
                changed_roots.add(root)

        for root in changed_roots:
            project = self.store.state["projects"][root]
            project["change_seq"] = int(project.get("change_seq", 0)) + 1
            project["state"] = "coding_active"
            dirty = True
        return dirty

    def after_tool(self, name: str, args: Dict, result, token: Optional[Dict]) -> None:
        if token is None:
            return
        observe_events = []
        with self._lock, self.store._lock:
            changed = False
            status_result = result
            if name in ("Bash", "ReadOnlyBash"):
                # 只认结果壳状态，正文中的状态片段不参与发现。
                status_result = result.partition("<toolcall_result>")[0] if isinstance(result, str) else ""
            if token.get("kind") == "project":
                if name == "Bash":
                    # 失败、停止、超时也可能已改动项目标记。
                    self._invalidate_context_locked()
                if self._is_done(status_result) or (name == "Bash"
                        and "<toolcall_status>running</toolcall_status>" in status_result):
                    for path in token.get("paths", []):
                        _project, discovered = self._discover_locked(
                            path, "file", call_order=self._token_order(token))
                        changed = discovered or changed
                if name == "Bash" and "<toolcall_status>running</toolcall_status>" in status_result:
                    match = re.search(r"<command_id>([A-Za-z0-9_-]+)</command_id>", result)
                    if match:
                        self._running_commands[match.group(1)] = dict(token)
            elif token.get("kind") == "file":
                paths = token.get("paths", [])
                call_order = self._token_order(token)
                if self.mode == "off" and self._is_done(status_result):
                    for path in paths:
                        _project, discovered = self._discover_locked(
                            path, "file", call_order=call_order)
                        changed = discovered or changed
                elif name == "Read" and paths:
                    read_kind = self._read_success_kind(result)
                    if read_kind == "file":
                        # 只有真正成功的文本读取才记录已读版本；版本来自执行前冻结快照。
                        before_by_path = {
                            item.get("path"): item
                            for item in token.get("before", [])
                            if isinstance(item, dict)
                        }
                        snapshot = before_by_path.get(os.path.abspath(paths[0]))
                        if isinstance(snapshot, dict):
                            changed = self._observe_read_locked(
                                paths[0],
                                snapshot=snapshot,
                                call_order=call_order,
                            )
                    elif read_kind is not None:
                        # directory/image/document：描述与目录不视为已读，成功结果保留项目发现。
                        for path in paths:
                            _project, discovered = self._discover_locked(
                                path, "file", call_order=call_order)
                            changed = discovered or changed
                    # read_kind None（error 或畸形结果）：不观察、不清除旧观察。
                elif name in MUTATION_TOOLS:
                    changed = self._observe_mutation_locked(
                        token, result, observe_events
                    )
                elif self._is_done(status_result):
                    for path in paths:
                        _project, discovered = self._discover_locked(
                            path, "file", call_order=call_order)
                        changed = discovered or changed
            if changed:
                self.store._save_locked()
        for event in observe_events:
            self._log_observe_event(event)

    def on_command_finished(self, command_id, result):
        """后台完成时刷新事实；原调用轮次决定是否可以更新 active。"""
        if self.mode == "off":
            return
        with self._lock, self.store._lock:
            token = self._running_commands.pop(command_id, None)
            if token is None:
                # 恢复的旧命令或未提供 cwd 的命令只失效缓存，不新增项目。
                self._invalidate_context_locked()
                return
            self.after_tool("Bash", {}, result, token)
