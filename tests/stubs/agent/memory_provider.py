"""Stand-in for hermes-agent agent/memory_provider.py (read from commit b50d007's docs and
signatures, not copied): the MemoryProvider ABC shape, RecallStatus, spawn_context_thread."""
from __future__ import annotations

import contextvars
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional


def spawn_context_thread(target, *, name, daemon=True, args=(), kwargs=None):
    ctx = contextvars.copy_context()
    return threading.Thread(target=lambda *a, **k: ctx.run(target, *a, **k), args=args,
                            kwargs=kwargs or {}, name=name, daemon=daemon)


@dataclass(frozen=True)
class RecallStatus:
    provider_label: str
    count: int
    glyph: str = "🧠"


class MemoryProvider(ABC):
    @property
    @abstractmethod
    def name(self) -> str: ...

    @abstractmethod
    def is_available(self) -> bool: ...

    @abstractmethod
    def initialize(self, session_id: str, **kwargs) -> None: ...

    @abstractmethod
    def get_tool_schemas(self) -> list: ...

    def unavailable_reason(self) -> str: return ""
    def system_prompt_block(self) -> str: return ""
    def prefetch(self, query: str, *, session_id: str = "") -> str: return ""
    def queue_prefetch(self, query: str, *, session_id: str = "") -> None: ...
    def recall_status(self) -> Optional[RecallStatus]: return None
    def sync_turn(self, user_content, assistant_content, *, session_id="", messages=None): ...
    def handle_tool_call(self, tool_name, args, **kwargs) -> str: raise NotImplementedError
    def shutdown(self) -> None: ...
    def on_session_end(self, messages) -> None: ...
    def on_session_switch(self, new_session_id, *, parent_session_id="", reset=False, rewound=False, **kw): ...
    def on_memory_write(self, action, target, content, metadata=None) -> None: ...
    def get_config_schema(self) -> list: return []
    def save_config(self, values, hermes_home) -> None: ...
