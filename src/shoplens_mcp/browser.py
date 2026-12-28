"""One lazily launched Camoucat browser shared by concurrent tool calls."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from .config import Settings, load_state, resolve_browser_executable, state_path
from .errors import ShopLensError

log = logging.getLogger("shoplens_mcp")

ContextHook = Callable[[Any], Awaitable[None]]


class BrowserSession:
    """Owns the browser and one context; hands out short-lived pages.

    * at most `max_pages` pages at once; extra callers queue, then get `busy`
    * the browser is relaunched if it disconnects, and closed when idle
    * every page is closed when its call ends, also on timeout or cancellation
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        state_file: Path | None = None,
        context_hook: ContextHook | None = None,
        executable: str | None = None,
        launch_overrides: dict[str, Any] | None = None,
        use_state: bool = True,
    ) -> None:
        self.settings = settings or Settings.from_env()
        self.state_file = state_file
        self._context_hook = context_hook
        self._executable = executable
        self._launch_overrides = dict(launch_overrides or {})
        self._use_state = use_state
        self._launched_sig: tuple[int, int] | None = None
        self._lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(self.settings.max_pages)
        self._manager: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._active = 0
        self._idle_task: asyncio.Task | None = None

    @property
    def context(self) -> Any:
        return self._context

    async def _launch(self) -> Any:
        # Imported lazily so that offline paths (bad input, check_login) never touch it.
        from camoucat.async_api import AsyncCamoucat

        exe = self._executable or resolve_browser_executable()
        state = load_state(self.state_file or state_path()) if self._use_state else None
        manager = AsyncCamoucat(
            headless=self.settings.headless,
            executable_path=exe,
            telemetry=False,
            block_webrtc=True,
            **self._launch_overrides,
        )
        try:
            browser = await manager.__aenter__()
        except ShopLensError:
            raise
        except Exception as exc:
            log.warning("browser launch failed (%s)", type(exc).__name__)
            raise ShopLensError("browser_unavailable", "launch_failed") from None
        try:
            context = await browser.new_context(
                storage_state=state,
                accept_downloads=False,
                service_workers="block",
            )
            if self._context_hook is not None:
                await self._context_hook(context)
        except BaseException:
            with contextlib.suppress(Exception):
                await manager.__aexit__(None, None, None)
            raise
        self._manager, self._browser, self._context = manager, browser, context
        return context

    def _state_sig(self) -> tuple[int, int] | None:
        if not self._use_state:
            return None
        try:
            st = (self.state_file or state_path()).stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    async def _ensure_context(self) -> Any:
        async with self._lock:
            sig = self._state_sig()
            if self._context is not None and self._browser is not None and self._browser.is_connected():
                # A new login (state file changed) takes effect once no other page is open.
                if sig == self._launched_sig or self._context.pages:
                    return self._context
            await self._teardown_locked()
            context = await self._launch()
            self._launched_sig = sig
            return context

    async def _teardown_locked(self) -> None:
        manager, self._manager, self._browser, self._context = self._manager, None, None, None
        if manager is not None:
            with contextlib.suppress(Exception):
                await asyncio.shield(asyncio.wait_for(manager.__aexit__(None, None, None), 15))

    @contextlib.asynccontextmanager
    async def page(self) -> AsyncIterator[Any]:
        try:
            await asyncio.wait_for(self._sem.acquire(), self.settings.queue_timeout_s)
        except TimeoutError:
            raise ShopLensError("busy", "queue_timeout") from None
        self._active += 1
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        page = None
        try:
            context = await self._ensure_context()
            page = await context.new_page()
            yield page
        finally:
            if page is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(page.close(), 5)
            self._active -= 1
            self._sem.release()
            if self._active == 0:
                self._idle_task = asyncio.get_running_loop().create_task(self._idle_close())

    async def _idle_close(self) -> None:
        await asyncio.sleep(self.settings.idle_close_s)
        # Detach first: from here on nothing cancels this task, so a teardown is never abandoned.
        if self._idle_task is asyncio.current_task():
            self._idle_task = None
        async with self._lock:
            if self._active == 0:
                await self._teardown_locked()

    async def close(self) -> None:
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None
        async with self._lock:
            await self._teardown_locked()
