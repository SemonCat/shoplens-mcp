"""Settings, private login-state storage and browser binary resolution."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .errors import ShopLensError

STATE_ENV = "SHOPLENS_TAOBAO_STATE"
BROWSER_ENV = "SHOPLENS_BROWSER_PATH"
MAX_STATE_BYTES = 5 * 1024 * 1024
# Only first-party Taobao/Tmall cookies and storage are ever loaded or saved.
STATE_DOMAINS = ("taobao.com", "tmall.com")

# One platform per process. Each has its own state file, cookie domains and (resident) directory;
# "taobao" is the default and keeps every pre-existing path and name.
DEFAULT_PLATFORM = "taobao"
PLATFORMS = ("taobao", "shopee")
_STATE_FILES = {
    "taobao": (STATE_ENV, "taobao-storage-state.json", STATE_DOMAINS),
    "shopee": ("SHOPLENS_SHOPEE_TW_STATE", "shopee-tw-storage-state.json", ("shopee.tw",)),
}


def validate_platform(platform: object) -> str:
    if platform not in PLATFORMS:
        raise ValueError("unknown platform")
    return platform  # type: ignore[return-value]


def state_domains(platform: str = DEFAULT_PLATFORM) -> tuple[str, ...]:
    return _STATE_FILES[validate_platform(platform)][2]


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return min(max(value, lo), hi)


@dataclass(frozen=True)
class Settings:
    headless: bool = True
    max_pages: int = 2
    call_timeout_s: float = 75.0
    nav_timeout_s: float = 30.0
    settle_s: float = 15.0
    queue_timeout_s: float = 30.0
    idle_close_s: float = 300.0

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            headless=os.environ.get("SHOPLENS_HEADLESS", "1") != "0",
            max_pages=int(_env_float("SHOPLENS_MAX_PAGES", 2, 1, 4)),
            call_timeout_s=_env_float("SHOPLENS_CALL_TIMEOUT_S", 75, 5, 300),
            nav_timeout_s=_env_float("SHOPLENS_NAV_TIMEOUT_S", 30, 2, 120),
            settle_s=_env_float("SHOPLENS_SETTLE_S", 15, 1, 60),
            queue_timeout_s=_env_float("SHOPLENS_QUEUE_TIMEOUT_S", 30, 1, 300),
            idle_close_s=_env_float("SHOPLENS_IDLE_CLOSE_S", 300, 5, 3600),
        )


def default_state_path(platform: str = DEFAULT_PLATFORM) -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "shoplens-mcp" / _STATE_FILES[validate_platform(platform)][1]


def _configured_state_path(platform: str) -> Path:
    raw = os.environ.get(_STATE_FILES[platform][0], "").strip()
    return Path(raw).expanduser() if raw else default_state_path(platform)


def state_path(platform: str = DEFAULT_PLATFORM) -> Path:
    path = _configured_state_path(validate_platform(platform))
    if platform != DEFAULT_PLATFORM:
        # Real isolation: a non-default platform never shares a state file with another platform.
        for other in PLATFORMS:
            if other != platform and os.path.abspath(_configured_state_path(other)) == os.path.abspath(path):
                raise ShopLensError("login_required", "state_path_shared")
    return path


def _domain_ok(domain: object, domains: tuple[str, ...] = STATE_DOMAINS) -> bool:
    if not isinstance(domain, str):
        return False
    d = domain.lower().lstrip(".")
    return any(d == s or d.endswith("." + s) for s in domains)


def _origin_ok(origin: object, domains: tuple[str, ...] = STATE_DOMAINS) -> bool:
    if not isinstance(origin, str) or not origin.startswith("https://"):
        return False
    return _domain_ok(origin[len("https://"):].split("/", 1)[0].split(":", 1)[0], domains)


def filter_state(state: object, domains: tuple[str, ...] = STATE_DOMAINS) -> dict:
    """Keep well-formed cookies and origins of `domains` only (default Taobao/Tmall); raise on bad shape."""
    if not isinstance(state, dict):
        raise ShopLensError("login_required", "state_invalid")
    cookies = state.get("cookies", [])
    origins = state.get("origins", [])
    if not isinstance(cookies, list) or not isinstance(origins, list):
        raise ShopLensError("login_required", "state_invalid")
    keep_cookies = [
        c
        for c in cookies
        if isinstance(c, dict)
        and isinstance(c.get("name"), str)
        and isinstance(c.get("value"), str)
        and _domain_ok(c.get("domain"), domains)
    ]
    keep_origins = [
        o
        for o in origins
        if isinstance(o, dict) and _origin_ok(o.get("origin"), domains) and isinstance(o.get("localStorage", []), list)
    ]
    return {"cookies": keep_cookies, "origins": keep_origins}


def load_state(path: Path, domains: tuple[str, ...] = STATE_DOMAINS) -> dict | None:
    """The filtered storage state, or None when no state file exists."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise ShopLensError("login_required", "state_unreadable") from None
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_STATE_BYTES:
        raise ShopLensError("login_required", "state_invalid")
    try:
        with path.open("rb") as fh:
            data = json.loads(fh.read())
    except (OSError, ValueError):
        raise ShopLensError("login_required", "state_invalid") from None
    return filter_state(data, domains)


def state_permissions_loose(path: Path) -> bool:
    try:
        return bool(path.stat().st_mode & 0o077)
    except OSError:
        return False


def save_state(path: Path, state: dict, domains: tuple[str, ...] = STATE_DOMAINS) -> int:
    """Atomically write the filtered state with owner-only permissions."""
    clean = filter_state(state, domains)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        # Unwritable or missing directory, or a leftover temp file: nothing was written.
        raise ShopLensError("save_failed", "state_dir_unwritable") from None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, ensure_ascii=False)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise ShopLensError("save_failed", "state_write_failed") from None
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return len(clean["cookies"])


def resolve_browser_executable() -> str:
    """An installed Camoucat binary, resolved without downloading or deleting anything.

    camoucat's default launch path may fetch a browser or clean its cache; this
    server never does either. The parent environment installs the browser.
    """
    explicit = (os.environ.get(BROWSER_ENV) or os.environ.get("CAMOUCAT_EXECUTABLE_PATH") or "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        raise ShopLensError("browser_unavailable", "browser_path_invalid")
    try:
        from camoucat.browser_pin import matches
        from camoucat.multiversion import MULTIVERSION
        from camoucat.pkgman import PKGMAN

        pin = PKGMAN.pins.effective_pin(MULTIVERSION.load_config())
        for inst in MULTIVERSION.list_installed():
            if pin is None or matches(pin, inst.repo_name, inst.version.version or "", inst.version.build):
                return str(PKGMAN.launch_path(inst.path))
    except Exception:
        pass
    raise ShopLensError("browser_unavailable", "pinned_browser_not_installed")
