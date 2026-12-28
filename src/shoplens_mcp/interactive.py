"""Opt-in same-session human login: one headed browser and one context for login and tools.

A human logs in in a login tab of the very context that later serves search,
detail and screenshot calls. Nothing is read from or written to a state file;
the login lives only in this browser process.

Lifecycle (see README "互動式同一工作階段登入"):

* ``begin_login()`` launches the headed browser if needed (plus a blank keeper
  tab so the browser outlives the login tab) and opens exactly one login tab.
  While the browser starts or the login tab is open, tools are refused with
  ``login_in_progress`` and never touch a page.
* Handback is intentional: the human closes the login tab (or the caller
  calls ``handback()``). The session then runs a protected read (a search that
  must show product cards with no login modal on top) and reports the result.
* No idle teardown, no state-file relaunch, no automatic relaunch: if the
  browser disconnects, every call fails with ``session_lost`` until an explicit
  ``begin_login()`` starts a new browser.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .browser import BrowserSession, ContextHook
from .config import Settings
from .errors import ShopLensError
from .taobao import is_login_nav_allowed

log = logging.getLogger("shoplens_mcp")

LOGIN_URL = "https://login.taobao.com/"

# Applied at launch, before any page exists.
LOGIN_SAFE_PREFS: dict[str, Any] = {
    "security.webauth.webauthn": False,
    "security.webauth.webauthn_enable_softtoken": False,
    "security.webauth.webauthn_enable_usbtoken": False,
    "security.webauthn.enable_conditional_mediation": False,
    "security.webauthn.enable_macos_passkeys": False,
    "signon.rememberSignons": False,
    "signon.autofillForms": False,
}

# Context init script: runs before page scripts in every page, popup and frame.
WEBAUTHN_OFF_JS = r"""
(() => {
  const deny = () => Promise.reject(new DOMException('WebAuthn is disabled', 'NotAllowedError'));
  try {
    const c = navigator.credentials;
    if (c) for (const k of ['create', 'get', 'store', 'preventSilentAccess']) {
      try { Object.defineProperty(c, k, { value: deny, configurable: false, writable: false }); } catch (e) {}
    }
  } catch (e) {}
  for (const k of ['PublicKeyCredential', 'AuthenticatorResponse', 'AuthenticatorAttestationResponse',
                   'AuthenticatorAssertionResponse']) {
    try { Object.defineProperty(window, k, { value: undefined, configurable: false, writable: false }); } catch (e) {}
  }
})();
"""

# Tools are refused in these states without touching any page.
_BLOCKING = {"stopped", "starting", "login_in_progress", "session_lost", "browser_unavailable"}
_VERIFIED = {"logged_in", "login_required", "expired", "challenge", "unknown"}

MESSAGES = {
    "stopped": "互動式工作階段尚未啟動。請呼叫 start_login。",
    "starting": "正在啟動瀏覽器與登入分頁。",
    "login_in_progress": "請在瀏覽器的登入分頁完成登入，完成後關閉登入分頁以交回控制。",
    "verifying": "登入分頁已關閉，正在以受保護的搜尋頁確認登入。",
    "logged_in": "已確認：同一工作階段的搜尋頁載入了商品卡片，且沒有登入彈窗。這是當下的確認，不保證之後不會過期。",
    "login_required": "確認結果：仍需要登入。請呼叫 start_login 在同一工作階段重試。",
    "expired": "先前已確認登入，但之後的請求被要求登入（可能已過期）。請呼叫 start_login 在同一工作階段重試。",
    "challenge": "確認時出現人機驗證。本工具不會處理驗證；可呼叫 start_login 讓你人工處理後再交回。",
    "unknown": "無法確認登入狀態（頁面無法判讀、逾時或沒有結果）。",
    "session_lost": "瀏覽器工作階段已中斷，登入狀態已遺失。請呼叫 start_login 重新開始。",
    "browser_unavailable": "無法啟動有視窗的瀏覽器（需要圖形介面與已安裝的 Camoucat）。",
}


class InteractiveSession(BrowserSession):
    """A headed browser whose single context is shared by the login tab and all tools."""

    interactive = True

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        headless: bool = False,
        executable: str | None = None,
        launch_overrides: dict[str, Any] | None = None,
        context_hook: ContextHook | None = None,
    ) -> None:
        overrides = dict(launch_overrides or {})
        overrides["firefox_user_prefs"] = {**overrides.get("firefox_user_prefs", {}), **LOGIN_SAFE_PREFS}
        super().__init__(
            dataclasses.replace(settings or Settings.from_env(), headless=headless),
            context_hook=context_hook,
            executable=executable,
            launch_overrides=overrides,
            use_state=False,
        )
        self._state = "stopped"
        self._reason: str | None = None
        self._verified_at: float | None = None
        self._login_page: Any = None
        self._keeper: Any = None
        self._login_lock = asyncio.Lock()
        self._handback = asyncio.Event()
        self._handback.set()
        self._verifier: Callable[[], Awaitable[dict]] | None = None
        self._tasks: set[asyncio.Task] = set()
        self._closing = False
        self.blocked_navigations = 0

    # ------------------------------------------------------------------ public API

    @property
    def login_page(self) -> Any:
        """The open login tab (a Playwright Page), or None."""
        return self._login_page if self._login_open() else None

    @property
    def auth_state(self) -> str:
        return self._state

    def bind_verifier(self, verifier: Callable[[], Awaitable[dict]]) -> None:
        """The protected read run after handback; TaobaoProvider binds its own."""
        self._verifier = verifier

    def status(self) -> dict:
        st = self._state
        logged_in = True if st == "logged_in" else False if st in ("login_required", "expired") else None
        verified = self._verified_at is not None and st in _VERIFIED
        return {
            "ok": True,
            "mode": "interactive",
            "auth": st,
            "logged_in": logged_in,
            "verified_live": verified,
            "verified_age_s": int(time.time() - self._verified_at) if verified else None,
            "login_tab_open": self._login_open(),
            "reason": self._reason,
            "message": MESSAGES[st],
        }

    async def begin_login(self) -> dict:
        """Open the one login tab (launching the browser if needed) and return at once.

        Repeated or concurrent calls while a login tab is open only bring it to
        the front. Tool pages still open are allowed to finish first.
        """
        async with self._login_lock:
            if self._login_open():
                with contextlib.suppress(Exception):
                    await self._login_page.bring_to_front()
                return self.status()
            async with self._lock:
                fresh = not self._alive()
                self._set("starting" if fresh else "login_in_progress", None)
                self._handback.clear()
            await self._drain()
            try:
                async with self._lock:
                    if fresh:
                        await self._teardown_locked()
                        await self._launch()
                        self._keeper = await self._context.new_page()
                    login = await self._context.new_page()
                    self._login_page = login
                    self._set("login_in_progress", None)
                    login.on("close", lambda _p, page=login: self._login_closed(page))
            except ShopLensError as err:
                self._fail_start("browser_unavailable" if err.status == "browser_unavailable" else "session_lost",
                                 err.reason)
                return self.status()
            except Exception as exc:
                log.warning("interactive login setup failed (%s)", type(exc).__name__)
                self._fail_start("session_lost", "login_setup_failed")
                return self.status()
        with contextlib.suppress(Exception):
            # A failed load leaves the tab open; the human can reload it.
            await login.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=self.settings.nav_timeout_s * 1000)
        with contextlib.suppress(Exception):
            await login.bring_to_front()
        return self.status()

    async def wait_handback(self, timeout: float | None = None) -> dict:
        """Wait until the login tab is closed and the protected read has finished."""
        if not self._handback.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._handback.wait(), timeout)
        return self.status()

    async def handback(self, timeout: float | None = None) -> dict:
        """Close the login tab on the human's behalf, then wait like wait_handback()."""
        page = self._login_page
        if page is not None:
            with contextlib.suppress(Exception):
                await page.close()
        return await self.wait_handback(timeout)

    async def verify(self) -> dict:
        """Repeat the protected read now (refused while starting, logging in or lost)."""
        if self._state not in _BLOCKING and self._state != "verifying":
            await self._run_verify()
        return self.status()

    async def close(self) -> None:
        self._closing = True
        try:
            tasks = list(self._tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._login_page = self._keeper = None
            await super().close()
        finally:
            self._set("stopped", "session_closed")
            self._verified_at = None
            self._handback.set()
            self._closing = False

    # ------------------------------------------------- BrowserSession overrides

    def _on_activity(self) -> None:
        self._raise_if_blocked()  # no idle timer in this mode

    def _on_idle(self) -> None:
        pass  # never tear down on idle: the login lives only in this browser

    async def _ensure_context_locked(self) -> Any:
        self._raise_if_blocked()
        if not self._alive():
            self._lose("browser_disconnected")
            raise ShopLensError("session_lost", "browser_disconnected")
        return self._context  # never relaunched implicitly

    async def _setup_context(self, browser: Any, context: Any) -> None:
        await context.add_init_script(script=WEBAUTHN_OFF_JS)
        # Registered after any test hook, so it runs first and falls back to it.
        await context.route("**/*", self._route_guard)
        context.on("request", self._on_request)
        browser.on("disconnected", lambda *_: self._on_disconnect())

    def translate_error(self, err: ShopLensError) -> ShopLensError:
        if err.status == "login_required" and self._state == "logged_in":
            self._set("expired", "tool_saw_login_required")
        if err.status not in ("session_lost", "login_in_progress") and self._browser is not None and not self._alive():
            self._lose("browser_disconnected")
            return ShopLensError("session_lost", "browser_disconnected")
        return err

    # ------------------------------------------------------------------ internals

    def _set(self, state: str, reason: str | None) -> None:
        self._state, self._reason = state, reason

    def _lose(self, reason: str) -> None:
        if not self._closing:
            self._set("session_lost", reason)
            self._verified_at = None

    def _fail_start(self, state: str, reason: str) -> None:
        self._set(state, reason)
        self._login_page = None
        self._handback.set()

    def _alive(self) -> bool:
        return self._context is not None and self._browser is not None and self._browser.is_connected()

    def _login_open(self) -> bool:
        page = self._login_page
        if page is None:
            return False
        try:
            return not page.is_closed()
        except Exception:
            return False

    def _raise_if_blocked(self) -> None:
        st = self._state
        if st == "starting":
            raise ShopLensError("login_in_progress", "session_starting")
        if st == "login_in_progress":
            raise ShopLensError("login_in_progress", "login_tab_open")
        if st == "browser_unavailable":
            raise ShopLensError("browser_unavailable", self._reason or "launch_failed")
        if st in ("stopped", "session_lost"):
            raise ShopLensError("session_lost", self._reason or "session_not_started")

    async def _drain(self) -> None:
        # New tool pages are already refused; let the ones in flight finish (each has a call timeout).
        deadline = time.monotonic() + self.settings.call_timeout_s + 5
        while self._open_pages and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _login_closed(self, page: Any) -> None:
        if page is not self._login_page:
            return
        self._login_page = None
        if not self._closing:
            self._spawn(self._after_handback())

    async def _after_handback(self) -> None:
        try:
            if not self._alive():
                self._lose("browser_disconnected")
                return
            await self._run_verify()
        finally:
            self._handback.set()

    async def _run_verify(self) -> None:
        self._set("verifying", None)
        if self._verifier is None:
            self._set("unknown", "no_verifier")
            return
        try:
            result = await self._verifier()
        except ShopLensError as err:
            if err.status == "session_lost":
                self._lose(err.reason)
            else:
                self._set("unknown", f"verify_{err.status}")
                self._verified_at = time.time()
            return
        live = result.get("live_status")
        state = {"ok": "logged_in", "login_required": "login_required", "challenge": "challenge"}.get(live, "unknown")
        self._set(state, None if state == "logged_in" else f"verify_{live}")
        self._verified_at = time.time()

    def _on_disconnect(self) -> None:
        if self._closing:
            return
        self._lose("browser_disconnected")
        self._login_page = None
        self._handback.set()

    async def _route_guard(self, route: Any, request: Any) -> None:
        main = False
        try:
            if request.is_navigation_request():
                try:
                    main = request.frame.parent_frame is None
                except Exception:
                    main = True  # unknown frame: fail closed
        except Exception:
            main = False
        try:
            if main and not is_login_nav_allowed(request.url):
                self.blocked_navigations += 1
                await route.abort("blockedbyclient")
            else:
                await route.fallback()
        except Exception:
            pass  # page closed or request already handled

    def _on_request(self, request: Any) -> None:
        # HTTP redirects are followed without consulting routes: close a tab redirected off the allowlist.
        try:
            if request.redirected_from is None or not request.is_navigation_request():
                return
            frame = request.frame
            if frame.parent_frame is not None or is_login_nav_allowed(request.url):
                return
            page = frame.page
        except Exception:
            return
        self.blocked_navigations += 1
        self._spawn(_quiet_close(page))


async def _quiet_close(page: Any) -> None:
    with contextlib.suppress(Exception):
        await page.close()
