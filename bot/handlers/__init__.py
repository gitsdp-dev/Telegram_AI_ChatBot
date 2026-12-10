"""Telegram router aggregation for CodeCrafters_org's Side Companion."""

from aiogram import Router

from bot.handlers.callbacks import router as callbacks_router
from bot.handlers.channels import router as channels_router
from bot.handlers.commands import router as commands_router
from bot.handlers.messages import router as messages_router
from bot.handlers.owner import router as owner_router


def _detach_if_attached(sub: Router) -> None:
    """Detach a module-level router from any stale parent before re-attaching."""
    parent = sub.parent_router
    if parent is not None:
        if sub in parent.sub_routers:
            parent.sub_routers.remove(sub)
        sub._parent_router = None


def build_root_router() -> Router:
    """Assemble routers in priority order (owner -> commands -> callbacks -> channels -> messages)."""
    root = Router(name="root")
    for sub in (owner_router, commands_router, callbacks_router, channels_router, messages_router):
        _detach_if_attached(sub)
        root.include_router(sub)
    return root
