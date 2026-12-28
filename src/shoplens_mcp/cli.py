"""Command line: `shoplens-mcp` serves MCP over stdio; subcommands are for humans."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from .config import Settings, load_state, save_state, state_path, state_permissions_loose
from .errors import ShopLensError

LOGIN_URL = "https://login.taobao.com/"


async def _login() -> int:
    from .browser import BrowserSession

    path = state_path()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("login 需要互動式終端機。", file=sys.stderr)
        return 2
    settings = Settings.from_env()
    try:
        load_state(path)
        use_state = True
    except ShopLensError:
        # An unreadable, oversized or non-regular state file must not block the fix it asks for.
        print("現有狀態檔無法使用，將以空白狀態登入並覆寫。", file=sys.stderr)
        use_state = False
    session = BrowserSession(
        Settings(**{**settings.__dict__, "headless": False, "max_pages": 1}), state_file=path, use_state=use_state
    )
    print("將開啟一個獨立瀏覽器視窗。請自行完成淘寶登入（含任何驗證）；本工具不會代為處理驗證。")
    try:
        async with session.page() as page:
            await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)
            answer = await asyncio.to_thread(input, "登入完成後按 Enter 儲存；輸入 q 後按 Enter 放棄：")
            if answer.strip().lower() == "q":
                print("已放棄，未寫入任何檔案。")
                return 1
            count = save_state(path, await page.context.storage_state())
    except ShopLensError as err:
        print(f"失敗：{err.status}（{err.reason}）", file=sys.stderr)
        return 1
    finally:
        await session.close()
    print(f"已儲存 {count} 個淘寶/天貓 cookie 到私有狀態檔（權限 0600）：{path}")
    return 0


async def _check_login(verify: bool) -> int:
    from .browser import BrowserSession
    from .taobao import TaobaoProvider

    provider = TaobaoProvider(BrowserSession())
    try:
        result = await provider.check_login(verify)
    except ShopLensError as err:
        result = err.to_dict()
    finally:
        await provider.session.close()
    if state_permissions_loose(state_path()):
        result["warning"] = "狀態檔權限過寬，建議 chmod 600。"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


async def _smoke(query: str, limit: int, interactive: bool = False, login_timeout: float = 900) -> int:
    """Live, opt-in: search, then detail and screenshot of the first candidate, matched by item ID.

    With `interactive`, a headed browser opens a login tab first; the human logs in and
    closes that tab, and the checks run in that same browser context.
    """
    from .browser import BrowserSession
    from .taobao import TaobaoProvider

    report: dict = {"mode": "interactive" if interactive else "state_file", "search_status": None,
                    "candidates": 0, "detail_status": None, "id_match": False}
    if interactive:
        from .interactive import InteractiveSession

        session: BrowserSession = InteractiveSession()
    else:
        session = BrowserSession()
    provider = TaobaoProvider(session)
    try:
        if interactive:
            status = await session.begin_login()
            if status["login_tab_open"]:
                print("已開啟登入分頁。請在瀏覽器視窗中人工完成淘寶登入（含任何驗證），完成後關閉「登入分頁」"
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
        id_match=detail["item_id"] == first["item_id"],
        verified=detail["verified"],
        detail_host=detail["canonical_url"].split("/")[2],
        has_title=bool(detail["title"]),
        has_price=detail["price"] is not None,
        has_shop=detail["shop"] is not None,
        has_image=detail["image_url"] is not None,
        variant_groups=len(detail["variants"] or []),
        has_reviews=detail["reviews"] is not None,
    )
    try:
        image, meta = await provider.screenshot(first["url"])
    except ShopLensError as err:
        report.update(screenshot_status=err.status, screenshot_reason=err.reason)
        return False
    # The image is checked in memory only; nothing is written to disk.
    report.update(
        screenshot_status=meta["status"],
        screenshot_id_match=meta["item_id"] == first["item_id"],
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
    parser = argparse.ArgumentParser(prog="shoplens-mcp", description="ShopLens MCP（淘寶唯讀商品查詢）")
    sub = parser.add_subparsers(dest="cmd")
    p_serve = sub.add_parser("serve", help="以 stdio 執行 MCP server（預設）")
    p_serve.add_argument("--interactive", action="store_true",
                         help="同一工作階段人工登入：開啟有視窗的瀏覽器與登入分頁，不讀寫狀態檔（需要圖形介面）")
    p_serve.add_argument("--resident", action="store_true",
                         help="連到本機常駐程序（shoplens-mcp resident start），共用同一個瀏覽器與登入")
    p_res = sub.add_parser("resident", help="（POSIX，選用）常駐的有視窗瀏覽器，跨 MCP client 共用登入")
    res_sub = p_res.add_subparsers(dest="resident_cmd", required=True)
    res_sub.add_parser("run", help="在前景執行常駐程序（Ctrl-C 或 SIGTERM 正常結束）")
    res_sub.add_parser("start", help="在背景啟動常駐程序並等待就緒（不會開啟登入分頁）")
    res_sub.add_parser("stop", help="正常結束常駐程序（關閉瀏覽器並寫回設定檔）")
    p_res_status = res_sub.add_parser("status", help="查看常駐程序與登入狀態")
    p_res_status.add_argument("--verify", action="store_true", help="連網做一次「搜尋→商品詳情」驗證")
    sub.add_parser("login", help="開啟本機瀏覽器讓你人工登入淘寶，並儲存私有狀態檔")
    p_check = sub.add_parser("check-login", help="檢查本機登入狀態檔")
    p_check.add_argument("--verify", action="store_true", help="連線到淘寶做一次線上驗證")
    p_smoke = sub.add_parser("smoke", help="（需連網，選用）搜尋→第一個候選的詳情與截圖驗證")
    p_smoke.add_argument("--query", required=True)
    p_smoke.add_argument("--limit", type=int, default=5)
    p_smoke.add_argument("--interactive", action="store_true", help="先在同一個有視窗的瀏覽器中人工登入")
    p_smoke.add_argument("--login-timeout", type=float, default=900, help="等待交回（關閉登入分頁）的秒數")
    args = parser.parse_args(argv)

    if args.cmd in (None, "serve"):
        if getattr(args, "resident", False):
            if getattr(args, "interactive", False):
                parser.error("--resident 與 --interactive 不能同時使用")
            from .resident import serve_proxy

            return serve_proxy()
        from .server import serve

        serve(interactive=getattr(args, "interactive", False))
        return 0
    if args.cmd == "resident":
        from . import resident

        return {
            "run": resident.run_daemon,
            "start": resident.start_daemon,
            "stop": resident.stop_daemon,
            "status": lambda: resident.status_daemon(args.verify),
        }[args.resident_cmd]()
    os.environ.setdefault("CAMOUCAT_TELEMETRY", "0")
    if args.cmd == "login":
        return asyncio.run(_login())
    if args.cmd == "check-login":
        return asyncio.run(_check_login(args.verify))
    if args.cmd == "smoke":
        return asyncio.run(_smoke(args.query, args.limit, args.interactive, args.login_timeout))
    parser.print_help()
    return 2
