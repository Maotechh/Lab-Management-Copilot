from __future__ import annotations

from .admin_users import router as admin_users_router
from .auth import router as auth_router
from .chat import router as chat_router
from .inventory import router as inventory_router
from .system import router as system_router
from .uploads import router as uploads_router
from .workflows import router as workflows_router

__all__ = [
    "admin_users_router",
    "auth_router",
    "chat_router",
    "inventory_router",
    "system_router",
    "uploads_router",
    "workflows_router",
]