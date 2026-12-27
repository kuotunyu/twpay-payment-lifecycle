# 本機測試流程（ECPay Stage）

綠界的背景通知要送到可由外部連線的 HTTPS 網址，不能使用 localhost。
本機測試因此需要一條公開通道；回傳網址會逐筆帶在建單參數中，每次通道網址
改變時只要更新 `.env` 的 `BASE_URL`。

> 建議使用 cloudflared Quick Tunnel：免費且不需帳號。ngrok 也可使用。

## 事前準備

1. 複製 `.env.example` 為 `.env`，再依註解連結填入綠界官方公開測試特店資料。
   NewebPay 欄位可留空；測試金鑰仍只保存在 `.env`。
2. 安裝 cloudflared：`winget install Cloudflare.cloudflared`。
3. 安裝專案相依套件：`uv sync --all-groups`。

## 啟動

```powershell
# 終端機 1：啟動服務
uv run python -m uvicorn twpay_checkout.main:app --port 8000

# 終端機 2：建立公開通道，記下輸出的 https://xxxx.trycloudflare.com
cloudflared tunnel --url http://localhost:8000

# 終端機 3：更新 BASE_URL
uv run python scripts/update_tunnel_url.py https://xxxx.trycloudflare.com

# 回到終端機 1，以 Ctrl+C 停止後重新啟動服務
```

開啟 <http://localhost:8000> 操作商店。金流頁面完成後會回到通道網址的訂單頁；
要進營運台，請另開 <http://localhost:8000/admin/operations>。

> 通道開著時，拿到網址的人都能開啟商店與訂單頁。營運台與通知稽核頁（`/admin/*`）
> 沒有登入機制，因此只接受從 `localhost` 或 `127.0.0.1` 直接開啟，經上述 HTTP 通道
> 進來會回 403；營運台的操作也只接受從營運頁本身送出，其他網站代送的表單會回 403。
> 本機限制看的是 Host 與轉送標頭，不能取代登入：請勿改用 TCP 通道、自架反向
> 代理或 `--host 0.0.0.0` 對外開放。
> 測試結束後請關閉通道。

## 建議驗證路徑

| # | 路徑 | 操作 | 預期結果 |
|---|---|---|---|
| 1 | 信用卡單次付款 | 測試卡 `4311-9511-1111-1111`、未來效期、CVV `123`、OTP `1234` | ReturnURL 驗簽與金額核對通過，訂單成為 `paid` |
| 2 | ATM 取號與入帳 | 完成取號，再到綠界測試後台對該筆執行模擬付款 | `pending → awaiting_payment → paid` |
| 3 | 定期定額 | 選擇「每月一次，共 3 期」，用同一張測試卡與 OTP 完成首期 | 訂單 `paid`、訂閱 `active`、成功期數 1/3 |
| 4 | 主動查詢復原 | 到 <http://localhost:8000/admin/operations> 查詢單次訂單或訂閱 | 同步綠界狀態，必要時補回本機漏記的首期扣款 |
| 5 | 終止定期扣款 | 在營運台終止仍為 `active` 的訂閱 | 綠界回覆成功，本機訂閱成為 `canceled`；再次查詢應顯示 `ExecStatus=0` |
| 6 | 退款策略 | 對已付款訂單送出退款模擬 | 建立可稽核、冪等的 `SIMULATED` 紀錄，不呼叫正式環境 API |
| 7 | 對帳 | 在營運台上傳 ECPay CSV，或使用 CLI 匯入 | 依日期基準核對金額、付款狀態與交易編號，標出缺漏、重複及衝突，不修改訂單 |

定期定額第二期之後的 `PeriodReturnURL` 無法在同一天等待真實月週期觸發；
成功、失敗、重複通知與金額不符等情境由整合測試覆蓋。

## 對帳 CLI

```powershell
# 匯入按付款日產生的 CSV
uv run python scripts/reconcile_ecpay.py --file .\ecpay-report.csv --begin 2026-07-01 --end 2026-07-31 --date-basis paid

# 若檔案按建單日產生，請明確選擇 created
uv run python scripts/reconcile_ecpay.py --file .\orders.csv --begin 2026-07-01 --end 2026-07-31 --date-basis created
```

### 離線重現

執行 `uv run python -m pytest -q tests/test_reconciliation.py`。測試使用合成訂單及記憶體 SQLite。網頁測試透過 TestClient 上傳，CLI 測試會攔截下載並回傳合成 CSV，不需啟動服務。

以下資料代表同一張訂單收到兩種金額。交換兩列仍應得到一筆 `conflicting_rows`、零筆相符，摘要為 `raw=2 unique=1 duplicates=1`。行號跟著來源調整。

```csv
MerchantTradeNo,TradeNo,TradeAmt,PaymentStatus
T1,GW1,900,1
T1,GW1,450,1
```

### 如何選擇日期

- 營運台與 CLI 預設為付款日 `paid`。舊版固定以建單日查詢，沿用這種報表請選 `created`。預設日期採台北時間，營運台為今天，CLI 為昨天。檔案須先按所選基準和期間篩選。匯入只涵蓋一般訂單與訂閱首期。續扣、退款與撥款仍須分開查核。
- 起訖日都包含在內。付款日採本機 `paid_at`，例如 7 日建單、8 日付款，8 日報表漏列才會標為 `missing_gateway`。通知或補單未提供付款時間時，原有流程可能已記入處理當下的時間，跨日需人工確認。
- 本期建單且無付款時間時，付款日報表會排除未出現在檔案中的未付款單，並在稽核備註顯示排除數。檔案列入的未付款單要查核，已付款卻缺日期則列為 `unknown_payment_date`。若 CSV 引用了其他期間的本機訂單，先查單號再核對期間，已知日期超出範圍會列 `outside_period`。本機比對數包含這些待查單。
- `--download-stage` 會連線到測試環境，固定按付款日（`DateType=2`），預設取前一天，尚未實測。離線示範請使用上述測試或 `--file`。

### 判讀結果

檔案採 UTF-8，可含 BOM。必要欄為 `MerchantTradeNo`、`TradeAmt`、`PaymentStatus`，同時支援原有中文別名。依[綠界對帳媒體檔規格](https://developers.ecpay.com.tw/2896/)，V2、V3 對應「廠商訂單編號、綠界訂單編號、交易金額、付款狀態」，V1 對應「特店訂單編號、綠界交易序號、交易金額、付款結果」。這裡只驗證這些欄名與合成值，無法涵蓋所有實際匯出格式。付款成功的單據若缺任一方的 `TradeNo`，列為 `unverified_trade`。檔案或本批本機訂單的交易號跨單重用時，原本相符的單也會改列 `shared_trade`。金額須為正整數元，可用引號包住千分位數字。付款狀態可用 `1` 或 `0` 表示已付或未付，空白與未知值不能判為相符。

- 檔案有對應日期欄時，付款日核對「付款日期」，建單日核對「訂單日期」或「交易日期」。支援年、月、日以連字號或斜線分隔，可附時分秒。明示時區才換算至台北，既有無時區的本機時間沿用原值。空白、無效或日期不同會列為 `date_mismatch`。沒有對應欄時，只依本機時間選取，不拿建單日代替付款日。
- 退款金額欄有非空且非零的內容，或有退款日期時，該單須另查。測試中的付款狀態代表本工具接受的字串，不能把 API 篩選參數當成所有實際檔案的值。建單日只有待付款或等待入帳、無付款紀錄的單可與未付狀態相符。
- 缺標頭、重複指定同欄、資料欄數錯誤或空單號會使整批失敗。只有合法標頭的空報表仍會核對本機缺漏，兩邊都無可比資料時另行提示。CLI 找不到檔案或無法讀取時會先停止，不會建立一份空報表。
- 每批每單保留一個結果。衝突會優先標示 `conflicting_rows`，不挑任一列當成正確值。完全重複且原可平帳的訂單標示 `duplicate_rows`。多個交易編號可能涉及不同期扣款，必須另查，不能由此判定重複入帳。
- `raw` 為非空資料列數，`unique` 是唯一單號數，`duplicates` 是兩者之差。`invalid` 計算金額或狀態無效的列，可與重複列重疊。營運台與 CLI 顯示有來源列的差異行號與欄位。來源列數與判定單數是不同層級的統計。
- CLI 成功產生報告時回傳 0。`completed` 代表比對完成，仍須查看 `differences` 與逐單結果。匯入失敗回傳 1。重匯會記錄新的一批，既有報告不重算。啟動時會新增 `reconciliation_audit` 附表，舊報告沒有來源計數時另行標明。

## 自動驗證

```powershell
uv run python -m pytest -q
uv build
```

## 疑難排解

- **收不到通知**：確認公開通道仍存活、`.env` 的 `BASE_URL` 是最新網址，且服務已重新啟動。
- **通知持續重送**：綠界未收到 `1|OK`；請查看伺服器紀錄與通知稽核頁。
- **Stage 偶發 5xx**：稍後重試，並以主動查詢判斷交易最終狀態。
- **退款只有模擬**：本專案沒有串接綠界的退款 API（官方文件列有測試端點，但尚未實測），只做政策模擬，避免誤打正式環境。

已完成的真實測試紀錄見 [e2e-results.md](e2e-results.md)。
