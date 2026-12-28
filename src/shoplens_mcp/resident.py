"""Opt-in resident mode (POSIX): one long-lived headed Camoucat with a private persistent
profile, shared by MCP clients that connect over a private Unix socket.

* ``shoplens-mcp resident run`` (or ``start``) owns the browser. It holds an exclusive
  lock for its whole life, so only one process ever uses the profile. Startup opens the
  browser with a blank keeper tab only: no login tab, and the auth state starts as
  ``unverified`` (nothing stored is trusted or restored).
* ``shoplens-mcp serve --resident`` is what an MCP client launches: it forwards
  newline-delimited MCP messages between its stdio and the daemon's socket, bounded in
  size. Each socket connection gets its own MCP server session over the one shared
  provider and browser context; a client leaving closes only its own tool tabs.
* The socket speaks MCP and nothing else: the same fixed tools as interactive mode
  (no HTTP, TCP, CDP, commands, scripts or files). The socket and every file live in an
  owner-only directory; peers with another uid are refused where the OS reports it.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings, resolve_browser_executable
from .errors import ShopLensError
from .interactive import InteractiveSession, _quiet_close

log = logging.getLogger("shoplens_mcp")

IN_MAX = 1 << 20  # largest client -> daemon message line (requests are small)
OUT_MAX = 64 << 20  # largest daemon -> client line (a screenshot is base64 in one line)
MAX_CLIENTS = 8
SOCKET_PATH_MAX = 100  # below every POSIX sun_path limit

# The profile must not bring old tabs or session state back to life.
RESIDENT_PREFS: dict[str, Any] = {
    "browser.sessionstore.resume_from_crash": False,
    "browser.sessionstore.max_resumed_crashes": 0,
    "browser.startup.page": 0,
    "browser.shell.checkDefaultBrowser": False,
}


class ResidentError(Exception):
    """A fixed, privacy-safe reason (no paths or exception text)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


MESSAGES = {
    "already_running": "常駐程序已在執行（同一個設定檔只允許一個）。",
    "not_running": "常駐程序沒有在執行。請先執行 `shoplens-mcp resident start`。",
    "unsafe_path": "常駐程序的私有目錄或檔案不安全（不是目前使用者擁有的一般目錄／檔案，或是符號連結）。",
    "socket_path_occupied": "socket 路徑被其他檔案占用，未刪除它。",
    "socket_path_too_long": "socket 路徑太長；請縮短 XDG_STATE_HOME。",
    "start_failed": "常駐程序未能啟動；詳見私有記錄檔。",
    "stop_timeout": "常駐程序沒有在時限內結束。",
    "unsupported_os": "常駐模式只支援 POSIX（Linux、macOS）。",
}


# ------------------------------------------------------------------ private files


@dataclass(frozen=True)
class ResidentPaths:
    root: Path

    @property
    def profile(self) -> Path:
        return self.root / "profile"

    @property
    def lock(self) -> Path:
        return self.root / "lock"

    @property
    def socket(self) -> Path:
        return self.root / "sock"

    @property
    def log(self) -> Path:
        return self.root / "log"


def resident_paths() -> ResidentPaths:
    """Fixed locations under $XDG_STATE_HOME (or ~/.local/state); never taken from clients."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return ResidentPaths(Path(base) / "shoplens-mcp" / "resident")


def ensure_private_dir(path: Path) -> Path:
    """An existing or new owner-only directory, refusing symlinks and foreign owners."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise ResidentError("unsafe_path")
    if st.st_mode & 0o077:
        os.chmod(path, 0o700)
    return path


def acquire_singleton(lock_path: Path) -> int:
    """An exclusive lock held for the daemon's lifetime; the file records its pid."""
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        raise ResidentError("unsafe_path") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise ResidentError("unsafe_path")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ResidentError("already_running") from None
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        return fd
    except BaseException:
        os.close(fd)
        raise


def running_pid(lock_path: Path) -> int | None:
    """The pid of the live lock holder, or None when no daemon holds the lock."""
    try:
        fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            data = os.read(fd, 32).decode("ascii", "ignore").strip()
            return int(data) if data.isdigit() else None
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def remove_stale_socket(path: Path) -> None:
    """Remove a leftover socket (only ever called while holding the singleton lock)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid():
        os.unlink(path)
        return
    raise ResidentError("socket_path_occupied")


def _peer_uid(writer: asyncio.StreamWriter) -> int | None:
    sock = writer.get_extra_info("socket")
    peercred = getattr(socket, "SO_PEERCRED", None)
    if sock is None or peercred is None:
        return None  # not reported by this OS; the owner-only directory still applies
    try:
        _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, peercred, struct.calcsize("3i")))
    except OSError:
        return -1
    return uid


# --------------------------------------------------------------- browser session


class _ContextLiveness:
    """Stands in for a Browser: a persistent launch returns its context directly."""

    def __init__(self, context: Any) -> None:
        self._context = context
        self._closed = False
        self._handlers: list[Any] = []
        context.on("close", self._on_close)

    def _on_close(self, *_: Any) -> None:
        self._closed = True
        for cb in list(self._handlers):
            cb(self)

    def is_connected(self) -> bool:
        if self._closed:
            return False
        try:
            browser = self._context.browser
            return browser is None or browser.is_connected()
        except Exception:
            return False

    def on(self, event: str, cb: Any) -> None:
        if event == "disconnected":
            self._handlers.append(cb)


class ResidentSession(InteractiveSession):
    """InteractiveSession on one private persistent profile, owned by the resident daemon."""

    mode = "resident"

    def __init__(self, profile_dir: Path, settings: Settings | None = None, *, headless: bool = False,
                 executable: str | None = None, launch_overrides: dict[str, Any] | None = None,
                 context_hook: Any = None) -> None:
        overrides = dict(launch_overrides or {})
        overrides["firefox_user_prefs"] = {**overrides.get("firefox_user_prefs", {}), **RESIDENT_PREFS}
        super().__init__(settings, headless=headless, executable=executable, launch_overrides=overrides,
                         context_hook=context_hook)
        self.profile_dir = profile_dir

    async def open_browser(self) -> dict:
        """Launch the browser with only its keeper tab; never opens a login tab."""
        async with self._login_lock:
            if self._alive():
                return self.status()
            self._new_generation("starting")
            gen = self._gen
            try:
                async with self._lock:
                    await self._launch_fresh()
            except ShopLensError as err:
                if gen == self._gen:
                    self._end_login("browser_unavailable" if err.status == "browser_unavailable" else "session_lost",
                                    err.reason)
                return self.status()
            except BaseException:
                if gen == self._gen and not self._closing:
                    self._end_login("session_lost", "browser_start_cancelled")
                raise
            if gen == self._gen:
                self._end_login("unverified", "not_verified_since_start")
        return self.status()

    async def _launch(self) -> Any:
        from camoucat.async_api import AsyncCamoucat

        exe = self._executable or resolve_browser_executable()
        profile = ensure_private_dir(self.profile_dir)
        manager = AsyncCamoucat(
            persistent_context=True,
            user_data_dir=str(profile),
            headless=self.settings.headless,
            executable_path=exe,
            telemetry=False,
            block_webrtc=True,
            accept_downloads=False,
            service_workers="block",
            **self._launch_overrides,
        )
        try:
            context = await manager.__aenter__()
        except ShopLensError:
            raise
        except Exception as exc:
            log.warning("resident browser launch failed (%s)", type(exc).__name__)
            raise ShopLensError("browser_unavailable", "launch_failed") from None
        try:
            if self._context_hook is not None:
                await self._context_hook(context)
            live = _ContextLiveness(context)
            await self._setup_context(live, context)
        except BaseException:
            with contextlib.suppress(Exception):
                await manager.__aexit__(None, None, None)
            raise
        self._manager, self._browser, self._context = manager, live, context
        return context

    async def _launch_fresh(self) -> None:
        await self._teardown_locked()
        await self._launch()
        pages = list(self._context.pages)  # a persistent launch opens one page itself
        self._keeper = pages[0] if pages else await self._context.new_page()
        for page in pages[1:]:
            await _quiet_close(page)


# ------------------------------------------------------------- MCP over the socket


@contextlib.asynccontextmanager
async def mcp_line_streams(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> AsyncIterator[Any]:
    """Memory streams of MCP messages over a newline-delimited byte stream.

    An oversized or invalid line ends the connection (nothing of it is logged). The third
    value is an event set when the peer's side has ended.
    """
    import anyio
    from mcp import types
    from mcp.shared.message import SessionMessage

    in_send, in_recv = anyio.create_memory_object_stream(0)
    out_send, out_recv = anyio.create_memory_object_stream(0)
    ended = asyncio.Event()

    async def pump_in() -> None:
        try:
            async with in_send:
                while True:
                    try:
                        line = await reader.readuntil(b"\n")
                    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
                        return
                    try:
                        message = types.JSONRPCMessage.model_validate_json(line)
                    except Exception:
                        return
                    await in_send.send(SessionMessage(message))
        finally:
            ended.set()

    async def pump_out() -> None:
        async with out_recv:
            async for item in out_recv:
                data = item.message.model_dump_json(by_alias=True, exclude_none=True).encode() + b"\n"
                writer.write(data)
                await writer.drain()

    async with anyio.create_task_group() as tg:
        tg.start_soon(pump_in)
        tg.start_soon(pump_out)
        try:
            yield in_recv, out_send, ended
        finally:
            tg.cancel_scope.cancel()


class ResidentDaemon:
    def __init__(self, session: ResidentSession | None = None, provider: Any = None,
                 paths: ResidentPaths | None = None, max_clients: int = MAX_CLIENTS) -> None:
        from .taobao import TaobaoProvider

        self.paths = paths or resident_paths()
        self.session = session or ResidentSession(self.paths.profile)
        self.provider = provider or TaobaoProvider(self.session)
        self._clients = asyncio.Semaphore(max_clients)
        self._conns: set[asyncio.Task] = set()
        self._lock_fd: int | None = None
        self._server: asyncio.AbstractServer | None = None
        self._sock_ino: int | None = None
        self.stopped = asyncio.Event()

    async def start(self) -> dict:
        if os.name != "posix":
            raise ResidentError("unsupported_os")
        if len(os.fsencode(self.paths.socket)) > SOCKET_PATH_MAX:
            raise ResidentError("socket_path_too_long")
        ensure_private_dir(self.paths.root)
        self._lock_fd = acquire_singleton(self.paths.lock)
        try:
            from . import server

            server.configure_resident(self.provider)
            status = await self.session.open_browser()
            remove_stale_socket(self.paths.socket)
            old = os.umask(0o177)
            try:
                self._server = await asyncio.start_unix_server(self._on_client, path=str(self.paths.socket),
                                                               limit=IN_MAX)
            finally:
                os.umask(old)
            os.chmod(self.paths.socket, 0o600)
            self._sock_ino = os.lstat(self.paths.socket).st_ino
            return status
        except BaseException:
            await self.stop()
            raise

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        uid = _peer_uid(writer)
        if (uid is not None and uid != os.getuid()) or self._clients.locked() or self.stopped.is_set():
            writer.close()
            return
        task = asyncio.current_task()
        self._conns.add(task)
        try:
            async with self._clients:
                from . import server

                async with mcp_line_streams(reader, writer) as (read, write, ended):
                    mcp_server = server.mcp._mcp_server
                    run = asyncio.create_task(mcp_server.run(read, write, mcp_server.create_initialization_options()))
                    gone = asyncio.create_task(ended.wait())
                    try:
                        await asyncio.wait({run, gone}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        gone.cancel()
                        if not run.done():
                            # The client is gone: cancel its calls (their tabs close, slots free);
                            # the shared session and its login stay.
                            run.cancel()
                        await asyncio.gather(run, gone, return_exceptions=True)
        except Exception as exc:
            log.warning("resident client ended (%s)", type(exc).__name__)
        finally:
            self._conns.discard(task)
            with contextlib.suppress(Exception):
                writer.close()

    async def stop(self) -> None:
        """Stop serving, close the browser cleanly (profile flushed), release the lock."""
        self.stopped.set()
        if self._server is not None:
            self._server.close()
        conns = list(self._conns)
        for task in conns:
            task.cancel()
        await asyncio.gather(*conns, return_exceptions=True)
        await self.session.close()
        if self._sock_ino is not None:
            with contextlib.suppress(OSError):
                if os.lstat(self.paths.socket).st_ino == self._sock_ino:
                    os.unlink(self.paths.socket)
            self._sock_ino = None
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None


@contextlib.asynccontextmanager
async def resident_client(paths: ResidentPaths | None = None) -> AsyncIterator[Any]:
    """An MCP ClientSession connected to the running daemon."""
    from mcp import ClientSession

    paths = paths or resident_paths()
    try:
        reader, writer = await asyncio.open_unix_connection(str(paths.socket), limit=OUT_MAX)
    except OSError:
        raise ResidentError("not_running") from None
    try:
        async with mcp_line_streams(reader, writer) as (read, write, _ended), ClientSession(read, write) as session:
            await session.initialize()
            yield session
    finally:
        writer.close()


# ------------------------------------------------------------------ stdio proxy


async def proxy(in_fd: int, out_fd: int, paths: ResidentPaths | None = None) -> int:
    """Forward MCP lines between stdio and the daemon, unchanged and bounded."""
    paths = paths or resident_paths()
    try:
        reader, writer = await asyncio.open_unix_connection(str(paths.socket), limit=OUT_MAX)
    except OSError:
        print(MESSAGES["not_running"], file=sys.stderr)
        return 2
    loop = asyncio.get_running_loop()
    stdin = asyncio.StreamReader(limit=IN_MAX)
    transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(stdin),
                                                os.fdopen(in_fd, "rb", buffering=0, closefd=False))

    async def up() -> None:
        try:
            while True:
                try:
                    line = await stdin.readuntil(b"\n")
                except asyncio.IncompleteReadError:
                    break  # EOF (a partial last line is dropped)
                except asyncio.LimitOverrunError:
                    print("shoplens: 訊息過大，已中斷連線。", file=sys.stderr)
                    break
                writer.write(line)
                await writer.drain()
        except ConnectionError:
            return
        with contextlib.suppress(OSError):
            writer.write_eof()

    async def down() -> None:
        while True:
            try:
                line = await reader.readuntil(b"\n")
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
                return
            view = memoryview(line)
            while view:
                view = view[os.write(out_fd, view):]

    up_task, down_task = asyncio.create_task(up()), asyncio.create_task(down())
    try:
        await down_task  # ends when the daemon closes the connection (after stdin EOF, or on stop)
    finally:
        up_task.cancel()
        await asyncio.gather(up_task, return_exceptions=True)
        transport.close()
        writer.close()
    return 0


def serve_proxy() -> int:
    protocol_fd = os.dup(1)
    os.dup2(2, 1)  # nothing but forwarded MCP lines may reach the client's stdout
    sys.stdout = sys.stderr
    return asyncio.run(proxy(0, protocol_fd))


# ------------------------------------------------------------------ CLI commands


def run_daemon() -> int:
    """Foreground daemon: runs until SIGTERM/SIGINT, then shuts down cleanly."""
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="shoplens: %(levelname)s %(message)s")
    os.environ.setdefault("CAMOUCAT_TELEMETRY", "0")

    async def main() -> int:
        daemon = ResidentDaemon()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, daemon.stopped.set)
        try:
            status = await daemon.start()
        except ResidentError as err:
            print(MESSAGES[err.code], file=sys.stderr)
            return 3 if err.code == "already_running" else 1
        print(f"shoplens: 常駐程序已啟動（auth: {status['auth']}）。", file=sys.stderr)
        try:
            await daemon.stopped.wait()
        finally:
            await daemon.stop()
        print("shoplens: 常駐程序已結束。", file=sys.stderr)
        return 0

    return asyncio.run(main())


def start_daemon(timeout: float = 90) -> int:
    paths = resident_paths()
    if running_pid(paths.lock) is not None:
        print(MESSAGES["already_running"], file=sys.stderr)
        return 3
    ensure_private_dir(paths.root)
    log_fd = os.open(paths.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "shoplens_mcp", "resident", "run"],
            stdin=subprocess.DEVNULL, stdout=log_fd, stderr=log_fd, start_new_session=True, close_fds=True,
        )
    finally:
        os.close(log_fd)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            print(MESSAGES["already_running" if proc.returncode == 3 else "start_failed"], file=sys.stderr)
            return proc.returncode or 1
        if stat.S_ISSOCK(_lstat_mode(paths.socket)) and running_pid(paths.lock) == proc.pid:
            print(f"常駐程序已啟動（pid {proc.pid}）。登入狀態尚未確認：`shoplens-mcp resident status --verify`。")
            return 0
        time.sleep(0.2)
    print(MESSAGES["start_failed"], file=sys.stderr)
    return 1


def stop_daemon(timeout: float = 30) -> int:
    paths = resident_paths()
    pid = running_pid(paths.lock)
    if pid is None:
        print(MESSAGES["not_running"], file=sys.stderr)
        return 1
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if running_pid(paths.lock) is None:
            print("常駐程序已結束（瀏覽器已正常關閉）。")
            return 0
        time.sleep(0.2)
    print(MESSAGES["stop_timeout"], file=sys.stderr)
    return 1


def status_daemon(verify: bool) -> int:
    import json

    async def main() -> dict:
        async with resident_client() as client:
            res = await client.call_tool("check_login", {"verify": verify})
            return res.structuredContent or {}

    try:
        result = asyncio.run(main())
    except ResidentError as err:
        print(json.dumps({"running": False, "message": MESSAGES[err.code]}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"running": True, **result}, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


def _lstat_mode(path: Path) -> int:
    try:
        return os.lstat(path).st_mode
    except OSError:
        return 0
