"""Opt-in same-session human login: one headed browser and one context for login and tools.

A human logs in in a login tab of the very context that later serves search,
detail and screenshot calls. Nothing is read from or written to a state file;
the login lives only in this browser process.

Lifecycle (see README "互動式同一工作階段登入"):

* ``begin_login()`` starts a new login *generation*: it launches the headed
  browser if needed (plus a blank keeper tab so the browser outlives the login
  tab) and opens exactly one login tab, in a task of its own, so cancelling a
  caller never cancels the opening and ``begin_login(wait=False)`` returns at once.
* From then until the handback has been verified, tools are refused with
  ``login_in_progress`` and never touch a page. Only the verifier's own read,
  holding a permit for the current generation, passes the gate.
* Handback is intentional: the human closes the login tab (or the caller calls
  ``handback()``). Leftover popups are closed, then a protected read (a search
  that must show product cards with no login modal on top) decides the state.
  A login tab closed by the navigation guard or by a crash is not a handback.
* Every verification result, handback signal and tab callback carries its
  generation; anything from an older generation (an earlier login, a session
  that disconnected or was closed) is discarded.
* No idle teardown, no state-file relaunch, no automatic relaunch or login: if
  the browser disconnects, every call fails with ``session_lost`` until an
  explicit ``begin_login()``.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .browser import BrowserSession, ContextHook
from .config import DEFAULT_PLATFORM, Settings
from .errors import ShopLensError
from .taobao import is_login_nav_allowed

log = logging.getLogger("shoplens_mcp")

LOGIN_URL = "https://login.taobao.com/member/login.jhtml"


def login_route(platform: str) -> tuple[str, Callable[[str], bool]]:
    """The login page and the main-frame navigation allowlist of a platform's login tab."""
    if platform == "shopee":
        from .shopee import LOGIN_URL as SHOPEE_LOGIN_URL
        from .shopee import is_login_nav_allowed as shopee_nav_allowed

        return SHOPEE_LOGIN_URL, shopee_nav_allowed
    return LOGIN_URL, is_login_nav_allowed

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

# Camoucat runs driver scripts in an isolated world unless they carry this prefix
# (and the browser was launched with main_world_eval=True).
MAIN_WORLD_PREFIX = "mw:"

# Context init script: runs in the main world before page scripts in every page, popup and frame.
#
# Compatibility policy: every direct navigator.credentials.{create,get,store,preventSilentAccess}
# call rejects with NotAllowedError, whatever the browser exposes. Where the browser
# exposes a CredentialsContainer, its methods are replaced by the denial. Where the
# disabled prefs remove navigator.credentials entirely (Camoucat), secure pages get a
# frozen deny-only stand-in, so sites see the standard rejection instead of a TypeError.
# The stand-in has no constructor, never reads its arguments and enables nothing.
WEBAUTHN_OFF_JS = r"""
(() => {
  const deny = () => Promise.reject(new DOMException('WebAuthn is disabled', 'NotAllowedError'));
  const METHODS = ['create', 'get', 'store', 'preventSilentAccess'];
  let c = null;
  try { c = navigator.credentials; } catch (e) {}
  if (c) {
    for (const k of METHODS) {
      try { Object.defineProperty(c, k, { value: deny, configurable: false, writable: false }); } catch (e) {}
    }
  } else if (window.isSecureContext === true) {
    const standIn = Object.freeze(Object.fromEntries(METHODS.map((k) => [k, deny])));
    try {
      Object.defineProperty(navigator, 'credentials', { value: standIn, configurable: false, enumerable: true,
                                                         writable: false });
    } catch (e) {
      try {
        Object.defineProperty(Object.getPrototypeOf(navigator), 'credentials',
                              { get: () => standIn, configurable: false, enumerable: true });
      } catch (e2) {}
    }
  }
  for (const k of ['PublicKeyCredential', 'AuthenticatorResponse', 'AuthenticatorAttestationResponse',
                   'AuthenticatorAssertionResponse']) {
    try { Object.defineProperty(window, k, { value: undefined, configurable: false, writable: false }); } catch (e) {}
  }
})();
"""

# Tools are refused in these states without touching any page ("verifying" admits the verifier only).
_BLOCKING = {"stopped", "starting", "login_in_progress", "session_lost", "browser_unavailable"}
_VERIFIED = {"logged_in", "login_required", "expired", "challenge", "unknown"}
_VERIFY_DETAIL_KEYS = ("search_status", "detail_status", "failed_step", "detail_has_price", "probe_host")

# Set only around the verifier call: (session id, generation) that may pass the "verifying" gate.
_VERIFY_PERMIT: contextvars.ContextVar[tuple[int, int] | None] = contextvars.ContextVar(
    "shoplens_verify_permit", default=None)

MESSAGES = {
    "stopped": "互動式工作階段尚未啟動。請呼叫 start_login。",
    "starting": "正在啟動瀏覽器與登入分頁。",
    "login_in_progress": "請在瀏覽器的登入分頁完成登入，完成後關閉登入分頁以交回控制。",
    "verifying": "登入分頁已關閉，正在以受保護的搜尋頁確認登入；確認完成前工具不會執行。",
    "logged_in": "已確認：同一工作階段搜尋到商品，並以其 HTTPS 網址開啟詳情頁驗證了相同商品 ID。這是當下的確認，不保證之後不會過期。",
    "unverified": "瀏覽器已開啟，但這次啟動後尚未確認登入。請呼叫 check_login(verify=true)；需要登入時呼叫 start_login。",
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
    mode = "interactive"
    drain_grace_s = 5.0  # beyond call_timeout_s, how long a login waits for tool pages in flight

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        headless: bool = False,
        executable: str | None = None,
        launch_overrides: dict[str, Any] | None = None,
        context_hook: ContextHook | None = None,
        platform: str = DEFAULT_PLATFORM,
    ) -> None:
        overrides = dict(launch_overrides or {})
        overrides["firefox_user_prefs"] = {**overrides.get("firefox_user_prefs", {}), **LOGIN_SAFE_PREFS}
        # Lets the "mw:" init script below run in the page's own world, where page scripts see it.
        # Nothing exposes evaluation to MCP; tool probes keep running in the isolated world.
        overrides["main_world_eval"] = True
        super().__init__(
            dataclasses.replace(settings or Settings.from_env(), headless=headless),
            context_hook=context_hook,
            executable=executable,
            launch_overrides=overrides,
            use_state=False,
            platform=platform,
        )
        self.login_url, self._login_nav_allowed = login_route(platform)
        self._state = "stopped"
        self._reason: str | None = None
        self._verified_at: float | None = None
        self._verification: dict | None = None  # search/detail outcome of the last verdict
        self._verify_task: asyncio.Future | None = None  # the explicit verify() in flight, if any
        self._verify_gen = -1
        self._verify_waiters = 0  # callers still waiting on _verify_task
        self._gen = 0
        self._login_page: Any = None
        self._login_end: str | None = None  # set when the login tab is closed by the guard or a crash
        self._keeper: Any = None
        self._tool_pages: set[Any] = set()
        self._opener: asyncio.Task | None = None
        self._opener_gen = -1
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
            "mode": self.mode,
            "auth": st,
            "logged_in": logged_in,
            "verified_live": verified,
            "verified_age_s": int(time.time() - self._verified_at) if verified else None,
            "login_tab_open": self._login_open(),
            # The last check's steps, also when it read no verdict (then verified_live is false).
            "verification": dict(self._verification) if st in _VERIFIED and self._verification else None,
            "reason": self._reason,
            "message": MESSAGES[st],
        }

    async def begin_login(self, wait: bool = True) -> dict:
        """Start a login (or bring the open login tab to the front) and return its status.

        The tab is opened by a task of its own; ``wait`` only decides whether this
        call waits for it. Calls while a login is starting join it; tool pages
        still open are allowed to finish before the login tab appears.
        """
        async with self._login_lock:
            if self._login_open():
                with contextlib.suppress(Exception):
                    await self._login_page.bring_to_front()
                return self.status()
            opener = self._opener
            if opener is None or opener.done() or self._opener_gen != self._gen:
                fresh = not self._alive()
                self._new_generation("starting" if fresh else "login_in_progress")
                self._opener_gen = self._gen
                opener = self._opener = self._spawn(self._open_login(self._gen, fresh))
        if wait:
            # shield: cancelling this caller must not cancel the login it joined.
            with contextlib.suppress(Exception):
                await asyncio.shield(opener)
        return self.status()

    async def wait_handback(self, timeout: float | None = None) -> dict:
        """Wait until this login has been handed back and verified (or has ended otherwise)."""
        event = self._handback
        if not event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), timeout)
        return self.status()

    async def handback(self, timeout: float | None = None) -> dict:
        """Close the login tab on the human's behalf, then wait like wait_handback()."""
        page = self._login_page
        if page is not None:
            with contextlib.suppress(Exception):
                await page.close()
        return await self.wait_handback(timeout)

    async def verify(self) -> dict:
        """Repeat the protected read now: an explicit refresh, never served from a cache.

        Refused while starting, logging in or lost. Concurrent calls share the one check in
        flight (single flight) instead of each sending their own traffic.
        """
        task = self._verify_task
        if task is not None and not task.done() and task.cancelling():
            # The check is being cancelled (its last waiter left) and is still unwinding, e.g.
            # closing its page: joining would only hand this caller that cancellation.
            return self.status()
        if task is None or task.done() or self._verify_gen != self._gen:
            if self._state in _BLOCKING or self._state == "verifying":
                return self.status()
            task = self._verify_task = asyncio.ensure_future(self._run_verify(self._gen))
            self._verify_gen = self._gen
            self._verify_waiters = 0
        # Every caller, the starter included, is one waiter of this task; a caller that leaves
        # only removes itself, and the check is cancelled when its last waiter has left.
        self._verify_waiters += 1
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task is self._verify_task:
                self._verify_waiters -= 1
                if self._verify_waiters == 0 and not task.done():
                    task.cancel()  # nobody waits any more: _run_verify restores the previous state
                    with contextlib.suppress(BaseException):
                        await task
            raise
        except Exception:
            pass  # the outcome is recorded in the session state
        else:
            if task is self._verify_task:
                self._verify_waiters -= 1
        return self.status()

    async def close(self) -> None:
        self._closing = True
        self._gen += 1  # everything still running belongs to a finished generation
        try:
            tasks = list(self._tasks)
            verify_task = self._verify_task
            if verify_task is not None and not verify_task.done():
                tasks.append(verify_task)  # an explicit verify() still running or unwinding
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._verify_waiters = 0
            self._login_page = self._keeper = None
            self._tool_pages.clear()
            await super().close()
        finally:
            self._set("stopped", "session_closed")
            self._verified_at = None
            self._handback.set()
            self._closing = False

    # ------------------------------------------------- BrowserSession overrides

    def _before_queue(self) -> None:
        self._raise_if_blocked()  # refuse at once, even when every page slot is busy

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

    async def _open_page(self) -> Any:
        page = await super()._open_page()
        self._tool_pages.add(page)
        with contextlib.suppress(Exception):
            page.on("close", lambda _p: self._tool_pages.discard(page))
        return page

    async def _setup_context(self, browser: Any, context: Any) -> None:
        await context.add_init_script(script=MAIN_WORLD_PREFIX + WEBAUTHN_OFF_JS)
        # Registered after any test hook, so it runs first and falls back to it.
        await context.route("**/*", self._route_guard)
        context.on("request", self._on_request)
        browser.on("disconnected", lambda *_: self._on_disconnect())

    def translate_error(self, err: ShopLensError) -> ShopLensError:
        if err.status == "login_required":
            # Never keep reporting a login that a tool has just seen fail.
            if self._state == "logged_in":
                self._set("expired", "tool_saw_login_required")
            elif self._state == "unverified":
                self._set("login_required", "tool_saw_login_required")
        if err.status not in ("session_lost", "login_in_progress") and self._browser is not None and not self._alive():
            self._on_disconnect()
            return ShopLensError("session_lost", "browser_disconnected")
        return err

    # ------------------------------------------------------------------ internals

    def _set(self, state: str, reason: str | None) -> None:
        self._state, self._reason = state, reason

    def _new_generation(self, state: str) -> None:
        self._gen += 1
        self._handback.set()  # wake waiters of the previous generation; they see the new status
        self._handback = asyncio.Event()
        self._login_end = None
        self._verified_at = None  # a new login has not been verified yet
        self._verification = None
        self._set(state, None)

    def _end_login(self, state: str, reason: str | None) -> None:
        """This generation's login is over without a (successful) protected read."""
        self._set(state, reason)
        self._login_page = None
        self._handback.set()

    def _lose(self, reason: str) -> None:
        if not self._closing:
            self._set("session_lost", reason)
            self._verified_at = None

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
        if st == "verifying" and _VERIFY_PERMIT.get() != (id(self), self._gen):
            raise ShopLensError("login_in_progress", "verifying")
        if st == "browser_unavailable":
            raise ShopLensError("browser_unavailable", self._reason or "launch_failed")
        if st in ("stopped", "session_lost"):
            raise ShopLensError("session_lost", self._reason or "session_not_started")

    async def _acquire_drained(self) -> bool:
        """Hold _lock with no tool page open, or give up (False, lock not held) at the deadline.

        New tool pages are already refused. A call that passed the gate earlier may be
        inside new_page() holding _lock with the page not yet counted, so the count is
        re-checked under the lock, and draining resumes if it is not zero.
        """
        deadline = time.monotonic() + self.settings.call_timeout_s + self.drain_grace_s
        while True:
            while self._open_pages and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            await self._lock.acquire()
            if self._open_pages == 0:
                return True
            self._lock.release()
            if time.monotonic() >= deadline:
                return False

    def _spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro, context=contextvars.Context())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _open_login(self, gen: int, fresh: bool) -> None:
        login = None
        try:
            if not await self._acquire_drained():
                # Fail closed: never open the login tab next to a tool page.
                if gen == self._gen:
                    self._end_login("unknown" if self._alive() else "session_lost", "tool_pages_still_open")
                return
            try:
                if gen != self._gen:
                    return
                if fresh:
                    await self._launch_fresh()
                login = await self._context.new_page()
                if gen != self._gen:
                    await _quiet_close(login)
                    return
                self._login_page = login
                self._set("login_in_progress", None)
                login.on("close", lambda _p, page=login, g=gen: self._login_closed(page, g))
                login.on("crash", lambda _p, page=login, g=gen: self._login_crashed(page, g))
            finally:
                self._lock.release()
        except ShopLensError as err:
            if gen == self._gen:
                self._end_login("browser_unavailable" if err.status == "browser_unavailable" else "session_lost",
                                err.reason)
            return
        except BaseException as exc:
            if gen == self._gen and not self._closing:
                cancelled = isinstance(exc, asyncio.CancelledError)
                if login is not None:
                    await _quiet_close(login)
                self._end_login("unknown" if self._alive() else "session_lost",
                                "login_start_cancelled" if cancelled else "login_setup_failed")
            if isinstance(exc, asyncio.CancelledError):
                raise
            log.warning("interactive login setup failed (%s)", type(exc).__name__)
            return
        with contextlib.suppress(Exception):
            # A failed load leaves the tab open; the human can reload it.
            await login.goto(self.login_url, wait_until="domcontentloaded", timeout=self.settings.nav_timeout_s * 1000)
        with contextlib.suppress(Exception):
            await login.bring_to_front()

    async def _launch_fresh(self) -> None:
        """Launch a new browser and its keeper tab (caller holds _lock)."""
        await self._teardown_locked()
        await self._launch()
        self._keeper = await self._context.new_page()

    def _login_crashed(self, page: Any, gen: int) -> None:
        if gen == self._gen and page is self._login_page:
            self._login_end = "login_tab_crashed"
            self._spawn(_quiet_close(page))

    def _login_closed(self, page: Any, gen: int) -> None:
        if gen != self._gen or page is not self._login_page or self._closing:
            return
        self._login_page = None
        if self._login_end is not None:
            # Closed by the navigation guard or after a crash: not the human handing back.
            self._end_login("unknown", self._login_end)
            self._spawn(self._close_extra_pages())
            return
        self._set("verifying", None)  # tools stay gated from this instant
        self._spawn(self._after_handback(gen))

    async def _close_extra_pages(self) -> None:
        # Popups or tabs left over from the login flow must not keep running while tools do.
        context = self._context
        for page in list(context.pages) if context is not None else []:
            if page is not self._keeper and page not in self._tool_pages:
                await _quiet_close(page)

    async def _after_handback(self, gen: int) -> None:
        try:
            if not self._alive():
                self._on_disconnect()
                return
            await self._close_extra_pages()
            if gen == self._gen:
                await self._run_verify(gen)
        finally:
            if gen == self._gen:
                self._handback.set()

    async def _run_verify(self, gen: int) -> None:
        previous = (self._state, self._reason)
        self._set("verifying", None)
        if self._verifier is None:
            self._set("unknown", "no_verifier")
            return
        token = _VERIFY_PERMIT.set((id(self), gen))
        try:
            result = await self._verifier()
        except ShopLensError as err:
            if gen == self._gen and self._state == "verifying":
                if err.status == "session_lost":
                    self._lose(err.reason)
                else:
                    self._set("unknown", f"verify_{err.status}")
                    self._verified_at = None  # no verdict was read
            return
        except BaseException:
            # Cancelled (e.g. the client dropped check_login): never leave "verifying" behind.
            if gen == self._gen and self._state == "verifying":
                self._set(*previous)
            raise
        finally:
            _VERIFY_PERMIT.reset(token)
        if gen != self._gen or self._state != "verifying":
            return  # stale: a new login, a disconnect or a close happened meanwhile
        result = result if isinstance(result, dict) else {}
        live = result.get("live_status")
        state = {"ok": "logged_in", "login_required": "login_required", "challenge": "challenge"}.get(live, "unknown")
        step = result.get("failed_step") if result.get("failed_step") in ("search", "detail") else None
        reason = f"verify_{step}_{live}" if step else f"verify_{live}"
        self._set(state, None if state == "logged_in" else reason)
        self._verification = {k: result.get(k) for k in _VERIFY_DETAIL_KEYS if k in result} or None
        # Only a verdict read from the site is a verification; "unknown" (load failure, timeout,
        # unreadable page) keeps the failed step but is not stamped as confirmed.
        self._verified_at = time.time() if state != "unknown" else None

    def _on_disconnect(self) -> None:
        if self._closing:
            return
        self._gen += 1  # results of anything still running are void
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
            if main and not self._login_nav_allowed(request.url):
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
            if self._login_nav_allowed(request.url):
                return
        except Exception:
            return
        try:
            frame = request.frame
            if frame.parent_frame is not None:
                return
            page = frame.page
        except Exception:
            page = None  # unknown frame: fail closed below
        self.blocked_navigations += 1
        if page is None:
            # Cannot tell which tab: end the login flow (login tab and its popups); tool pages and
            # the keeper are kept, and tool pages are guarded by their own page-level checks.
            if self._login_page is not None:
                self._login_end = "login_tab_left_allowlist"
            self._spawn(self._close_extra_pages())
            return
        if page is self._login_page:
            self._login_end = "login_tab_left_allowlist"
        self._spawn(_quiet_close(page))


class LoginNavGuard:
    """For a state-file login (`shoplens-mcp login --platform shopee`): the same main-frame
    allowlist and WebAuthn denial the interactive login tab gets.

    Main-frame navigations off the allowlist (any tab or popup of the context) are aborted;
    a tab that an HTTP redirect took off the allowlist is closed and `left_allowlist` set,
    so the caller refuses to save. Needs a launch with main_world_eval=True.
    """

    def __init__(self, allowed: Callable[[str], bool]) -> None:
        self._allowed = allowed
        self.blocked = 0
        self.left_allowlist = False

    async def install(self, context: Any) -> None:
        await context.add_init_script(script=MAIN_WORLD_PREFIX + WEBAUTHN_OFF_JS)
        await context.route("**/*", self._route)
        context.on("request", self._on_request)

    async def _route(self, route: Any, request: Any) -> None:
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
            if main and not self._allowed(request.url):
                self.blocked += 1
                await route.abort("blockedbyclient")
            else:
                await route.fallback()
        except Exception:
            pass

    def _on_request(self, request: Any) -> None:
        try:
            if request.redirected_from is None or not request.is_navigation_request() or self._allowed(request.url):
                return
            if request.frame.parent_frame is not None:
                return
            page = request.frame.page
        except Exception:
            page = None
        self.blocked += 1
        self.left_allowlist = True
        if page is not None:
            asyncio.ensure_future(_quiet_close(page))


async def _quiet_close(page: Any) -> None:
    with contextlib.suppress(Exception):
        await page.close()
