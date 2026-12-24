import json
from . import register_tool
from .base import _xml_response

import os
import time
from typing import List, Dict, Any, Optional, Union
from enum import Enum


class TodoStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class TodoPriority(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class TodoItem:
    def __init__(self, content: str, status: TodoStatus = TodoStatus.PENDING,
                 id: Optional[str] = None, priority: TodoPriority = TodoPriority.MEDIUM):
        self.id = id or str(int(time.time() * 1000))  # Simple ID generation
        self.content = content
        self.status = status
        self.priority = priority
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "content": self.content,
            "status": self.status,
            "priority": self.priority
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'TodoItem':
        return cls(
            content=data["content"],
            status=TodoStatus(data.get("status", "pending")),
            id=data.get("id"),
            priority=TodoPriority(data.get("priority", "medium"))
        )


class TodoManager:
    def __init__(self, session_id: str, sessions_dir: str = "sessions"):
        self.session_id = session_id
        self.session_dir = os.path.join(sessions_dir, session_id)
        self.file_path = os.path.join(self.session_dir, "todos.json")
        self._ensure_sessions_dir()
    
    def _ensure_sessions_dir(self):
        if not os.path.exists(self.session_dir):
            try:
                os.makedirs(self.session_dir)
            except OSError:
                pass
    
    def get_todos(self) -> List[TodoItem]:
        if not os.path.exists(self.file_path):
            return []
        
        try:
            with open(self.file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return [TodoItem.from_dict(item) for item in data]
        except Exception:
            return []
    
    def save_todos(self, todos: List[TodoItem]):
        data = [item.to_dict() for item in todos]
        try:
            with open(self.file_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    
    def update_todos(self, new_todos_data: List[Dict[str, Any]], merge: bool = False) -> List[TodoItem]:
        if merge:
            current_todos = self.get_todos()
            current_map = {t.id: t for t in current_todos}
            
            for item_data in new_todos_data:
                item_id = item_data.get("id")
                if item_id and item_id in current_map:
                    # Update existing
                    existing = current_map[item_id]
                    existing.content = item_data.get("content", existing.content)
                    existing.status = TodoStatus(item_data.get("status", existing.status))
                    existing.priority = TodoPriority(item_data.get("priority", existing.priority))
                else:
                    # Add new
                    new_item = TodoItem.from_dict(item_data)
                    current_todos.append(new_item)
            
            final_todos = current_todos
        else:
            final_todos = [TodoItem.from_dict(item) for item in new_todos_data]
        
        self.save_todos(final_todos)
        return final_todos


@register_tool(category="Agent", name_cn="读取待办", risk_level="low")
def TodoRead(**kwargs) -> str:
    """需要恢复任务进度时，读取当前会话待办；无待办返回空数组。
    """
    
    session_id = kwargs.get("session_id") or kwargs.get("parent_session_id")
    sessions_dir = kwargs.get("sessions_dir", "sessions")
    if not session_id:
        return _xml_response("TodoRead", "error", "Session ID not found in context.")
        
    manager = TodoManager(session_id, sessions_dir=sessions_dir)
    todos = manager.get_todos()
    
    pending_count = len([t for t in todos if t.status != "completed"])
    
    output = {
        "title": f"{pending_count} todos",
        "output": json.dumps([t.to_dict() for t in todos], indent=2, ensure_ascii=False),
        "metadata": {
            "todos": [t.to_dict() for t in todos]
        }
    }
    
    # Return formatted string similar to other tools
    return _xml_response("TodoRead", "done", output['output'])

@register_tool(category="Agent", name_cn="写入待办", risk_level="low")
def TodoWrite(todos: Union[str, list], merge: bool = False, **kwargs) -> str:
    """跟踪多步任务进度时使用，返回更新后的当前会话待办列表。
    Args:
        todos: 数组或其 JSON 字符串。新项必填 content；id 省略自动生成；status 默认 pending，可选 pending/in_progress/completed/cancelled；priority 默认 medium，可选 high/medium/low。
        merge: false 整表替换；true 按 id 更新已有项（未传字段保留），其余新增。
    """
    
    session_id = kwargs.get("session_id") or kwargs.get("parent_session_id")
    sessions_dir = kwargs.get("sessions_dir", "sessions")
    if not session_id:
        return _xml_response("TodoWrite", "error", "Session ID not found in context.")
        
    try:
        todos_data = json.loads(todos) if isinstance(todos, str) else todos
    except Exception:
        return _xml_response("TodoWrite", "error", "todos 不是合法的 JSON 数组")
    if not isinstance(todos_data, list):
        return _xml_response("TodoWrite", "error", "todos 必须是 JSON 数组")

    manager = TodoManager(session_id, sessions_dir=sessions_dir)
    updated_todos = manager.update_todos(todos_data, merge=merge)
    
    pending_count = len([t for t in updated_todos if t.status != "completed"])
    
    output = {
        "title": f"{pending_count} todos",
        "output": json.dumps([t.to_dict() for t in updated_todos], indent=2, ensure_ascii=False),
        "metadata": {
            "todos": [t.to_dict() for t in updated_todos]
        }
    }
    
    result_str = output['output']
        
    return _xml_response("TodoWrite", "done", result_str)
