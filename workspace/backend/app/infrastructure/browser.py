"""The browser provider (Browser Fabric, or local Playwright) behind Browser's lifecycle operations."""

from app.browser import BrowserManager, connect_session
from app.business.browser import BrowserPage, OpenedSession, UnsafeTarget
from app.net_security import UnsafeURLError


class ManagedBrowser:
    """Each call uses the worker's BrowserManager as it is at that call."""

    async def open(self, tab_id, url, provider_context, key) -> OpenedSession:
        try:
            result = await BrowserManager.get().open_tab(tab_id, url, bb_context_id=provider_context, api_key=key)
        except UnsafeURLError as refused:
            raise UnsafeTarget(str(refused), refused.code) from refused
        return OpenedSession(result.get("url"), result.get("title"), tuple(result.get("warnings") or ()),
                             result.get("session_id"), result.get("live_url"))

    async def close(self, tab_id, session_id, key):
        return await BrowserManager.get().close_tab(tab_id, session_id_hint=session_id, api_key=key)

    async def create_context(self, session_id, tab_id) -> str:
        return await BrowserManager.get().create_bb_context(session_id=session_id, tab_id=tab_id)

    async def reconnect(self, tab_id, session_id, key) -> None:
        await BrowserManager.get().reconnect(tab_id, session_id, api_key=key)

    async def connect(self, tab_id, session_id, key) -> BrowserPage | None:
        page = await connect_session(BrowserManager.get(), tab_id, session_id, key)
        return None if page is None else BrowserPage(page["url"], page["title"])

    def is_cloud(self, key) -> bool:
        return BrowserManager.get().is_cloud_for(key)

    def forget(self, tab_id) -> None:
        manager = BrowserManager.get()
        manager._sessions.pop(tab_id, None)
        manager._live_urls.pop(tab_id, None)
        manager._tab_keys.pop(tab_id, None)
