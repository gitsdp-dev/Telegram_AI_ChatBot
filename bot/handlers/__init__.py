"""Telegram router aggregation for CodeCrafters_org's Side Companion."""

from aiogram import Router

from bot.handlers.callbacks import router as callbacks_router
from bot.handlers.channels import router as channels_router
from bot.handlers.commands import router as commands_router
from bot.handlers.messages import router as messages_router
from bot.handlers.owner import router as owner_router


def build_root_router() -> Router:
    """Assemble routers in priority order (owner -> commands -> callbacks -> channels -> messages)."""
    root = Router(name="root")
    root.include_router(owner_router)
    root.include_router(commands_router)
    root.include_router(callbacks_router)
    root.include_router(channels_router)
    root.include_router(messages_router)
    return root
