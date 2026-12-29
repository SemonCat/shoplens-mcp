"""Fixed, privacy-safe failure statuses.

Messages and reasons are constants chosen by this code. They never contain page
text, URLs, query strings, cookie data, file paths or exception text.
"""

from __future__ import annotations

STATUS_MESSAGES: dict[str, str] = {
    "invalid_input": "輸入不合法：只接受淘寶商品 ID，或 item.taobao.com / detail.tmall.com 的商品網址。",
    "login_required": "需要登入。請在本機執行 `shoplens-mcp login` 以人工登入。",
    "challenge": "網站要求人機驗證。本工具不會自動破解，請稍後再試或人工登入後重試。",
    "unavailable": "商品不存在、已下架或無法購買。",
    "empty": "網站明確表示沒有結果。",
    "timeout": "操作逾時。",
    "busy": "同時進行的請求過多，請稍後再試。",
    "browser_unavailable": "找不到可用的 Camoucat 瀏覽器或無法啟動。",
    "load_failed": "頁面載入失敗。",
    "unknown": "無法確認頁面內容，未回傳任何未經驗證的結果。",
    "login_in_progress": "互動式登入進行中（或瀏覽器啟動中）。請在登入視窗完成登入後關閉登入分頁，再重試。",
    "session_lost": "互動式瀏覽器工作階段不可用（尚未啟動或已中斷），登入狀態已遺失。請呼叫 start_login 重新開始。",
    "save_failed": "無法寫入登入狀態檔（目錄或檔案無法寫入）。",
}

# Platform-specific wording; statuses and reasons are identical across platforms.
PLATFORM_MESSAGES: dict[str, dict[str, str]] = {
    "shopee": {
        "invalid_input": "輸入不合法：只接受 https://shopee.tw/product/<shopid>/<itemid> 或 "
                         "https://shopee.tw/<名稱>-i.<shopid>.<itemid> 的蝦皮台灣商品網址。",
        "login_required": "需要登入。請在本機執行 `shoplens-mcp login --platform shopee` 以人工登入蝦皮。",
        "save_failed": "無法寫入蝦皮登入狀態檔（目錄或檔案無法寫入）。",
    },
}


def message_for(status: str, platform: str | None = None) -> str:
    return PLATFORM_MESSAGES.get(platform or "", {}).get(status) or STATUS_MESSAGES[status]


class ShopLensError(Exception):
    """A non-success outcome. `reason` is a short fixed code for diagnostics."""

    def __init__(self, status: str, reason: str) -> None:
        if status not in STATUS_MESSAGES:
            status, reason = "unknown", "internal_bad_status"
        super().__init__(f"{status}:{reason}")
        self.status = status
        self.reason = reason

    def to_dict(self, platform: str | None = None) -> dict[str, object]:
        return {
            "ok": False,
            "status": self.status,
            "reason": self.reason,
            "message": message_for(self.status, platform),
        }
