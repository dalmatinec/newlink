from aiogram import F, Router

from bot.handlers import admin, group, inline, private, search

_root: Router | None = None


def build_router(owner_ids: frozenset[int]) -> Router:
    """Роутеры модульные, поэтому собираем их один раз на процесс."""
    global _root
    if _root is not None:
        return _root
    root = Router(name="root")
    admin.router.message.filter(F.chat.type == "private", F.from_user.id.in_(owner_ids))
    admin.router.callback_query.filter(F.from_user.id.in_(owner_ids), F.data.startswith("a:"))
    root.include_router(admin.router)
    root.include_router(search.router)
    root.include_router(inline.router)
    root.include_router(private.router)
    root.include_router(group.router)
    _root = root
    return root
