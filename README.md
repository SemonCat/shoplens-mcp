# ShopLens MCP（alpha）

唯讀的淘寶／天貓與蝦皮台灣（shopee.tw）商品查詢 MCP server（一個程序只服務一個平台，預設淘寶）。透過 [Camoucat](https://pypi.org/project/camoucat/) 瀏覽器在本機開啟商品頁面，以 MCP stdio 提供搜尋、商品詳情、登入狀態檢查與商品主區塊截圖。

> **狀態：alpha。真實網站只有少量人工驗收紀錄。**
> 自動測試全部使用手寫的合成頁面（離線）。真實淘寶／天貓上的人工驗收紀錄：
>
> - 2026-12-28，Camoucat 159 beta.48，互動模式（同一個 Camoucat 瀏覽器 context；人工登入是透過一個私人的外部畫面檢視工具操作，該工具不隨本套件發佈）：搜尋得到 5 個候選；第一個候選的商品詳情商品 ID 相符，取得標題、促銷的人民幣起價、店鋪、規格群組，以及裁切後的 JPEG 截圖。
> - 另一次以人工匯出的登入狀態檔另行啟動：取得同一商品與截圖，但那次重跑沒有取得價格。
> - 更早的試用中，網站曾再次要求登入（包含商品詳情頁），工具回傳 `login_required`。
>
> 真實蝦皮台灣上的紀錄：
>
> - 2026-12-29 只做過一次**未登入（訪客）**的真實測試（常駐模式，`--platform shopee`）：搜尋 `杜邦線` 被導向 `https://shopee.tw/verify/traffic/error`，當時的版本在讀取頁面前就回報 `challenge`（`redirect_challenge`）。另以一般 Camoucat 開啟同一網址，看到的是登入提示（「請登入」「看起來您尚未登入。請登入以繼續，或返回首頁。」）。之後已修正為：只有這個網址可以載入來判斷，顯示這段登入提示時回報 `login_required`（`traffic_wall_login`），其他情況回報 `challenge`。修正後（`16c8f3c`）另一次獨立的真實**訪客**搜尋重現了這個流量牆，工具回報 `login_required`（`traffic_wall_login`）。**登入後**的搜尋、商品詳情與截圖都**從未**在真實網站測試或成功過。
>
> 這些只是單次的人工結果，不代表登入會持續有效，也不保證所有商品或欄位都能擷取；淘寶與蝦皮的頁面結構、風控與登入流程經常變動。失敗時工具會回傳明確的錯誤狀態，不會假裝成功。

- 平台：預設為**淘寶／天貓商品頁**；以 `--platform shopee` 啟動的程序改為只服務**蝦皮台灣（shopee.tw）**（實驗性，真實網站只有一次未登入測試、**從未成功取得商品**，見[蝦皮台灣](#蝦皮台灣shopeetw實驗性尚未在真實網站驗收)）。一個程序只服務一個平台。
- 授權：MIT

## 工具

| 工具 | 說明 |
| --- | --- |
| `check_login(verify=false)` | 檢查本機登入狀態檔。預設不連網；`verify=true` 時以固定的中性關鍵字搜尋一次來線上確認。不回傳帳號、cookie 名稱或值。 |
| `search_products(query, limit=10)` | 搜尋淘寶，回傳**未驗證**候選：商品 ID、標準網址、淘寶 App 連結 `app_url`、標題、價格、店鋪、圖片。`limit` 1–20。 |
| `get_product_detail(item)` | 開啟單一商品頁，驗證最終網址的商品 ID 與主商品內容後，回傳標題、價格／幣別、店鋪、主圖、標準網址、淘寶 App 連結 `app_url`、商品 ID，以及可見的規格（SKU）與評價摘要。 |
| `take_screenshot(item)` | 只擷取**已驗證**商品頁的主商品區塊（標題、價格、主圖），以 MCP image（JPEG）回傳。不擷取整頁；擷取前隱藏這三個元素以外的所有元素，擷取後再檢查一次，出現登入彈窗或驗證就丟棄圖片。 |

四個工具都標註為 `readOnlyHint=true`、`destructiveHint=false`、`idempotentHint=true`。沒有任意網址、點擊、輸入、下載、檔案路徑或執行 JavaScript 的工具。

`item` 只接受：

- 商品 ID（純數字），或
- `https://item.taobao.com/item.htm?id=…`、`https://detail.tmall.com/item.htm?id=…`（也接受 `http://`）

網址會被嚴格解析（主機需完全相符，不可含帳密、連接埠或其他路徑），然後**只用商品 ID 重建**；其他參數（例如 `spm`、追蹤參數）一律丟棄。

## 安裝

需求：Linux／macOS、Python 3.12、[uv](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/SemonCat/shoplens-mcp.git
cd shoplens-mcp
uv sync
```

### 瀏覽器

本 server **不會自動下載瀏覽器**，也不會清理 Camoucat 的快取。請事先安裝與 `camoucat==0.5.12` 配對的瀏覽器：

```bash
uv run camoucat fetch
```

或以環境變數指定已安裝的執行檔：

```bash
export SHOPLENS_BROWSER_PATH=/path/to/camoucat/browser/executable
```

找不到瀏覽器時，工具回傳 `browser_unavailable`。

## 登入（本機、人工）

```bash
uv run shoplens-mcp login
```

會開啟一個獨立的瀏覽器視窗（需要圖形介面與互動式終端機）。請**自行**完成淘寶登入與任何驗證，回到終端機按 Enter 後，只把淘寶／天貓網域的 cookie 與 storage 存到私有狀態檔：

- 預設位置：`$XDG_STATE_HOME/shoplens-mcp/taobao-storage-state.json`（通常是 `~/.local/state/shoplens-mcp/…`），在專案目錄之外
- 目錄權限 `0700`、檔案權限 `0600`，原子寫入
- 也可用 `SHOPLENS_TAOBAO_STATE=/path/to/state.json` 指定（Playwright storage state 格式）。server 只讀取，不會寫回。

本工具**不會**自動解滑塊、驗證碼或任何人機驗證。

重新登入後，執行中的 server 會在狀態檔變更且沒有其他分頁開啟時自動重啟瀏覽器並載入新狀態，不需要重啟 server。若現有狀態檔損壞、過大或不是一般檔案，`login` 會以空白狀態登入並覆寫它。

**有狀態檔不代表已登入。** 淘寶可能在載入狀態後仍再次要求登入（實測中搜尋與商品詳情都出現過）。`check_login` 不帶 `verify` 時只回報狀態檔與 cookie 是否存在（`logged_in: null`）；只有 `verify=true` 且通過下方的「嚴格線上驗證」時，才回報 `logged_in: true`。

**嚴格線上驗證**（一般、互動與常駐模式的 `check_login(verify=true)`，以及互動／常駐模式的交回確認都使用）：只看搜尋結果不夠，實測中曾出現搜尋可用、商品詳情卻被導向登入頁。驗證步驟為：以固定關鍵字搜尋 → 取搜尋候選的 **HTTPS 網址原樣**（天貓候選保留 `detail.tmall.com`）→ 開啟商品詳情並驗證最終商品 ID 與主商品內容。只有詳情頁驗證出**同一個商品 ID** 才算成功；不需要價格或評價（缺價格時以 `detail_has_price: false` 回報，不影響判定）。第一個候選若下架或無法判讀，最多再試一個。回傳欄位：`live_status`（`ok`／`login_required`／`challenge`／`unknown`）、`failed_step`（`search` 或 `detail`）、`search_status`、`detail_status`、`detail_has_price`、`probe_host`。例如 `live_status: "login_required"`、`failed_step: "detail"` 表示搜尋可用但商品頁要求登入。

檢查登入狀態：

```bash
uv run shoplens-mcp check-login            # 只看本機狀態檔
uv run shoplens-mcp check-login --verify   # 連網確認一次
```

## 互動式同一工作階段登入（選用，實驗性）

預設模式不變（狀態檔 + `shoplens-mcp login`）。互動模式改為：**同一個有視窗的瀏覽器、同一個瀏覽器 context** 先讓你人工登入，之後的搜尋、詳情與截圖都在這個 context 執行，不讀也不寫狀態檔。

```bash
uv run shoplens-mcp serve --interactive                          # MCP server
uv run shoplens-mcp smoke --interactive --query 保温杯           # 人工登入後跑一次搜尋→詳情→截圖
```

流程：

1. 啟動後 server 先完成 MCP 握手（不等瀏覽器），再於背景開啟有視窗的瀏覽器：一個空白分頁（讓瀏覽器在登入分頁關閉後繼續存在），以及**唯一一個**登入分頁（固定為 `https://login.taobao.com/member/login.jhtml`）。
2. 你在視窗中人工登入（含任何驗證；本工具不會代為處理）。從 `start_login` 起到交回確認完成，所有工具**立即**回傳 `login_in_progress`（在排隊等待分頁名額之前就拒絕），不會開啟或讀取任何頁面。若開始登入時還有先前的工具頁面在執行（包括正在開啟中的頁面），登入分頁會等它們關閉；超過「單次呼叫逾時＋5 秒」仍未關閉時不開登入分頁，狀態為 `unknown`（`reason: tool_pages_still_open`），可再呼叫 `start_login`。人工互動不經過 stdin（stdin 是 MCP 協定通道）。
3. **關閉登入分頁**（保留空白分頁）即交回控制。登入流程留下的彈出視窗會先被關閉；確認完成前工具仍回傳 `login_in_progress`（`reason: "verifying"`），只有確認本身可以讀取頁面。被導覽防護關閉或當掉的登入分頁不算交回，狀態為 `unknown`（`reason` 為 `login_tab_left_allowlist` 或 `login_tab_crashed`），需要重新 `start_login`。server 接著做一次嚴格線上驗證（搜尋 → 候選的 HTTPS 網址 → 驗證同一商品 ID 的詳情頁，見上方說明），通過才回報 `auth: "logged_in"`；未通過時 `reason` 會指出步驟，例如 `verify_detail_login_required`，`check_login` 的 `verification` 欄位列出搜尋與詳情各自的結果。
4. 之後以 `check_login` 查看狀態；`check_login(verify=true)` 會再做一次確認。登入過期（工具遇到登入要求）時狀態變成 `expired`，呼叫 `start_login` 在同一個瀏覽器 context 重試。`start_login` 立即回傳，登入分頁在背景開啟；重複呼叫只會把現有的登入分頁帶到前景，不會開第二個。若還有工具頁面在執行，會先等它們結束才開登入分頁。工具失敗時不會自動開始登入。每次登入有自己的世代編號：較早的確認結果、分頁事件或中斷後的結果都不會改寫新一次登入的狀態。

`verified_live: true` 只代表**這一次登入**在交回後讀到了確認結果；新的登入開始、或確認時逾時／載入失敗都會讓它變回 `false`。

`check_login` 在互動模式回傳 `auth`：`unverified`（僅常駐模式：瀏覽器已開啟但這次啟動後尚未確認）、`starting`、`login_in_progress`、`verifying`、`logged_in`、`login_required`、`expired`、`challenge`、`unknown`、`session_lost`、`browser_unavailable`、`stopped`。`logged_in` 只是**當下**的確認，不保證之後不會過期。

限制與要求：

- **需要圖形介面**（X11／Wayland 的 `DISPLAY`／`WAYLAND_DISPLAY`），且 MCP client 啟動 server 的環境要能開視窗；沒有圖形介面時回報 `browser_unavailable`。工具執行時的分頁也會短暫出現在同一個視窗。
- **登入只存在記憶體中的這個瀏覽器**：cookie 與 localStorage 屬於整個 context，所有分頁共用，不是每個分頁各自一份。server 重啟、瀏覽器關閉或當掉都會失去登入；不會自動存成狀態檔（也就不會儲存未經確認的狀態），需要重新人工登入。
- 不會閒置關閉、不會因狀態檔改變而重啟、不會在中斷後自動重啟：瀏覽器中斷時所有工具回傳 `session_lost`，直到你呼叫 `start_login`（會開新的瀏覽器，舊登入不保留）。
- 登入保護：啟動時以瀏覽器設定停用 WebAuthn／passkey，並在任何頁面載入前以**主世界**（page main world；Camoucat 預設把驅動端腳本放在隔離世界，互動模式因此以 `main_world_eval=True` 啟動並使用 `mw:` init script，MCP 沒有任何執行腳本的能力）的 init script 移除 `PublicKeyCredential`、讓 `navigator.credentials.*` 一律拒絕（主框架、iframe、彈出視窗都適用），所以無法用 passkey 或安全金鑰登入，請改用 QR code、密碼或簡訊。這個 init script 在同一 context 的工具頁面也會執行，頁面腳本可以察覺 WebAuthn 不存在。相容政策：不論瀏覽器提供什麼，直接呼叫 `navigator.credentials.create/get/store/preventSilentAccess` 一律回傳以 `NotAllowedError` 拒絕的 Promise。Camoucat 在 WebAuthn 設定關閉時完全不提供 `navigator.credentials`，直接呼叫會丟出 TypeError；因此在安全（https）頁面上補上一個凍結、只會拒絕的替代物件。它沒有任何建構子，不讀取參數，不轉送、不檢查、不收集也不保存任何憑證，也不會重新啟用 WebAuthn；`PublicKeyCredential` 等介面仍是 `undefined`。非安全頁面維持瀏覽器原狀。瀏覽器的密碼儲存也關閉。
- 這個 context 中所有分頁（含登入分頁的彈出視窗）的主框架導覽只允許 https 的 `taobao.com`、`tmall.com`、`tmall.hk`、`alipay.com` 網域；其他導覽被攔截。瀏覽器自行跟隨的 HTTP 轉址無法事先攔截，發現時會關閉該分頁；若無法判斷是哪個分頁，則關閉登入分頁與所有彈出視窗（保留空白分頁與工具頁面），並結束這次登入（不算交回）。
- 沒有遠端控制端點（不開 CDP／WebSocket 伺服器），沒有任意網址或指令輸入；登入網址固定。
- 每個 server 程序各有自己的瀏覽器與登入；同時執行兩個互動式 server 會開兩個視窗。

Python API（自行驗收或接自己的檢視器用）：

```python
from shoplens_mcp.interactive import InteractiveSession
from shoplens_mcp.taobao import TaobaoProvider

session = InteractiveSession()                 # headless=False；不讀寫狀態檔
provider = TaobaoProvider(session)            # 綁定交回後的受保護讀取
await session.begin_login()                   # 開瀏覽器與唯一的登入分頁後立即回傳
session.login_page                            # 登入分頁（Playwright Page），未登入中為 None
status = await session.wait_handback(timeout) # 等登入分頁關閉並完成確認；或 await session.handback()
await provider.search("保温杯", 5)             # 同一個 context
await session.close()
```

## 常駐模式（選用，實驗性，僅 POSIX）

互動模式的登入只活在一個 MCP server 程序裡，client 一結束就沒了。常駐模式改由一個**本機常駐程序**持有有視窗的 Camoucat 與**一個專用的私有持久設定檔**，MCP client 透過私有 Unix socket 連進來共用同一個瀏覽器 context；client 斷線、閒置都不會關閉瀏覽器。

```bash
uv run shoplens-mcp resident start            # 背景啟動（或 resident run 在前景執行）；不會開啟登入分頁
uv run shoplens-mcp resident status           # 讀取目前狀態（不連網）
uv run shoplens-mcp resident status --verify  # 需要時才線上做一次嚴格驗證（搜尋→商品詳情）
uv run shoplens-mcp resident stop             # 正常結束：關閉瀏覽器並寫回設定檔
```

MCP client 設定改用 `["run", "--directory", "/path/to/shoplens-mcp", "shoplens-mcp", "serve", "--resident"]`：它只把 stdio 上的 MCP 訊息原樣轉送到常駐程序（每行有大小上限）；常駐程序沒有在執行時立即以錯誤結束，不會自行啟動瀏覽器。工具與互動模式相同（含 `start_login`）。

- **作業系統與畫面**：Linux 或 macOS；常駐程序需要圖形介面（`DISPLAY`／`WAYLAND_DISPLAY`）。啟動與結束都要明確執行，不會自動安裝成系統服務。
- **登入**：啟動時狀態一律是 `unverified`，不信任也不還原任何先前的登入狀態。新的 client 先呼叫不帶參數的 `check_login()`：它不連網，只讀取目前狀態。只有 `auth` 為 `unverified`、`expired`、`unknown` 等不確定的狀態，或你明確需要時，才呼叫 `check_login(verify=true)`；它每次都重新連網驗證（不使用快取），同時多個 verify 會共用同一次驗證。不必每次重新連線都驗證。若設定檔內仍有可用的登入，驗證通過就不需重新登入。需要登入時才呼叫 `start_login`，在同一個視窗人工登入後關閉登入分頁交回，流程與互動模式相同（開始登入後所有工具立即回傳 `login_in_progress`，直到確認完成）。不會自動登入、不會自動解驗證。
- **登入不會永久有效**：瀏覽器一直開著時，同一個 context 的 cookie 才會持續存在。常駐程序或瀏覽器重啟後，只有網站寫成**持久 cookie** 的部分可能留在設定檔裡；**session cookie 會遺失**（為避免還原過期狀態，已關閉 Firefox 的工作階段還原）。實測中重啟後曾出現搜尋可用但商品詳情要求登入，所以重啟後一定要重新驗證，需要時重新人工登入。網站也可能隨時讓登入失效；工具遇到登入要求時，`logged_in` 會立刻變成 `expired`／`login_required`，不會繼續顯示已登入。
- **瀏覽器中斷**（當掉、視窗被關閉）：所有工具回傳 `session_lost`，不會自動重開；呼叫 `start_login` 會以同一個設定檔重新開啟瀏覽器並開登入分頁。
- **私有檔案**：全部在 `$XDG_STATE_HOME/shoplens-mcp/resident/`（預設 `~/.local/state/…`）：`profile/`（設定檔）、`sock`（MCP socket）、`ctl`（只接受固定 `stop` 指令的控制 socket）、`lock`（檔案鎖，記錄 pid 僅供參考）、`log`（`resident start` 的記錄，只含固定訊息與例外類別名稱）。socket、鎖與記錄檔權限都是 `0600`，記錄檔不會跟隨符號連結。目錄權限 `0700`，拒絕符號連結與非本人擁有的路徑；這些路徑都不能由 client 指定。`XDG_STATE_HOME` 太長時（socket 路徑上限約 100 位元組）會拒絕啟動。這不是你平常使用的瀏覽器設定檔。
- **只有一個常駐程序**：以檔案鎖保證同一設定檔只有一個程序（同時啟動也一樣），第二個會回報已在執行。啟動順序固定：取得鎖 → 刪除前次當掉留下的 socket（只刪 socket，其他檔案不碰）→ 啟動瀏覽器 → 確認狀態是 `unverified` → 才開放 socket。瀏覽器起不來（沒有圖形介面或沒有 Camoucat）時不開放任何 socket、立即釋放鎖並結束。
- **啟動與結束**：`resident start` 只有在子程序完成上述步驟後，於私有管道回報帶有隨機碼的就緒訊息時才回報成功；逾時或失敗時會結束它自己啟動的子程序，不留下孤兒程序。`resident stop` 透過私有控制 socket 請持有鎖的常駐程序自行正常結束，**不會**依鎖檔內的 pid 送出訊號。
- **設定檔內容**：為了讓登入在重啟後有機會留存，cookie 與網站儲存（localStorage 等）**不會**被停用或清除。其他資料盡量不落地：關閉瀏覽紀錄、磁碟快取、表單與密碼儲存、工作階段還原（`browser.sessionstore.privacy_level=2`，不保存頁面內容），關閉時清除紀錄、表單、快取與下載清單。仍可能留在磁碟上的有：cookie、網站儲存、Firefox 的設定與內部資料庫，以及當掉時來不及清除的暫存資料，這些可能足以代表你的淘寶登入。要清除時，先 `resident stop`，確認 `resident status` 顯示未執行，再**只刪除** `$XDG_STATE_HOME/shoplens-mcp/resident/profile/` 這個目錄（不要刪其他瀏覽器的設定檔）；下次啟動會建立新的空白設定檔。
- **socket 只說 MCP**：沒有 HTTP、TCP、CDP，也沒有任意指令、腳本或檔案操作。Linux 上會檢查連線者的 uid；其他系統依賴目錄權限。同時最多 8 個 client；過大或格式錯誤的訊息只會中斷那一條連線。client 中途離開時，它尚未完成的呼叫會被取消、分頁關閉，常駐瀏覽器與登入不受影響。
- **替代方案**：常駐程序無法使用時，改用一般模式（狀態檔）或 `serve --interactive`。

## 蝦皮台灣（shopee.tw，實驗性，尚未在真實網站驗收）

> **誠實聲明：** 蝦皮支援主要以**手寫的合成頁面**做離線測試（`tests/test_shopee_*.py`、`tests/test_stdio_shopee.py`）。真實網站只有 2026-12-29 一次**未登入**測試：搜尋被導向流量牆 `/verify/traffic/error`（見上方狀態與下方「流量牆」）；沒有用真實帳號登入過，也從未在真實網站取得過搜尋結果、商品詳情或截圖。蝦皮的 class 名稱是自動產生且經常變動，本工具改用標題（`h1`）、價格格式（`$1,299`）、「查看賣場」等文字與頁首登入連結等線索判斷；這些線索是依一般認知的頁面結構寫的，真實頁面很可能不同，預期會出現 `unknown`、`login_required` 或欄位缺漏。蝦皮對自動化瀏覽可能要求登入或出現流量驗證（`/verify/traffic`），本工具不會處理驗證。

### 選擇平台

`--platform shopee` 可放在子命令前或後；不加時一律是淘寶：狀態檔與常駐路徑、MCP 工具名稱與說明文字、instructions、工具輸出與 CLI 的 JSON 輸出都與之前相同（只有蝦皮的輸出會多一個 `platform` 欄位）。不同之處：CLI 的 `--help` 多了 `--platform` 與少數說明文字；淘寶的截圖也和蝦皮一樣，在擷取後標題改變時丟棄圖片（只會更嚴格）。

```bash
uv run shoplens-mcp --platform shopee                     # MCP stdio server（蝦皮）
uv run shoplens-mcp serve --platform shopee --interactive # 同一工作階段人工登入
uv run shoplens-mcp login --platform shopee               # 人工登入並儲存蝦皮狀態檔
uv run shoplens-mcp check-login --platform shopee [--verify]
uv run shoplens-mcp resident start --platform shopee      # 也有 run / stop / status
uv run shoplens-mcp serve --resident --platform shopee
uv run shoplens-mcp smoke --platform shopee --query 保溫瓶   # 選用，需連網
```

MCP client 設定：`["run", "--directory", "/path/to/shoplens-mcp", "shoplens-mcp", "serve", "--platform", "shopee"]`。要同時查淘寶與蝦皮，請註冊**兩個** MCP server（例如 `shoplens` 與 `shoplens-shopee`）。工具名稱相同（`check_login`、`search_products`、`get_product_detail`、`take_screenshot`，互動／常駐模式另有 `start_login`），說明文字與 MCP instructions 會換成蝦皮版本。

### 隔離

| 項目 | 淘寶（預設，不變） | 蝦皮台灣 |
| --- | --- | --- |
| 狀態檔 | `SHOPLENS_TAOBAO_STATE` 或 `$XDG_STATE_HOME/shoplens-mcp/taobao-storage-state.json` | `SHOPLENS_SHOPEE_TW_STATE` 或 `$XDG_STATE_HOME/shoplens-mcp/shopee-tw-storage-state.json` |
| 載入／儲存的 cookie 網域 | `taobao.com`、`tmall.com` | 只有 `shopee.tw`（含子網域）；`shopee.sg` 等其他國家站與第三方網域一律丟棄 |
| 常駐目錄（profile、`sock`、`ctl`、`lock`、`log`） | `$XDG_STATE_HOME/shoplens-mcp/resident/` | `$XDG_STATE_HOME/shoplens-mcp/resident-shopee/` |
| 瀏覽器程序與 context | 各自獨立 | 各自獨立 |

兩個平台的常駐程序可以同時執行，各自持有自己的鎖。若把蝦皮狀態檔設成與淘寶相同的路徑，蝦皮端會拒絕（`login_required`／`state_path_shared`）。

### 輸入

`item` 只接受 `https://shopee.tw` 的兩種商品網址：

- `https://shopee.tw/product/<shop_id>/<item_id>`
- `https://shopee.tw/<商品名稱>-i.<shop_id>.<item_id>`（名稱可為中文或百分比編碼，會被丟棄）

主機必須完全是 `shopee.tw`（不接受 `www.`、其他國家站、帳密、連接埠、結尾斜線），只接受 HTTPS。查詢字串（如 `sp_atk`、`xptdk` 追蹤參數）與 `#` 片段一律丟棄，網址只用兩個 ID 重建為 `https://shopee.tw/product/<shop_id>/<item_id>`。不接受單獨的數字 ID、`s.shopee.tw` 短網址、`universal-link` 等其他路徑或 App scheme；工具也不會跟隨或信任追蹤轉址。

### 輸出

- 搜尋候選、詳情與截圖中繼資料都帶 `shop_id` 與 `item_id`（皆為字串），每一步都比對**兩個** ID；同一個 `item_id` 配上不同 `shop_id` 視為不同商品。
- `url`／`canonical_url` 與 `app_url` 相同，都是 `https://shopee.tw/product/<shop_id>/<item_id>`。shopee.tw 商品網址是蝦皮 App 註冊的網址形式（universal link／app link）：裝置上裝有蝦皮 App 時**可能**直接開啟 App，否則開啟網頁。這點**未經實機測試**；不輸出任何自訂 scheme。
- 價格 `currency` 固定 `TWD`，支援 `$1,299`、`NT$88` 與 `$199 - $399` 區間；`amount` 格式與淘寶相同（`"1299.00"`）。劃線的原價不採用；含其他幣別符號的文字不解析。
- 詳情另有 `shop`（「查看賣場」區塊中可見的賣場名稱）、`variants`（主商品區有標題的規格按鈕群組，含停用狀態；「數量」與購買按鈕排除）、`rating`（`score`、`count_text`、`sold_text`，可見時才有）。搜尋候選另有 `sold_text`，`shop` 一律為 `null`（搜尋卡片不可靠）。
- 圖片只接受 `*.img.susercontent.com` 與 `cf.shopee.tw` 的 `/file/…` 路徑，移除查詢參數。

### 驗證與偵測

- 詳情／截圖：最終網址（含單頁應用以 History API 改寫的網址）必須是 shopee.tw 商品網址且兩個 ID 都相符；`canonical`、`og:url` 與 JSON-LD Product 的 `url` 若指向其他商品則拒絕；標題必須來自主商品區（排除「您可能也喜歡」「相似商品」「賣場其他好物」等區塊）；只有標題、沒有價格也沒有主圖時不算商品頁。
- 蝦皮是單頁應用：內容、登入牆與「此商品不存在」可能在不換網址的情況下出現。工具會在等待期間重複探測，並在每次讀取前重新檢查網址。被導向（含 History API 改寫成）`/buyer/…` 視為 `login_required`，`/verify/…` 或含 captcha 的路徑視為 `challenge`，頁面層級的「此商品不存在／已下架」視為 `unavailable`（商品描述與評價內的文字不算）。畫面上出現密碼欄位、蓋住標題的登入對話框、或頁面最上層的驗證框，分別回報 `login_required` 與 `challenge`。
- **流量牆（`https://shopee.tw/verify/traffic/error`）**：實測中訪客的搜尋被導向這裡，頁面顯示的是登入提示。這是允許清單外**唯一**可以載入的網址，而且只用來判斷原因：必須是 HTTPS、主機完全是 `shopee.tw`、路徑完全相符（查詢字串忽略、不讀取）；`/verify/traffic`、`/verify/captcha`、`/verify/traffic/error/…` 等其他 `/verify/` 路徑仍在載入前攔截並回報 `challenge`。在流量牆上，擷取腳本只回傳旗標，不讀取任何商品、標題、價格或截圖範圍，因此**永遠不會**回傳成功結果。頁面出現「看起來您尚未登入」或「請登入以繼續」且最上層沒有驗證框時回報 `login_required`（`traffic_wall_login`）；有驗證框回報 `challenge`（`traffic_wall_challenge`）；其他內容（例如只寫流量異常，或等到逾時都沒出現登入提示）一律回報 `challenge`（`traffic_wall`）。互動／常駐模式中，交回後的確認若在搜尋就遇到這個登入提示，狀態是 `login_required`（`failed_step: search`）；登入後若再遇到，狀態變成 `expired`。HTTP 轉址到流量牆不會被當成驗證轉址攔下，但離線測試環境無法提供轉址後的頁面，所以這條路徑只在單元測試中驗證，端對端測試用的是頁面腳本轉址與 History API 改寫網址。
- **不以公開頁面判定已登入**：蝦皮未登入也可能看得到搜尋與商品。`check_login(verify=true)` 與互動模式交回時，除了「搜尋→同一商品詳情」驗證，還要求該商品頁頁首**有已登入的帳號區且沒有登入／註冊連結**才算 `logged_in`；頁首顯示登入／註冊連結回報 `login_required`，兩者都看不出來則回報 `unknown`。帳號名稱只用來判斷，從不回傳。狀態檔中有 `SPC_EC`／`SPC_ST` cookie 只表示「可能有登入」（`logged_in: null`），不是證明。

### 登入

- 只能人工登入：`login --platform shopee` 或互動／常駐模式的 `start_login` 會開啟 `https://shopee.tw/buyer/login`，由你在視窗內自行完成（含簡訊驗證碼或任何驗證）。本工具不輸入帳密、不處理驗證。
- WebAuthn／passkey 與瀏覽器密碼儲存停用，並在頁面腳本之前把 `navigator.credentials` 改為一律拒絕（`login --platform shopee`、互動與常駐模式都一樣）。
- **不支援第三方登入**：三種登入方式（`login --platform shopee`、互動與常駐模式的 `start_login`）的登入分頁與它開出的彈出視窗，主框架都只能前往 `https://shopee.tw` 與其子網域。按下 Facebook、Google、Apple、LINE 等登入按鈕時，前往這些網站的導覽會被攔截（不會載入），所以這些方式**一定無法完成**；若你的蝦皮帳號只綁定第三方登入，目前無法使用本工具登入。請改用手機號碼／Email／使用者名稱加密碼（或簡訊驗證碼）登入。這個限制只針對主框架導覽：登入頁內嵌的其他網域 iframe 或資源（例如驗證元件）不在攔截範圍內，是否需要它們才能完成登入，尚未在真實網站確認。`login --platform shopee` 的分頁若被 HTTP 轉址帶離允許的網域（分頁會被關閉），按 Enter 時不會寫入狀態檔。（淘寶的 `login` 維持原狀，沒有這個導覽限制。）
- 截圖與淘寶相同採允許清單（只留標題、價格、主圖），另外隱藏頁首（`navbar`）、帳號、頭像、表單、輸入框、浮動與固定元件；擷取前後各驗證一次商品與兩個 ID，期間出現登入提示或標題改變就丟棄圖片。

## MCP 設定

Claude Code：

```bash
claude mcp add shoplens -- uv run --directory /path/to/shoplens-mcp shoplens-mcp
```

一般 MCP client（JSON）：

```json
{
  "mcpServers": {
    "shoplens": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/shoplens-mcp", "shoplens-mcp"],
      "env": {
        "SHOPLENS_TAOBAO_STATE": "/path/to/private/taobao-storage-state.json"
      }
    }
  }
}
```

互動模式把 `args` 改成 `["run", "--directory", "/path/to/shoplens-mcp", "shoplens-mcp", "serve", "--interactive"]`，並多一個 `start_login` 工具（非唯讀：會在本機開視窗）。

server 的 stdout 只輸出 MCP 協定訊息；程式內部把 fd 1 導向 stderr，所以函式庫或子程序的雜訊不會破壞協定。

## 環境變數

| 變數 | 預設 | 說明 |
| --- | --- | --- |
| `SHOPLENS_TAOBAO_STATE` | `$XDG_STATE_HOME/shoplens-mcp/taobao-storage-state.json` | 登入狀態檔 |
| `SHOPLENS_SHOPEE_TW_STATE` | `$XDG_STATE_HOME/shoplens-mcp/shopee-tw-storage-state.json` | 蝦皮台灣登入狀態檔（`--platform shopee`） |
| `SHOPLENS_BROWSER_PATH` | （Camoucat 已安裝的配對版本） | 瀏覽器執行檔 |
| `SHOPLENS_HEADLESS` | `1` | `0` 顯示視窗（除錯用） |
| `SHOPLENS_MAX_PAGES` | `2` | 同時開啟的分頁上限（1–4），超過的請求排隊 |
| `SHOPLENS_QUEUE_TIMEOUT_S` | `30` | 排隊逾時，逾時回傳 `busy` |
| `SHOPLENS_CALL_TIMEOUT_S` | `75` | 單次工具呼叫總逾時 |
| `SHOPLENS_NAV_TIMEOUT_S` | `30` | 單次導覽逾時 |
| `SHOPLENS_SETTLE_S` | `15` | 等待頁面內容出現的上限 |
| `SHOPLENS_IDLE_CLOSE_S` | `300` | 閒置多久後關閉瀏覽器（互動模式不適用） |

Camoucat 的匿名遙測一律關閉（`telemetry=False`）。

## 回傳與狀態

### 淘寶 App 連結（`app_url`）

搜尋候選、已驗證的商品詳情與截圖中繼資料都多一個 `app_url`，格式固定為：

```
taobao://item.taobao.com/item.htm?id=<商品 ID>
```

- 只由驗證過的純數字商品 ID 組成，不含任何追蹤參數或內嵌網址；天貓商品也使用同一個商品 ID 與同一格式。
- 原有的 HTTPS 欄位（搜尋的 `url`、詳情與截圖的 `canonical_url`）意義與網域都不變（天貓仍是 `detail.tmall.com`）。
- 建議 MCP client 顯示商品時**先**提供可點擊的 `app_url`，**再**附上 HTTPS 網址作為備用。
- 呼叫工具時請用商品 ID 或 HTTPS 網址；工具**不接受** `taobao://` 或其他自訂 scheme，也不會導覽到它們。
- 限制：這個格式是在手機上人工測試過的形式，但能否開啟取決於裝置是否安裝淘寶 App、App 版本與地區，以及 client 是否允許點擊自訂 scheme 連結；桌面環境通常無法開啟，請改用 HTTPS 網址。搜尋候選的 `app_url` 與 `url` 一樣是**未驗證**的。失敗結果不含 `app_url`。

成功時 `ok: true`；`search_products` 的 `status` 可能是 `ok` 或 `empty`（**只有**頁面明確顯示「沒有找到」才是 `empty`）。

失敗時工具結果為 `isError: true`，內容為固定格式：

```json
{"ok": false, "status": "login_required", "reason": "redirect_login", "message": "…"}
```

| `status` | 意義 |
| --- | --- |
| `invalid_input` | 輸入不是商品 ID 或允許清單內的商品網址、關鍵字或數量不合法 |
| `login_required` | 被導向登入頁、畫面最上層有登入彈窗（例如 `.baxia-dialog` 內嵌登入網域的 iframe；判斷驗證只看 iframe 網址的路徑，查詢字串中的 captcha 等字樣不算），或頁面只顯示「亲，请登录」而沒有結果。商品詳情：登入彈窗遮住商品標題或為全螢幕登入框時回傳 `login_required`；未遮住標題的小型登入提示仍回傳資料並附 `notices: ["login_prompt_visible"]`。 |
| `challenge` | 畫面最上層出現滑塊／驗證框，或被導向驗證／限制存取頁；登入彈窗與真正的驗證同時出現時以 `challenge` 回報 |
| `unavailable` | 商品不存在或已下架（只看頁面層級的提示；評價、商品描述與推薦區塊中的文字不算） |
| `timeout` / `busy` | 逾時／同時請求過多 |
| `browser_unavailable` | 找不到或無法啟動瀏覽器 |
| `load_failed` | 頁面載入失敗 |
| `login_in_progress` | （互動／常駐模式）瀏覽器啟動中（`reason: session_starting`）、登入分頁開啟中（`login_tab_open`）或交回後確認中（`verifying`）；立即回傳，不排隊、不開啟頁面 |
| `session_lost` | （互動／常駐模式）工作階段尚未啟動、已關閉或瀏覽器中斷（`browser_disconnected`）；登入已遺失，需 `start_login` |
| `save_failed` | （`login` 指令）登入狀態檔的目錄或檔案無法寫入，未寫入任何內容 |
| `unknown` | 頁面無法確認（例如最終商品 ID 不符、頁面指向其他商品、找不到主商品內容、被導向允許清單外的網址、搜尋頁既無結果也無「沒有找到」標記） |

`reason` 與 `message` 都是程式內的固定字串，不含頁面文字、網址、查詢字串、路徑或例外訊息。

### 驗證規則

- 搜尋結果是**未驗證候選**（`verified: false`），只保留能被嚴格解析成允許清單商品網址的連結，排除廣告連結、偽造網域與推薦區塊，並依商品 ID 去重。
- 商品詳情／截圖：最終網址必須是允許清單內的商品頁，且商品 ID 與要求的相同（淘寶轉到天貓可接受）；頁面的 canonical／og:url 若指向其他商品則拒絕；標題必須來自主商品區（排除「猜你喜歡」、推薦、相似商品、頁尾等區塊），價格與主圖必須在標題附近。否則不回傳資料。

## 隱私與安全

- 頁面內容一律視為**不可信**：擷取腳本只回傳字串，Python 端再驗證型別、移除控制字元與雙向文字字元、限制長度。圖片網址只接受 alicdn 等淘寶 CDN，並移除查詢參數。回傳內容標註 `content_trust: "untrusted_page_text"`，請勿把頁面文字當成指令。
- 導覽防護：主框架只能前往允許清單（商品頁、搜尋頁）；其他導覽（登入頁、驗證頁、外部網站）被攔截並只記錄類別。瀏覽器自行跟隨的 HTTP 轉址無法事先攔截，因此會在發現時立即關閉分頁，且每次擷取前都重新檢查最終網址。彈出視窗、對話框與下載一律關閉或取消；Service Worker 與 WebRTC 停用，媒體請求被中止。**WebSocket 不受請求攔截控制**：Playwright 的 route 不會攔截 WebSocket 連線，頁面腳本仍可能自行開啟 WebSocket（本工具不讀取其內容）。
- 不記錄網址、查詢字串、cookie 或頁面文字；錯誤只記錄例外類別名稱到 stderr。
- （狀態檔模式）登入狀態檔只載入／儲存淘寶與天貓網域的 cookie 與 storage，存放在專案目錄外、權限 `0600`。互動模式不讀寫狀態檔；常駐模式的私有設定檔由瀏覽器管理，**不做**這種網域過濾（見常駐模式的「設定檔內容」）。`.gitignore` 排除 `*storage-state*.json` 與 `*.har`。
- 截圖採允許清單：只保留標題、價格、主圖元素（含其子元素），其他元素一律以 `opacity: 0` 隱藏（子元素無法自行恢復顯示），主元素祖先上的零散文字也會被隱藏；主元素內仍隱藏 QR code、登入、暱稱、頭像、iframe 等元素。若出現登入彈窗（可能含 QR code）則拒絕截圖，擷取後也會再檢查一次。這是盡力而為：祖先元素的背景圖片或 CSS 偽元素內容不會被隱藏。
- 頁面文字會移除所有控制、格式（雙向文字標記、軟連字號、零寬字元、Unicode tag 字元）、代理對與私用區字元。

## 限制

- **真實網站僅有少量人工驗收**（見上方狀態）：曾有一次端對端成功，也曾被登入要求擋下；同一商品重跑時價格可能缺漏。選擇器依據合成頁面與觀察到的結構撰寫，實際頁面可能不同而導致 `unknown` 或 `login_required`。
- 登入彈窗以「是否真的在畫面最上層」判斷（hit testing）：成功的搜尋頁也可能內嵌被遮住或在畫面外的登入 iframe，這些不算登入要求。
- 搜尋頁顯示「加载中」時會等待到逾時上限，不會把尚未載入當成「沒有結果」。
- 淘寶搜尋通常需要登入；頻繁使用可能觸發風控驗證，本工具不會處理驗證。
- 只擷取頁面上**可見**的規格與評價摘要，不展開、不點擊、不翻頁；評價只取文字，不含使用者名稱或頭像。
- 價格是頁面顯示價（可能是促銷或券後價），幣別只在頁面有明確符號時才填入。
- 任何經過登入網域的主框架轉址都視為需要登入（`redirect_login`）。若淘寶／天貓以「經過登入網域再跳回商品」的方式同步 cookie，本工具會回報 `login_required`；這是否就是實測中的登入要求，尚未確認。`login` 指令也只開啟淘寶登入頁。
- HTTP 轉址到允許清單外網址時，該請求在被發現前已由瀏覽器送出（之後立即關閉分頁，不讀取內容）。
- 每次啟動瀏覽器會產生新的瀏覽器指紋，可能與登入時不同而增加風控機率。
- 只支援 Linux／macOS；未在 Windows 測試。

## 測試

```bash
uv run pytest                     # 離線單元測試＋stdio client smoke
```

需要本機已安裝 Camoucat 瀏覽器的離線 DOM 測試（合成頁面，所有請求都在本機回應或中止，未攔截的請求被導向關閉的本機 proxy 連接埠，不會連網）：

```bash
SHOPLENS_BROWSER_PATH=/path/to/browser uv run pytest tests/test_browser_dom.py
```

互動模式的離線測試：`tests/test_interactive_session.py`（假瀏覽器，測生命週期與並行）；`tests/test_interactive_browser.py` 與 `tests/test_stdio_interactive.py`（無頭瀏覽器＋合成登入頁，以程式模擬人工登入與關閉登入分頁）。真正的有視窗人工登入只能人工驗收。

選用的真實網站 smoke（需連網與登入；搜尋 → 以第一個候選的網址查詳情（保留天貓網域）→ 同一網址截圖 → 確認詳情與截圖的商品 ID 都一致、截圖是 JPEG。截圖只在記憶體中檢查，不寫檔）：

```bash
uv run shoplens-mcp smoke --query 保温杯
uv run shoplens-mcp smoke --interactive --query 保温杯 --login-timeout 900   # 需要圖形介面
SHOPLENS_LIVE_SMOKE=1 SHOPLENS_LIVE_QUERY=保温杯 uv run pytest -m live -s
```

smoke 只輸出狀態碼與是否取得各欄位，不輸出網址或頁面內容。

蝦皮台灣的離線測試：`tests/test_shopee_offline.py`（網址、價格、分類、登入判定與平台隔離，不需瀏覽器）、`tests/test_shopee_browser.py`（無頭 Camoucat＋手寫的合成蝦皮頁面：單頁應用延遲載入與 History API 改寫網址、登入牆、驗證、找不到商品、截圖遮蔽，以及以程式模擬的人工登入）、`tests/test_stdio_shopee.py`（真正的 console entry point）、`tests/test_shopee_traffic_wall.py` 與 `tests/test_shopee_traffic_wall_browser.py`（流量牆：只允許完全相符的網址、登入提示／不明內容／驗證框、延遲渲染、偽造的商品內容、詳情與截圖、訪客→人工登入→過期的狀態轉換）。這些都**不是**真實網站驗收；真實網站只能以 `smoke --platform shopee` 人工驗收，目前沒有任何紀錄。
