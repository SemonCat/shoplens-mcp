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


async def _smoke(query: str, limit: int) -> int:
    """Live, opt-in: search, then verify that the first candidate's detail page matches it."""
    from .browser import BrowserSession
    from .taobao import TaobaoProvider

    provider = TaobaoProvider(BrowserSession())
    report: dict = {"search_status": None, "candidates": 0, "detail_status": None, "id_match": False}
    try:
        try:
            search = await provider.search(query, limit)
        except ShopLensError as err:
            report.update(search_status=err.status, search_reason=err.reason)
            return _report(report, False)
        report.update(search_status=search["status"], candidates=search["count"])
        if not search["candidates"]:
            return _report(report, False)
        first = search["candidates"][0]
        try:
            detail = await provider.detail(first["url"])  # keeps the Tmall host
        except ShopLensError as err:
            report.update(detail_status=err.status, detail_reason=err.reason)
            return _report(report, False)
        report.update(
            detail_status=detail["status"],
            id_match=detail["item_id"] == first["item_id"],
            verified=detail["verified"],
            has_title=bool(detail["title"]),
            has_price=detail["price"] is not None,
            has_shop=detail["shop"] is not None,
            has_image=detail["image_url"] is not None,
            variant_groups=len(detail["variants"] or []),
            has_reviews=detail["reviews"] is not None,
        )
        return _report(report, report["id_match"] and detail["verified"])
    finally:
        await provider.session.close()


def _report(report: dict, passed: bool) -> int:
    report["passed"] = passed
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shoplens-mcp", description="ShopLens MCP（淘寶唯讀商品查詢）")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="以 stdio 執行 MCP server（預設）")
    sub.add_parser("login", help="開啟本機瀏覽器讓你人工登入淘寶，並儲存私有狀態檔")
    p_check = sub.add_parser("check-login", help="檢查本機登入狀態檔")
    p_check.add_argument("--verify", action="store_true", help="連線到淘寶做一次線上驗證")
    p_smoke = sub.add_parser("smoke", help="（需連網，選用）搜尋→第一個候選的詳情驗證")
    p_smoke.add_argument("--query", required=True)
    p_smoke.add_argument("--limit", type=int, default=5)
    args = parser.parse_args(argv)

    if args.cmd in (None, "serve"):
        from .server import serve

        serve()
        return 0
    os.environ.setdefault("CAMOUCAT_TELEMETRY", "0")
    if args.cmd == "login":
        return asyncio.run(_login())
    if args.cmd == "check-login":
        return asyncio.run(_check_login(args.verify))
    if args.cmd == "smoke":
        return asyncio.run(_smoke(args.query, args.limit))
    parser.print_help()
    return 2
