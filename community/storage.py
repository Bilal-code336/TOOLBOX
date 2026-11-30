import os
import uuid
import time
import threading
from contextlib import contextmanager
from typing import Optional

from docstore import make_store


class CommunityStorage:
    def __init__(self, data_dir: str = None):
        if data_dir is None:
            data_dir = os.environ.get("COMMUNITY_DATA_DIR", os.path.join(os.path.dirname(__file__), "..", "data", "community"))
        self.store = make_store("community", data_dir)
        self._lock = threading.RLock()
        self._read()  # crea el documento vacío la primera vez

    @contextmanager
    def _tx(self):
        with self._lock:
            with self.store.lock():
                yield

    def _read(self) -> dict:
        return self.store.load("tools", {"tools": [], "version": 1})

    def _write_atomic(self, data: dict):
        self.store.dump("tools", data)

    def get_tools(self, page: int = 1, per_page: int = 12, tag: str = None, search: str = None, status: str = "approved") -> dict:
        data = self._read()
        tools = data.get("tools", [])
        if status:  # la galería pública solo muestra lo aprobado
            tools = [t for t in tools if t.get("status") == status]

        if tag:
            tools = [t for t in tools if tag in t.get("tags", [])]

        if search:
            search_lower = search.lower()
            tools = [t for t in tools if search_lower in t.get("name", "").lower()
                     or search_lower in t.get("description", "").lower()]

        tools.sort(key=lambda t: t.get("created_at", 0), reverse=True)

        total = len(tools)
        pages = (total + per_page - 1) // per_page
        start = (page - 1) * per_page
        end = start + per_page

        return {"tools": tools[start:end], "total": total, "page": page, "pages": pages, "per_page": per_page}

    def get_tool(self, tool_id: str) -> Optional[dict]:
        for tool in self._read().get("tools", []):
            if tool.get("id") == tool_id:
                return tool
        return None

    def get_tags(self) -> list:
        tags = set()
        for tool in self._read().get("tools", []):
            if tool.get("status") != "approved":
                continue
            for tag in tool.get("tags", []):
                tags.add(tag)
        return sorted(tags)

    def save_tool(self, tool_data: dict) -> str:
        tool_id = uuid.uuid4().hex[:12]
        now = time.time()
        tool = {
            "id": tool_id,
            "name": tool_data.get("name", "Untitled Tool"),
            "description": tool_data.get("description", ""),
            "code": tool_data.get("code", ""),
            "tags": tool_data.get("tags", []),
            "author": tool_data.get("author", "Anonymous"),
            "user_id": tool_data.get("user_id"),
            "created_at": now,
            "updated_at": now,
            "views": 0,
            "forks": 0,
            "status": "pending_review",
        }
        with self._tx():
            data = self._read()
            data["tools"].append(tool)
            self._write_atomic(data)
        return tool_id

    def _mutate(self, tool_id: str, fn) -> bool:
        with self._tx():
            data = self._read()
            for tool in data.get("tools", []):
                if tool.get("id") == tool_id:
                    fn(tool)
                    self._write_atomic(data)
                    return True
        return False

    def increment_views(self, tool_id: str) -> None:
        self._mutate(tool_id, lambda t: t.update(views=t.get("views", 0) + 1))

    def increment_forks(self, tool_id: str) -> None:
        self._mutate(tool_id, lambda t: t.update(forks=t.get("forks", 0) + 1))

    def get_tools_by_user(self, user_id: str, page: int = 1, per_page: int = 12) -> dict:
        tools = [t for t in self._read().get("tools", []) if t.get("user_id") == user_id]
        tools.sort(key=lambda t: t.get("created_at", 0), reverse=True)
        total = len(tools)
        pages = (total + per_page - 1) // per_page
        start = (page - 1) * per_page
        return {"tools": tools[start:start + per_page], "total": total, "page": page, "pages": pages, "per_page": per_page}

    def delete_tool(self, tool_id: str) -> bool:
        with self._tx():
            data = self._read()
            tools = data.get("tools", [])
            for i, tool in enumerate(tools):
                if tool.get("id") == tool_id:
                    tools.pop(i)
                    self._write_atomic(data)
                    return True
        return False

    def update_tool(self, tool_id: str, updates: dict) -> bool:
        return self._mutate(tool_id, lambda t: t.update(updates))

    def list_all(self, status: str = None) -> list:
        """Todas las herramientas (para el panel de administración)."""
        tools = self._read().get("tools", [])
        if status:
            tools = [t for t in tools if t.get("status") == status]
        return sorted(tools, key=lambda t: t.get("created_at", 0), reverse=True)

    # --- registro de acciones del administrador
    def add_log(self, entry: dict) -> None:
        with self._tx():
            data = self.store.load("admin_log", {"entries": []})
            data["entries"].append(dict(entry, at=time.time()))
            data["entries"] = data["entries"][-500:]
            self.store.dump("admin_log", data)

    def get_log(self, limit: int = 100) -> list:
        return list(reversed(self.store.load("admin_log", {"entries": []})["entries"][-limit:]))

    # --- denuncias de herramientas
    def add_report(self, tool_id: str, reporter_id: str, reason: str, text: str) -> bool:
        """False si esa persona ya había denunciado esa herramienta."""
        with self._tx():
            data = self.store.load("reports", {"reports": []})
            if any(r["tool_id"] == tool_id and r["reporter_id"] == reporter_id for r in data["reports"]):
                return False
            data["reports"].append({"id": uuid.uuid4().hex[:10], "tool_id": tool_id, "reporter_id": reporter_id,
                                    "reason": reason[:40], "text": text[:500], "at": time.time()})
            self.store.dump("reports", data)
            return True

    def list_reports(self) -> list:
        return sorted(self.store.load("reports", {"reports": []})["reports"], key=lambda r: r["at"], reverse=True)

    def clear_reports(self, tool_id: str) -> int:
        with self._tx():
            data = self.store.load("reports", {"reports": []})
            n = len(data["reports"])
            data["reports"] = [r for r in data["reports"] if r["tool_id"] != tool_id]
            self.store.dump("reports", data)
            return n - len(data["reports"])
