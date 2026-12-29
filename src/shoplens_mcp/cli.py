"""Command line: `shoplens-mcp` serves MCP over stdio; subcommands are for humans."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from .config import (
    DEFAULT_PLATFORM,
    PLATFORMS,
    Settings,
    load_state,
    save_state,
    state_domains,
    state_path,
    state_permissions_loose,
)
from .errors import ShopLensError

LOGIN_URL = "https://login.taobao.com/"
PLATFORM_NAMES = {"taobao": "淘寶", "shopee": "蝦皮台灣"}


def _login_url(platform: str) -> str:
    if platform == "shopee":
        from .shopee import LOGIN_URL as SHOPEE_LOGIN_URL

        return SHOPEE_LOGIN_URL
    return LOGIN_URL


async def _login(platform: str = DEFAULT_PLATFORM) -> int:
    from .browser import BrowserSession

    try:
        path = state_path(platform)
    except ShopLensError as err:
        print(f"失敗：{err.status}（{err.reason}）", file=sys.stderr)
        return 1
    domains = state_domains(platform)
    name = PLATFORM_NAMES[platform]
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("login 需要互動式終端機。", file=sys.stderr)
        return 2
    settings = Settings.from_env()
    overrides: dict = {}
    guard = None
    if platform != DEFAULT_PLATFORM:
        from .interactive import LOGIN_SAFE_PREFS, LoginNavGuard, login_route

        # WebAuthn / passkeys and saved passwords off; the denial script needs the page's own world.
        overrides = {"firefox_user_prefs": dict(LOGIN_SAFE_PREFS), "main_world_eval": True}
        guard = LoginNavGuard(login_route(platform)[1])  # main frame: https shopee.tw only
    try:
        load_state(path, domains)
        use_state = True
    except ShopLensError:
        # An unreadable, oversized or non-regular state file must not block the fix it asks for.
        print("現有狀態檔無法使用，將以空白狀態登入並覆寫。", file=sys.stderr)
        use_state = False
    session = BrowserSession(
        Settings(**{**settings.__dict__, "headless": False, "max_pages": 1}), state_file=path, use_state=use_state,
        launch_overrides=overrides, platform=platform, context_hook=guard.install if guard else None,
    )
    print(f"將開啟一個獨立瀏覽器視窗。請自行完成{name}登入（含任何驗證）；本工具不會代為處理驗證。")
    try:
        async with session.page() as page:
            await page.goto(_login_url(platform), wait_until="domcontentloaded", timeout=60_000)
            answer = await asyncio.to_thread(input, "登入完成後按 Enter 儲存；輸入 q 後按 Enter 放棄：")
            if answer.strip().lower() == "q":
                print("已放棄，未寫入任何檔案。")
                return 1
            if guard is not None and (guard.left_allowlist or page.is_closed()):
                print("登入分頁被轉到允許的網域以外（例如第三方登入）或已關閉；未寫入任何檔案。", file=sys.stderr)
                return 1
            count = save_state(path, await page.context.storage_state(), domains)
    except ShopLensError as err:
        print(f"失敗：{err.status}（{err.reason}）", file=sys.stderr)
        return 1
    finally:
        await session.close()
    cookie_kind = "淘寶/天貓" if platform == DEFAULT_PLATFORM else "shopee.tw"
    print(f"已儲存 {count} 個{cookie_kind} cookie 到私有狀態檔（權限 0600）：{path}")
    return 0


async def _check_login(verify: bool, platform: str = DEFAULT_PLATFORM) -> int:
    from .browser import BrowserSession
    from .server import provider_class

    provider = provider_class(platform)(BrowserSession(platform=platform))
    try:
        result = await provider.check_login(verify)
    except ShopLensError as err:
        result = err.to_dict(platform)
    finally:
        await provider.session.close()
    if platform != DEFAULT_PLATFORM:
        result["platform"] = platform
    try:
        loose = state_permissions_loose(state_path(platform))
    except ShopLensError:
        loose = False
    if loose:
        result["warning"] = "狀態檔權限過寬，建議 chmod 600。"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


async def _smoke(query: str, limit: int, interactive: bool = False, login_timeout: float = 900,
                 platform: str = DEFAULT_PLATFORM) -> int:
    """Live, opt-in: search, then detail and screenshot of the first candidate, matched by item ID.

    With `interactive`, a headed browser opens a login tab first; the human logs in and
    closes that tab, and the checks run in that same browser context.
    """
    from .browser import BrowserSession
    from .server import provider_class

    report: dict = {"mode": "interactive" if interactive else "state_file", "search_status": None,
                    "candidates": 0, "detail_status": None, "id_match": False}
    if platform != DEFAULT_PLATFORM:
        report["platform"] = platform
    if interactive:
        from .interactive import InteractiveSession

        session: BrowserSession = InteractiveSession(platform=platform)
    else:
        session = BrowserSession(platform=platform)
    provider = provider_class(platform)(session)
    try:
        if interactive:
            status = await session.begin_login()
            if status["login_tab_open"]:
                print(f"已開啟登入分頁。請在瀏覽器視窗中人工完成{PLATFORM_NAMES[platform]}登入（含任何驗證），完成後關閉「登入分頁」"
                      "（保留其他分頁）以交回控制。", file=sys.stderr)
            # Always wait: the tab may already be closed and its handback still being verified.
            status = await session.wait_handback(login_timeout)
            report.update(auth=status["auth"], auth_reason=status["reason"])
            if status["auth"] != "logged_in":
                return _report(report, False)
        return _report(report, await _smoke_checks(provider, query, limit, report))
    finally:
        await session.close()


async def _smoke_checks(provider, query: str, limit: int, report: dict) -> bool:
    try:
        search = await provider.search(query, limit)
    except ShopLensError as err:
        report.update(search_status=err.status, search_reason=err.reason)
        return False
    report.update(search_status=search["status"], candidates=search["count"])
    if not search["candidates"]:
        return False
    first = search["candidates"][0]
    report["candidate_host"] = first["url"].split("/")[2]
    try:
        detail = await provider.detail(first["url"])  # the URL, not the bare ID, keeps the Tmall host
    except ShopLensError as err:
        report.update(detail_status=err.status, detail_reason=err.reason)
        return False
    report.update(
        detail_status=detail["status"],
        # Shopee products carry two IDs; both must match (Taobao has no shop_id: None == None).
        id_match=detail["item_id"] == first["item_id"] and detail.get("shop_id") == first.get("shop_id"),
        verified=detail["verified"],
        detail_host=detail["canonical_url"].split("/")[2],
        has_title=bool(detail["title"]),
        has_price=detail["price"] is not None,
        has_shop=detail["shop"] is not None,
        has_image=detail["image_url"] is not None,
        variant_groups=len(detail["variants"] or []),
        # Taobao returns "reviews"; Shopee returns "rating" (and no "reviews" key).
        has_reviews=detail.get("reviews") is not None or detail.get("rating") is not None,
    )
    try:
        image, meta = await provider.screenshot(first["url"])
    except ShopLensError as err:
        report.update(screenshot_status=err.status, screenshot_reason=err.reason)
        return False
    # The image is checked in memory only; nothing is written to disk.
    report.update(
        screenshot_status=meta["status"],
        screenshot_id_match=meta["item_id"] == first["item_id"] and meta.get("shop_id") == first.get("shop_id"),
        screenshot_jpeg=image[:2] == b"\xff\xd8",
        screenshot_bytes=len(image),
    )
    return bool(report["id_match"] and detail["verified"] and report["screenshot_id_match"]
                and report["screenshot_jpeg"])


def _report(report: dict, passed: bool) -> int:
    report["passed"] = passed
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    # --platform may be given before or after the subcommand; one platform per process.
    plat = argparse.ArgumentParser(add_help=False)
    plat.add_argument("--platform", choices=PLATFORMS, default=argparse.SUPPRESS,
                      help="平台：taobao（預設，淘寶／天貓）或 shopee（蝦皮台灣 shopee.tw）")
    parser = argparse.ArgumentParser(prog="shoplens-mcp", description="ShopLens MCP（淘寶／蝦皮台灣唯讀商品查詢）",
                                     parents=[plat])
    sub = parser.add_subparsers(dest="cmd")
    p_serve = sub.add_parser("serve", help="以 stdio 執行 MCP server（預設）", parents=[plat])
    p_serve.add_argument("--interactive", action="store_true",
                         help="同一工作階段人工登入：開啟有視窗的瀏覽器與登入分頁，不讀寫狀態檔（需要圖形介面）")
    p_serve.add_argument("--resident", action="store_true",
                         help="連到本機常駐程序（shoplens-mcp resident start），共用同一個瀏覽器與登入")
    p_res = sub.add_parser("resident", help="（POSIX，選用）常駐的有視窗瀏覽器，跨 MCP client 共用登入", parents=[plat])
    res_sub = p_res.add_subparsers(dest="resident_cmd", required=True)
    res_sub.add_parser("run", help="在前景執行常駐程序（Ctrl-C 或 SIGTERM 正常結束）", parents=[plat])
    res_sub.add_parser("start", help="在背景啟動常駐程序並等待就緒（不會開啟登入分頁）", parents=[plat])
    res_sub.add_parser("stop", help="正常結束常駐程序（關閉瀏覽器並寫回設定檔）", parents=[plat])
    p_res_status = res_sub.add_parser("status", help="查看常駐程序與登入狀態", parents=[plat])
    p_res_status.add_argument("--verify", action="store_true", help="連網做一次「搜尋→商品詳情」驗證")
    sub.add_parser("login", help="開啟本機瀏覽器讓你人工登入（淘寶，或 --platform shopee 時為蝦皮台灣），並儲存私有狀態檔",
                   parents=[plat])
    p_check = sub.add_parser("check-login", help="檢查本機登入狀態檔", parents=[plat])
    p_check.add_argument("--verify", action="store_true", help="連線到網站做一次線上驗證")
    p_smoke = sub.add_parser("smoke", help="（需連網，選用）搜尋→第一個候選的詳情與截圖驗證", parents=[plat])
    p_smoke.add_argument("--query", required=True)
    p_smoke.add_argument("--limit", type=int, default=5)
    p_smoke.add_argument("--interactive", action="store_true", help="先在同一個有視窗的瀏覽器中人工登入")
    p_smoke.add_argument("--login-timeout", type=float, default=900, help="等待交回（關閉登入分頁）的秒數")
    args = parser.parse_args(argv)
    platform = getattr(args, "platform", DEFAULT_PLATFORM)

    if args.cmd in (None, "serve"):
        if getattr(args, "resident", False):
            if getattr(args, "interactive", False):
                parser.error("--resident 與 --interactive 不能同時使用")
            from .resident import serve_proxy

            return serve_proxy(platform)
        from .server import serve

        serve(interactive=getattr(args, "interactive", False), platform=platform)
        return 0
    if args.cmd == "resident":
        from . import resident

        return {
            "run": lambda: resident.run_daemon(platform),
            "start": lambda: resident.start_daemon(platform=platform),
            "stop": lambda: resident.stop_daemon(platform=platform),
            "status": lambda: resident.status_daemon(args.verify, platform),
        }[args.resident_cmd]()
    os.environ.setdefault("CAMOUCAT_TELEMETRY", "0")
    if args.cmd == "login":
        return asyncio.run(_login(platform))
    if args.cmd == "check-login":
        return asyncio.run(_check_login(args.verify, platform))
    if args.cmd == "smoke":
        return asyncio.run(_smoke(args.query, args.limit, args.interactive, args.login_timeout, platform))
    parser.print_help()
    return 2
