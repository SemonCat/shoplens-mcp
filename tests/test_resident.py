"""Resident daemon: private files, singleton, persistent launch, socket MCP, reconnects, shutdown.

Offline: the browser is faked (no Camoucat launch, no network); only a private local Unix
socket in a temporary directory is used.
"""

import asyncio
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from mcp import StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp import ClientSession

from shoplens_mcp import server
from shoplens_mcp.config import Settings
from shoplens_mcp.errors import ShopLensError
from shoplens_mcp.resident import (
    IN_MAX,
    ResidentDaemon,
    ResidentError,
    ResidentPaths,
    ResidentSession,
    acquire_singleton,
    ensure_private_dir,
    remove_stale_socket,
    resident_client,
    resident_paths,
    running_pid,
)
from shoplens_mcp.taobao import TaobaoProvider, classify_detail, classify_search
from test_interactive_session import FakePage, install_fake_launch

pytestmark = pytest.mark.skipif(os.name != "posix", reason="resident mode is POSIX only")

SETTINGS = Settings(max_pages=2, call_timeout_s=5, queue_timeout_s=2, idle_close_s=0.05)
SEARCH = {"search": {"items": [
    {"href": "https://detail.tmall.com/item.htm?id=600000000002&spm=x", "title": "合成商品 B"},
    {"href": "https://item.taobao.com/item.htm?id=600000000001", "title": "合成商品 A"},
]}}


class StubProvider(TaobaoProvider):
    """Real gates, verification and output shaping; synthetic page results."""

    def __init__(self, session):
        super().__init__(session)
        self.detail_outcome = None
        self.search_block = None

    async def _search(self, query, limit):
        async with self.session.page():
            if self.search_block is not None:
                await self.search_block.wait()
            return classify_search(SEARCH, limit)

    async def _detail(self, ref):
        async with self.session.page():
            if self.detail_outcome is not None:
                raise self.detail_outcome
            probe = {"url": ref.url, "detail": {"title": "合成商品", "price_text": "¥9.90", "image": "",
                                               "shop": "合成店", "canonical": ref.url, "og_url": ""}}
            return classify_detail(probe, ref)


@pytest.fixture
def root():
    base = tempfile.mkdtemp(prefix="sl", dir="/tmp")  # short: Unix socket paths are limited
    try:
        yield Path(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def mcp_globals():
    saved = (server._provider, server._interactive, server._resident, server.mcp._mcp_server.instructions)
    yield
    server._provider, server._interactive, server._resident, server.mcp._mcp_server.instructions = saved
    server.mcp._tool_manager._tools.pop("start_login", None)


def make_daemon(root: Path):
    paths = ResidentPaths(root / "shoplens-mcp" / "resident")
    session = ResidentSession(paths.profile, SETTINGS, headless=True)
    install_fake_launch(session)
    provider = StubProvider(session)
    return ResidentDaemon(session, provider, paths), session, provider


async def call(paths, tool, args=None):
    async with resident_client(paths) as client:
        return await client.call_tool(tool, args or {})


# ---------------------------------------------------------------- private files


def test_paths_are_fixed_under_the_state_dir(monkeypatch, root):
    monkeypatch.setenv("XDG_STATE_HOME", str(root))
    paths = resident_paths()
    assert paths.root == root / "shoplens-mcp" / "resident"
    assert (paths.profile.name, paths.socket.name, paths.lock.name) == ("profile", "sock", "lock")


def test_private_dir_is_owner_only_and_refuses_symlinks(root):
    loose = root / "loose"
    loose.mkdir(mode=0o755)
    os.chmod(loose, 0o755)
    assert stat.S_IMODE(os.lstat(ensure_private_dir(loose)).st_mode) == 0o700
    (root / "link").symlink_to(loose)
    with pytest.raises(ResidentError) as exc:
        ensure_private_dir(root / "link")
    assert exc.value.code == "unsafe_path"


def test_singleton_lock_is_exclusive_and_records_the_pid(root):
    lock = root / "lock"
    fd = acquire_singleton(lock)
    try:
        assert running_pid(lock) == os.getpid()
        assert stat.S_IMODE(os.stat(lock).st_mode) == 0o600
        with pytest.raises(ResidentError) as exc:
            acquire_singleton(lock)
        assert exc.value.code == "already_running"
    finally:
        os.close(fd)
    assert running_pid(lock) is None  # released: a stale pid in the file means nothing
    (root / "evil").symlink_to(lock)
    with pytest.raises(ResidentError):
        acquire_singleton(root / "evil")


def test_stale_socket_is_removed_but_other_files_are_not(root):
    path = root / "sock"
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(path))
    s.close()  # left behind, as after a crash
    remove_stale_socket(path)
    assert not path.exists()
    path.write_text("not a socket")
    with pytest.raises(ResidentError) as exc:
        remove_stale_socket(path)
    assert exc.value.code == "socket_path_occupied" and path.exists()
    path.unlink()
    path.symlink_to(root / "elsewhere")
    with pytest.raises(ResidentError):
        remove_stale_socket(path)


# ----------------------------------------------------------- persistent launch


class FakePersistentContext:
    def __init__(self):
        self.pages, self.closed, self.handlers, self.init_scripts, self.routes = [], False, [], [], []
        self.browser = None
        self.pages = [FakePage(self), FakePage(self)]  # what the persistent launch itself opened

    def on(self, event, cb):
        if event == "close":
            self.handlers.append(cb)

    async def new_page(self):
        page = FakePage(self)
        self.pages.append(page)
        return page

    async def add_init_script(self, script):
        self.init_scripts.append(script)

    async def route(self, pattern, handler):
        self.routes.append(handler)

    async def close(self):
        self.closed = True
        for cb in self.handlers:
            cb(self)


class FakeCamoucat:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs, self.context, self.exited = kwargs, FakePersistentContext(), False
        FakeCamoucat.instances.append(self)

    async def __aenter__(self):
        return self.context

    async def __aexit__(self, *args):
        self.exited = True
        self.context.closed = True


async def test_persistent_profile_launch_is_guarded_and_opens_no_login(monkeypatch, root):
    import camoucat.async_api

    monkeypatch.setattr(camoucat.async_api, "AsyncCamoucat", FakeCamoucat)
    FakeCamoucat.instances.clear()
    profile = root / "profile"
    session = ResidentSession(profile, SETTINGS, executable="/nonexistent/browser")
    status = await session.open_browser()
    kw = FakeCamoucat.instances[0].kwargs
    assert kw["persistent_context"] is True and kw["user_data_dir"] == str(profile)
    assert (kw["service_workers"], kw["accept_downloads"], kw["telemetry"]) == ("block", False, False)
    assert kw["main_world_eval"] is True and kw["headless"] is False
    prefs = kw["firefox_user_prefs"]
    assert prefs["security.webauth.webauthn"] is False and prefs["browser.sessionstore.resume_from_crash"] is False
    assert "storage_state" not in kw  # no state file is ever imported
    assert stat.S_IMODE(os.lstat(profile).st_mode) == 0o700
    ctx = session.context
    assert ctx.init_scripts[0].startswith("mw:") and ctx.routes  # guard installed before any tool page
    assert (status["auth"], status["mode"], status["login_tab_open"]) == ("unverified", "resident", False)
    assert ctx.pages == [session._keeper]  # the first restored page kept as keeper, the rest closed
    assert session.login_page is None

    await ctx.close()  # the browser goes away (crash, window closed)
    assert session.status()["auth"] == "session_lost"
    with pytest.raises(ShopLensError) as exc:
        async with session.page():
            pass
    assert exc.value.status == "session_lost" and len(FakeCamoucat.instances) == 1  # no silent relaunch
    await session.close()


# ------------------------------------------------------------------- the daemon


async def test_two_clients_share_one_context_across_disconnects(root, mcp_globals):
    daemon, session, _ = make_daemon(root)
    status = await daemon.start()
    try:
        assert status["auth"] == "unverified" and session.login_page is None  # no login popup at startup
        assert stat.S_IMODE(os.lstat(daemon.paths.socket).st_mode) == 0o600
        context, manager = session.context, session._manager

        async with resident_client(daemon.paths) as c1:
            tools = {t.name for t in (await c1.list_tools()).tools}
            assert tools == {"check_login", "search_products", "get_product_detail", "take_screenshot", "start_login"}
            res = await c1.call_tool("check_login", {})
            assert (res.structuredContent["auth"], res.structuredContent["mode"]) == ("unverified", "resident")
            res = await c1.call_tool("check_login", {"verify": True})
            st = res.structuredContent
            assert (st["auth"], st["logged_in"], st["verified_live"]) == ("logged_in", True, True)
            assert st["verification"]["probe_host"] == "detail.tmall.com"  # the exact Tmall candidate URL

        await asyncio.sleep(0.2)  # idle_close_s is 0.05: nothing may tear down
        assert session.context is context and session._manager is manager and not manager.ctx.closed
        async with resident_client(daemon.paths) as c2:  # a new client finds the same verified browser
            res = await c2.call_tool("check_login", {})
            assert res.structuredContent["auth"] == "logged_in"
            res = await c2.call_tool("search_products", {"query": "合成", "limit": 2})
            assert res.structuredContent["candidates"][0]["app_url"].startswith("taobao://")
        assert context.pages == [session._keeper]  # only tool tabs were closed
    finally:
        await daemon.stop()


async def test_login_wall_after_verification_never_leaves_logged_in(root, mcp_globals):
    daemon, session, provider = make_daemon(root)
    await daemon.start()
    try:
        assert (await call(daemon.paths, "check_login", {"verify": True})).structuredContent["auth"] == "logged_in"
        provider.detail_outcome = ShopLensError("login_required", "redirect_login")
        res = await call(daemon.paths, "get_product_detail", {"item": "https://detail.tmall.com/item.htm?id=600000000002"})
        assert res.isError and res.structuredContent["status"] == "login_required"
        st = (await call(daemon.paths, "check_login")).structuredContent
        assert (st["auth"], st["logged_in"]) == ("expired", False)
        st = (await call(daemon.paths, "check_login", {"verify": True})).structuredContent
        assert (st["auth"], st["reason"]) == ("login_required", "verify_detail_login_required")
        assert st["verification"]["search_status"] == "ok"  # search worked; the product page did not
    finally:
        await daemon.stop()


async def test_unverified_start_then_login_wall_reports_login_required(root, mcp_globals):
    daemon, session, provider = make_daemon(root)
    await daemon.start()
    try:
        provider.detail_outcome = ShopLensError("login_required", "redirect_login")
        await call(daemon.paths, "get_product_detail", {"item": "600000000001"})
        assert session.status()["auth"] == "login_required"
    finally:
        await daemon.stop()


async def test_start_login_gates_every_tool_until_verified(root, mcp_globals):
    daemon, session, _ = make_daemon(root)
    await daemon.start()
    try:
        async with resident_client(daemon.paths) as c:
            res = await c.call_tool("start_login", {})
            assert not res.isError
            await asyncio.sleep(0.05)
            assert session.login_page is not None
            for tool, args in (("search_products", {"query": "合成"}), ("get_product_detail", {"item": "600000000001"}),
                               ("take_screenshot", {"item": "600000000001"})):
                res = await c.call_tool(tool, args)
                assert res.isError and res.structuredContent["status"] == "login_in_progress"
            await session.login_page.close()  # the human hands back
            st = await session.wait_handback(2)
            assert st["auth"] == "logged_in" and st["verification"]["detail_status"] == "ok"
            res = await c.call_tool("search_products", {"query": "合成"})
            assert not res.isError
    finally:
        await daemon.stop()


async def test_client_leaving_mid_call_frees_its_tab_but_keeps_the_session(root, mcp_globals):
    daemon, session, provider = make_daemon(root)
    await daemon.start()
    try:
        provider.search_block = asyncio.Event()  # the search never finishes on its own

        async def leave_mid_call():
            async with resident_client(daemon.paths) as c:
                task = asyncio.create_task(c.call_tool("search_products", {"query": "合成"}))
                for _ in range(100):
                    if session._open_pages:
                        break
                    await asyncio.sleep(0.01)
                assert session._open_pages == 1
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        await leave_mid_call()
        for _ in range(100):
            if session._open_pages == 0 and session._active == 0:
                break
            await asyncio.sleep(0.02)
        assert (session._open_pages, session._active, session._sem._value) == (0, 0, SETTINGS.max_pages)
        assert session.context.pages == [session._keeper] and session._manager is not None
        provider.search_block = None
        res = await call(daemon.paths, "search_products", {"query": "合成"})
        assert not res.isError  # not busy, no relogin
    finally:
        await daemon.stop()


async def test_bad_input_drops_only_that_connection(root, mcp_globals):
    daemon, _, _ = make_daemon(root)
    await daemon.start()
    try:
        for payload in (b"x" * (IN_MAX + 16), b"{not json}\n", b'{"jsonrpc": "2.0", "method": 5}\n'):
            reader, writer = await asyncio.open_unix_connection(str(daemon.paths.socket))
            writer.write(payload)
            await writer.drain()
            assert await asyncio.wait_for(reader.read(), 5) == b""  # closed, nothing echoed
            writer.close()
        res = await call(daemon.paths, "check_login")
        assert not res.isError
    finally:
        await daemon.stop()


async def test_concurrent_start_keeps_one_owner_of_the_profile(root, mcp_globals):
    (d1, s1, _), (d2, s2, _) = make_daemon(root), make_daemon(root)
    results = await asyncio.gather(d1.start(), d2.start(), return_exceptions=True)
    errors = [r for r in results if isinstance(r, ResidentError)]
    assert len(errors) == 1 and errors[0].code == "already_running"
    winner = d1 if not isinstance(results[0], Exception) else d2
    loser_session = s2 if winner is d1 else s1
    try:
        assert loser_session._manager is None  # the loser never launched a browser
        assert not (await call(winner.paths, "check_login")).isError
    finally:
        await winner.stop()


async def test_shutdown_flushes_and_restart_trusts_nothing(root, mcp_globals):
    daemon, session, _ = make_daemon(root)
    await daemon.start()
    assert (await call(daemon.paths, "check_login", {"verify": True})).structuredContent["auth"] == "logged_in"
    manager = session._manager
    await daemon.stop()
    assert manager.exited and manager.ctx.closed  # the context was closed normally (profile written)
    assert not daemon.paths.socket.exists() and running_pid(daemon.paths.lock) is None

    daemon2, session2, _ = make_daemon(root)
    status = await daemon2.start()
    try:
        assert (status["auth"], status["verified_live"], status["verification"]) == ("unverified", False, None)
    finally:
        await daemon2.stop()


async def test_stdio_proxy_forwards_to_the_daemon(root, mcp_globals):
    daemon, _, _ = make_daemon(root)
    await daemon.start()
    try:
        exe = shutil.which("shoplens-mcp", path=str(Path(sys.executable).parent))
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root), "XDG_STATE_HOME": str(root)}
        params = StdioServerParameters(command=exe, args=["serve", "--resident"], env=env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as c:
            init = await c.initialize()
            assert "常駐模式" in init.instructions
            res = await c.call_tool("check_login", {"verify": True})
            assert res.structuredContent["auth"] == "logged_in"
            res = await c.call_tool("search_products", {"query": "合成", "limit": 2})
            assert json.loads(res.content[0].text) == res.structuredContent
        assert daemon.session.status()["auth"] == "logged_in"  # the client exiting closed nothing
    finally:
        await daemon.stop()


def test_proxy_and_status_without_a_daemon_fail_cleanly(root):
    exe = shutil.which("shoplens-mcp", path=str(Path(sys.executable).parent))
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root), "XDG_STATE_HOME": str(root)}
    proc = subprocess.run([exe, "serve", "--resident"], input=b"", capture_output=True, env=env, timeout=30)
    assert proc.returncode == 2 and proc.stdout == b"" and "常駐程序沒有在執行" in proc.stderr.decode()
    proc = subprocess.run([exe, "resident", "status"], capture_output=True, env=env, timeout=30)
    assert proc.returncode == 1 and json.loads(proc.stdout)["running"] is False
    proc = subprocess.run([exe, "resident", "stop"], capture_output=True, env=env, timeout=30)
    assert proc.returncode == 1
