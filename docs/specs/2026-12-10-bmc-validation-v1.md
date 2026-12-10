# BMC 驗證套件 v1

狀態：已確認（第 4 版，2026-12-10；第 3 版確認後，使用者再決定加入溫度 sensor、POST 狀態改用 Journal 判斷、接受 NAT 例外）

## 背景

這個專案用 QEMU 開機真正的 OpenBMC 韌體，寫一套自動驗證工具，涵蓋：建立測試案例、比對管理介面回報和系統實際狀態、確認重新啟動後的行為、整理時間點和 log、維護回歸項目。

可行性實測見 `docs/research/2026-12-10-qemu-openbmc-spike.md`。e3c246d4i（x86 主機板）映像檔跑在 QEMU `ast2500-evb` 上，加上用 QMP 控制 GPIO 的主機板模擬器。**已實測可行**的項目：

- Redfish `On`、`GracefulShutdown`、`ForceOff`、`ForceRestart`、`PowerCycle`。
- IPMI `chassis power on`、`soft`、`off`、`reset`、`cycle`。
- 主機板模擬器在沒有 BMC 指令時把 PWROK 拉低，BMC 會偵測到掉電。
- 錯誤密碼被拒，而且不會鎖住帳號（鎖定門檻為 0）。
- 用 ReadOnly 角色建立帳號，讀取成功，送 Reset 被拒（403）。

第 3 版確認後，設計階段又實測了：BMC 冷重開（約 57～61 秒恢復）、溫度 sensor（只有 Redfish 看得到）、POST 狀態（只有 Redfish 的 BMC Journal 看得到）、一輪查詢時間（中位數約 0.3 秒）。結果見技術設計。

## 使用者原話

- 「我想做一個BMC的demo項目」
- 模擬環境選「QEMU 跑 OpenBMC」；romulus 開機流程跑不完時，決定「試 x86 映像檔」。
- 範圍：「驗證工具＋回歸報告」。第一版要「電源操作＋交叉比對」「故障注入」「壓力回歸」「BMC 資訊與帳號」。
- 展示方式：「一個指令跑完＋報告」。
- 報告：「HTML 報告＋JUnit XML」，「繁體中文，測項名稱用英文」。
- 不一致的判定：「有寬限時間」。時間內兩邊都對上就通過，不一致的時間窗記在報告裡當觀察。
- 真的 BMC 行為和預期不同時：「判失敗，列為『發現』」。要把某項改成「觀察」時，先問使用者。
- 主機關著時送 PowerCycle、BMC 回成功但不動作：「算『觀察』」。
- exit code 要區分只有已知發現和出現新問題：「分開」。
- 壓力回歸：「預設 5 次，可調整」。
- 數值型 sensor：「設計時先試，可行才加」。
- POST 狀態：「設計時再找，找不到就列發現」。
- BMC 重開機：「設計時實測，不行就移到之後」。
- 失敗處理：「繼續跑完，最後總結」。
- 設計實測後，溫度 sensor：「加進來」。只驗 Redfish，因為 IPMI 看不到。
- 設計實測後，POST 狀態（Redfish 的 BMC Journal 算不算對外回報）：「算，改用 Journal 判斷」。
- 設計實測後，BMC 可以透過 QEMU 的 NAT 連外：「接受，寫進文件」。
- 設計實測後，掉電測項要不要扣掉 BMC 自己的 CPU 告警：「排除 CPU 告警」。
- 時程：「照完整流程，沒有硬性期限」。
- 規格提出的數值和預設（收斂 15 秒、PowerCycle 30 秒、就緒 300 秒、斷線 180 秒、「全程維持」以實際電源為準、每次從乾淨映像檔開始）：「全部接受」。

## 目標

在 WSL 下一個指令，就能從乾淨的 OpenBMC 開始，自動跑完電源、交叉比對、故障注入、帳號和壓力測試，最後產生一份給人看的 HTML 報告和一份給 CI 讀的 JUnit XML。成功的判斷：

- 預設設定下，一個指令跑完。除了「已知發現」綁定的測項，其他測項全部通過；exit code 能分出「只有已知發現」和「出現新問題」。
- 讀者看報告，就能看懂每項測什麼、結果如何、工具抓到哪些 BMC 問題，以及 IPMI、Redfish 和實際電源在每個時間點的狀態。
- 典型耗時目標約 10 分鐘，報告會列出實際耗時。這是目標，不是驗收門檻。

## 名詞

- **BMC**：QEMU 裡跑的 OpenBMC（e3c246d4i 映像檔）。
- **主機板模擬器**：透過 QMP 讀寫 BMC 的 GPIO，扮演主機板。它回應電源鍵和 Reset，控制 PWROK 和 BIOS POST 完成兩個訊號，也能依指令製造故障。QEMU 的 QMP 同時只接受一個連線，所以 GPIO 只由模擬器控制，其他程式要透過模擬器讀狀態、下故障指令。
- **實際電源**：主機板模擬器內部記錄的主機電源狀態（主機有沒有電）。平常它和 PWROK 腳位一致；QEMU 重置時腳位會被清成 0，但實際電源不變，模擬器會再把腳位寫回去。報告的時間軸分開顯示「實際電源」和「BMC 端 PWROK 腳位」。
- **三方狀態**：同一輪查詢得到的 IPMI `chassis power status`、Redfish `Systems/system` 的 `PowerState`，以及實際電源。一輪查詢中，IPMI 和 Redfish 可以同時查。值的對應：

  | 來源 | 視為 On | 視為 Off | 視為轉換中 |
  |---|---|---|---|
  | IPMI | `Chassis Power is on` | `Chassis Power is off` | （沒有） |
  | Redfish | `On` | `Off` | `PoweringOn`、`PoweringOff` |
  | 實際電源 | 有電 | 沒電 | （沒有） |

  查詢失敗（逾時、連不上）記成「無法取得」。
- **收斂時間**：操作送出後，三方狀態都要到達預期值的最長等待時間，預設 15 秒。
- **不一致時間窗**：連續幾輪查詢中，三方狀態不全相同（含轉換中）的一段時間。每輪查詢記錄開始和結束時間，一輪查詢花的時間也寫進報告，讓讀者分辨不一致是不是查詢時間差造成的。不一致時間窗是附在測項上的註記，不是測項的結果。
- **測項**：一個檢查點，對應 `junit.xml` 的一個 testcase，有固定的英文名稱（例如 `fault_pwrok_drop_event_logged`）。一條驗收標準可以包含好幾個測項。
- **測項結果**：每個測項只有一種結果。
  - 通過。
  - 失敗：BMC 行為和預期不同（發現）、工具判定錯誤，或逾時。
  - 已知發現：失敗，而且三個條件都成立：這個測項列在「已知發現」裡；映像檔 sha256 和設定檔記錄的值一致；BMC 資料都成功讀完，確認是那一項已知發現描述的行為。工具出錯、指令逾時、資料讀取或解析失敗，一律不算已知發現。
  - 無法執行：前置狀態帶不到、BMC 或模擬器中途失聯、被 Ctrl+C 中斷。
  - 觀察：只記錄行為、不判對錯的測項（目前只有 AC-12）。
- **發現**：真的 BMC 行為和預期不同。報告另外列成「發現的問題」，寫出預期、實際和證據。

## 範圍

**這次要做：**

- 一個指令完成整個流程：準備乾淨映像檔、開機 QEMU、啟動主機板模擬器、等 BMC 就緒、跑測試、關閉環境、產生報告。
- 電源操作測試，IPMI 和 Redfish 各自下指令，比對三方狀態。
- 故障注入：PWROK 突然掉電、BIOS POST 一直沒完成、BMC 自己重開機。
- BMC 資訊與帳號：韌體版本、inventory、事件紀錄可讀；錯誤密碼被拒；唯讀帳號不能控制電源。
- 溫度 sensor：改變模擬的主機板溫度，驗 Redfish 的健康狀態跟著門檻變化。
- 壓力回歸：連續電源循環，次數可調整。
- HTML 報告、JUnit XML 和原始 log。

**之後再做：**

- 溫度以外的數值型 sensor（電壓、風扇等）。QEMU 的電壓值是亂跳的，不能拿來驗證。溫度 sensor 的 IPMI 比對也不做，這個映像檔的 IPMI SDR 看不到它。
- 韌體更新測試、遠端主控台（KVM／SOL）。
- 歷次報告的比較和趨勢圖。

**不做：**

- 實體伺服器或實體 BMC。
- 自己編譯或修改原始 OpenBMC 映像檔。
- 網頁儀表板。
- 對 127.0.0.1 以外的主機送 IPMI 或 Redfish 指令。

## 行為規格

### 執行

1. 使用者在 WSL 的專案目錄執行 `python3 -m bmclab run`（設計可以另外提供短指令），可選參數：
   - 壓力回歸次數，1～1000，預設 5。
   - 報告輸出位置，預設 `reports/<執行時間>/`。
2. 工具檢查前置條件：映像檔存在、`qemu-system-arm` 和 `ipmitool` 已安裝、要用的本機埠沒被佔用、參數合法、報告輸出位置可以寫入。不符合時印出原因和處理方式，不開機。
3. 映像檔的 sha256 和設定檔記錄的預期值不同時，照樣執行，但在報告的環境區和命令列顯示警告，而且這次執行不套用「已知發現」（相關測項失敗時算一般失敗）。
4. 從原始映像檔複製一份新的可寫副本，每次執行都從乾淨狀態開始。原始映像檔不修改，執行結束後刪除副本。
5. 開機 QEMU 和主機板模擬器，等 BMC 的 Redfish 和 IPMI 都能回應，最多等 300 秒。
6. 依序執行測試：BMC 資訊與帳號 → 溫度 sensor → 電源操作 → 故障注入 → 壓力回歸。每個測項開始前，把主機帶回需要的起始狀態；帶不回去時，該測項標成無法執行。
7. 測試期間持續查詢三方狀態，每秒至少一輪，作為時間軸。
8. 命令列印出每個測項的開始和結果；結束時印出各種結果的數量、報告位置，並說明 exit code 的意思（例如「失敗都是已知發現」）。
9. 全部跑完或被中斷後，關閉主機板模擬器和 QEMU，產生報告。
10. exit code：
    - 0：沒有失敗、已知發現和無法執行（觀察不影響）。
    - 3：只有已知發現，沒有其他失敗或無法執行。
    - 1：有失敗或無法執行的測項（包括 Ctrl+C 和主機板模擬器中途結束）。
    - 2：前置條件不符、參數錯誤，或 BMC 沒有在 300 秒內就緒。

### 判定

- 每個測項在收斂時間內，三方狀態都到達預期值才算通過。
- 收斂前出現的不一致時間窗不算失敗，附在測項上當註記，列出開始時間、長度和三方各自的值。
- 例外：測項說明「實際電源全程維持某狀態」時（AC-10、AC-17、AC-20），實際電源只要變過一次就判失敗。IPMI 和 Redfish 在過程中短暫不同，仍然只是註記。
- 預期依 IPMI 和 Redfish 標準，以及一般 BMC 驗證的做法訂定。真的 BMC 和預期不同就判失敗，列成「發現」，不可以為了讓測試通過而改預期。要把某個測項改成觀察，先問使用者。
- 已知發現綁在特定測項。同一條驗收標準裡的其他測項失敗時，是新的失敗，不算已知發現。

### 報告

報告用繁體中文，測項名稱、指令和狀態值保留英文（例如 `power_force_off_redfish`、`PowerState=Off`）。每次執行產生一個資料夾，預設放在專案的 `reports/<執行時間>/`（不進 git，不自動清理）：

- `report.html`：一個檔案，離線也能開。包含：
  - 摘要：通過、失敗、已知發現、無法執行、觀察各幾個測項；有不一致時間窗註記的測項幾個；總耗時；exit code 和它的意思。
  - 發現的問題：每項寫預期、實際、證據，並標出是不是已知發現。
  - 環境：映像檔名稱和 sha256（不符合預期值時顯示警告）、QEMU 版本、BMC 韌體版本、執行時間。
  - 每個測項：名稱、測什麼、結果、耗時、失敗原因、不一致時間窗。
  - 三方狀態時間軸，加上 BMC 端 PWROK 腳位，標出不一致時間窗和每輪查詢花的時間。
  - 壓力回歸統計：成功次數、每次耗時的最短、平均、最長。
  - 失敗、已知發現或觀察的測項，附上相關的指令紀錄和 log 片段。
- `junit.xml`：每個測項一個 testcase。
  - 失敗和已知發現都用 failure。已知發現的 failure message 以 `[已知發現 KF-x]` 開頭，其他失敗不加。
  - 無法執行用 skipped 並寫原因。
  - 觀察用一般 testcase，在 `system-out` 寫觀察內容。
- 原始 log：QEMU 主控台輸出、主機板模擬器的訊號紀錄、每一個送出的 IPMI 和 Redfish 指令與回應。所有密碼（含建立帳號的請求內容）都換成 `***`。

## 已知發現

開發時已實測確認，這個映像檔（sha256 `d58b9b1a…f6607b1d`）會出現。只有映像檔 sha256 和設定檔一致時才套用：

- KF-1：測項 `fault_pwrok_drop_event_logged`（AC-15）。主機突然掉電後，IPMI SEL 和 Redfish EventLog 都沒有新增任何紀錄。預期是 BMC 要留下事件紀錄，供事後追查。

## 驗收標準

除非另外註明，都是對真的 QEMU OpenBMC 實際執行一次 `python3 -m bmclab run`（預設參數）後檢查。各 AC 列出的測項名稱是建議，設計可以調整，但每個檢查點都要是獨立的測項。

### 執行與環境

- AC-1：預設參數執行，從開機到產生報告不需要人介入。除了已知發現綁定的測項，其他測項都是通過或觀察。exit code 為 3（沒有已知發現時為 0）。產生 `report.html`、`junit.xml` 和原始 log，報告列出總耗時。
- AC-2：執行前後，原始映像檔的 sha256 不變，可寫副本在結束後被刪除。連續執行兩次，第二次的結果不受第一次影響（例如第一次建立的唯讀帳號，第二次開始時不存在）。
- AC-3：執行結束後（包括正常結束和執行中按 Ctrl+C），沒有殘留的 QEMU 或主機板模擬器程序，用到的本機埠都已釋放。按 Ctrl+C 時仍要產生報告，未完成的測項標成無法執行，exit code 為 1。
- AC-4：下列情況都不開機，印出原因和處理方式，exit code 為 2：
  - 映像檔不存在：印出映像檔應放的位置和下載方式。
  - `qemu-system-arm` 或 `ipmitool` 沒安裝：印出安裝指令。
  - 要用的本機埠被佔用：印出是哪個埠。
  - 壓力回歸次數不是 1～1000 的整數。
  - 報告輸出位置無法建立或無法寫入。
- AC-5：QEMU 和所有 IPMI、Redfish 連線都只用 127.0.0.1，QEMU 的埠轉發只綁 127.0.0.1。Redfish 的 HTTPS 憑證是 BMC 自簽的，只對 127.0.0.1 關閉憑證驗證。例外：QEMU 的 NAT 會讓 BMC 有辦法主動連到外部網路，擋掉它會讓 IPMI 無法使用，使用者已接受，要寫進 README。（檢查設定和指令紀錄）
- AC-6：BMC 帳號密碼從設定檔或環境變數讀取，程式碼裡沒有寫死。傳給 ipmitool 的密碼不放在指令參數裡（例如用 `-E` 從環境變數讀）。唯讀測試帳號的密碼每次執行隨機產生，並符合 BMC 的密碼規則（設計階段確認）。原始 log、`junit.xml` 和 `report.html` 裡都找不到任何密碼明文。（自動測試檢查產出檔案；程式碼由 reviewer 檢查）
- AC-26：BMC 300 秒內沒有就緒時，不跑測試，仍產生報告（只有環境資訊和 QEMU 主控台 log），exit code 為 2。（用假的 BMC 做自動測試，納入 `verify.sh`）
- AC-27：映像檔 sha256 和設定檔不同時，命令列和報告環境區顯示警告；已知發現綁定的測項失敗時算一般失敗，exit code 為 1。（自動測試，納入 `verify.sh`）
- AC-28：執行時命令列印出每個測項的開始和結果；結束時印出各種結果的數量、報告位置和 exit code 的意思。（用假的 BMC 做自動測試，檢查輸出，納入 `verify.sh`）

### 電源操作與交叉比對

每個測項都從指定的起始狀態開始，在收斂時間（15 秒）內，IPMI、Redfish 和實際電源三方都到達預期狀態才算通過。IPMI 和 Redfish 的同一種操作是兩個測項。

- AC-7：主機關著時，Redfish `On` 和 IPMI `chassis power on` 各執行一次，主機開機：三方都為 On，且主機板模擬器記錄到 BIOS POST 完成。
- AC-8：主機開著時，Redfish `GracefulShutdown` 和 IPMI `chassis power soft` 各執行一次，三方都變成 Off。
- AC-9：主機開著時，Redfish `ForceOff` 和 IPMI `chassis power off` 各執行一次，三方都變成 Off。
- AC-10：主機開著時，Redfish `ForceRestart` 和 IPMI `chassis power reset` 各執行一次：
  - 實際電源全程維持 On。
  - 主機板模擬器記錄到一次 Reset 訊號，之後 BIOS POST 重新完成。
  - 收斂時間內 IPMI 和 Redfish 都回報 On。
- AC-11：主機開著時，Redfish `PowerCycle` 和 IPMI `chassis power cycle` 各執行一次：實際電源在 15 秒內變 Off，變 Off 後 30 秒內重新變 On，之後收斂時間內三方都為 On。任何一段超時都判失敗，寫出卡在哪一段。
- AC-12：主機關著時送 Redfish `PowerCycle`。記錄 HTTP 回應碼和之後 15 秒內的三方狀態，結果為「觀察」，不算通過或失敗。實測這個映像檔回 204，但主機維持 Off。
- AC-13：報告的時間軸每秒至少一輪三方狀態，並標出每輪查詢花的時間。有不一致時間窗時，列出開始時間、長度和三方各自的值。例如實測過的 ForceOff：約 4 秒內 Redfish 已回報 Off、IPMI 還回報 On，報告要能呈現這段時間窗。設計階段要量一輪查詢的時間；如果平行查詢也做不到每秒一輪，先回報使用者。
- AC-14：用假的 BMC 回應（不開 QEMU）做單元測試，納入 `verify.sh`：
  - 三方在收斂時間內一致時，判定通過。
  - 超過收斂時間仍不一致時，判定失敗，失敗原因寫出哪一方、什麼值。
  - 收斂前的不一致記成時間窗註記，不影響結果。
  - 轉換中的值（`PoweringOn`／`PoweringOff`）和「無法取得」照名詞表處理。
  - 已知發現只套用在綁定的測項，同一條 AC 的其他測項失敗時算一般失敗。

### 故障注入

- AC-15：主機開著時，主機板模擬器在沒有任何 BMC 指令的情況下把 PWROK 拉低（模擬突然掉電）。兩個測項：
  - `fault_pwrok_drop_power_off`：15 秒內 IPMI 和 Redfish 都回報 Off。
  - `fault_pwrok_drop_event_logged`：掉電後 15 秒內，IPMI SEL 或 Redfish EventLog 至少新增一筆紀錄（和掉電前比）。BMC 的 CPU 使用率告警也會寫進 SEL，用 Redfish 的 BMC Journal 認出來後要扣掉，不算掉電紀錄。目前的映像檔沒有新增，是已知發現 KF-1。
- AC-16：主機關著時開機，但主機板模擬器不讓 BIOS POST 完成。三個測項：
  - `fault_post_hold_power_on`：15 秒內電源為 On。
  - `fault_post_hold_reported_incomplete`：POST 卡住期間，Redfish 的 BMC Journal 讀得到，而且這次開機後沒有新增「POST 完成」的紀錄。
  - `fault_post_release_reported_complete`：讓 POST 完成後 15 秒內，BMC Journal 新增「POST 完成」的紀錄。
  - 只比這次開機之後新增的紀錄，以前留下的不算。放行後一直沒有出現「POST 完成」紀錄時，代表 Journal 分不出兩種狀態，`reported_incomplete` 也判失敗。要比對的紀錄文字寫在設計。
- AC-17：主機開著時，用 IPMI `mc reset cold` 讓 BMC 自己重開機：
  - 從送出指令到 BMC 恢復回應，實際電源全程為 On。
  - 模擬器收到 QEMU 重置事件後，到 BMC 重新驅動電源鍵和 Reset 腳位（腳位回到未按下的電位）之前，不把腳位的低電位當成按鍵。這段結束後，任何按鍵照常判斷。這段不能用固定秒數結束。
  - BMC 在 300 秒內恢復回應，恢復後 15 秒內 IPMI 和 Redfish 都回報 On。
  - 報告記錄 BMC 無法連線的時間長度（設計實測約 57～61 秒）。

### BMC 資訊與帳號

- AC-18：讀得到 BMC 韌體資訊，並寫進報告的環境區：
  - Redfish `Managers/bmc` 的 `FirmwareVersion` 和 IPMI `mc info` 的韌體版本都不是空值。
  - Redfish FirmwareInventory 至少 1 筆。
  - IPMI SEL 和 Redfish EventLog 都能讀取（可以是空的）。
- AC-19：用錯誤密碼連線，IPMI 建不起連線、Redfish 回 401，判定通過。之後用正確密碼，IPMI 和 Redfish 都還能正常連線。錯誤密碼的嘗試，IPMI 和 Redfish 各最多 3 次，ipmitool 的重試次數要限制住。
- AC-20：主機開著時，透過 Redfish 建立一個唯讀帳號（ReadOnly 角色），然後用它：
  - 讀 `Systems/system`，回 200。
  - 送 Reset（ResetType 為 `ForceOff`），被拒（回 401 或 403），而且之後 10 秒內實際電源全程維持 On。

### 溫度 sensor

- AC-29：用 QMP 改變模擬的主機板溫度，只看 Redfish 的溫度 sensor。依序設成正常、超過 Warning 門檻、超過 Critical 門檻、再降回正常，實際溫度值寫在設計。四個測項，每次改溫度後 15 秒內：
  - `sensor_temperature_normal`：Health 為 OK，而且讀值和設定的溫度差 2 度以內。
  - `sensor_temperature_warning`：Health 為 Warning。
  - `sensor_temperature_critical`：Health 為 Critical。
  - `sensor_temperature_recover`：降溫後 Health 回到 OK。
  - 測完不論成功或失敗，都把溫度設回正常值，不影響後面的測項。
  - 其他 sensor 的狀態（例如亂跳的電壓）不列入判定，也不列為發現。

### 壓力回歸

- AC-21：預設連續做 5 次電源循環。起始為 On，用 Redfish `PowerCycle`，每一次的判定和 AC-11 相同（含 30 秒上限）。報告列出成功次數和每次耗時的最短、平均、最長。用參數指定次數（例如 `--cycles 20`）時，跑指定次數。

### 失敗處理與報告

- AC-22：單項測試失敗時，繼續執行後面的項目，最後報告和 exit code 反映全部結果。（用假的 BMC 做自動測試，納入 `verify.sh`）
- AC-23：BMC 執行中途無法連線（不是 AC-17 那種預期的重開機）時，最多等 180 秒。恢復就繼續；等不到就把剩下的測項標成無法執行，照樣產生報告，exit code 為 1。主機板模擬器中途結束時，同樣把剩下的測項標成無法執行，報告寫明原因。（用假的 BMC 做自動測試，納入 `verify.sh`）
- AC-24：`junit.xml` 能被 Python 標準函式庫的 `xml.etree.ElementTree` 解析，符合 JUnit 的 `testsuite`／`testcase`／`failure`／`skipped` 結構。testcase 數、failure 數（失敗加已知發現）、skipped 數，都和 `report.html` 摘要一致；已知發現的 failure message 以 `[已知發現 KF-x]` 開頭。（自動測試，納入 `verify.sh`）
- AC-25：`report.html` 是單一檔案，不連任何外部網址也能完整顯示。（自動測試檢查檔案裡沒有外部 URL；畫面由使用者手動確認）

## 邊界與錯誤

- 前置條件不符、參數錯誤：見 AC-4，不開機，exit code 為 2。
- 映像檔 sha256 和預期不同：警告，照樣執行，不套用已知發現（AC-27）。
- BMC 300 秒內沒有就緒：見 AC-26。
- 單項測試失敗：繼續跑（AC-22）。
- BMC 中途連不上、主機板模擬器中途結束：見 AC-23。
- BMC 能回應但狀態卡住：由各測項的收斂時間和 AC-11 的 30 秒上限判失敗，繼續下一項。
- Ctrl+C：見 AC-3。

## 相依套件與執行環境

- 系統套件：`qemu-system-arm`、`ipmitool`，使用者已經安裝。
- Python：只用 WSL 內建的 Python 3.12 和標準函式庫。Redfish 用 `urllib`，JUnit 用 `xml.etree`，單元測試用 `unittest`，QMP 用 `socket` 和 `json`。不新增 pip 套件；設計如果需要任何套件，先問使用者。
- 映像檔：放在 `~/.local/share/bmc-lab/`。設定檔記錄映像檔名稱和預期 sha256。下載網址（Jenkins 只保留最新建置，這個網址之後會失效）：
  `https://jenkins.openbmc.org/job/latest-master/label=docker-builder,target=e3c246d4i/lastSuccessfulBuild/artifact/openbmc/build/tmp/deploy/images/e3c246d4i/obmc-phosphor-image-e3c246d4i-20261209025132.static.mtd`
- `.gitignore` 要排除 `reports/`、映像檔副本和 log。

## 成本、隱私、安全

- 成本：無。全部在本機執行，不用付費服務。
- 隱私：不碰使用者個人資料。報告和 log 只存在本機的報告資料夾，不送到外部。
- 安全：只連 127.0.0.1 轉發出來的 BMC 埠，只對 127.0.0.1 關閉 HTTPS 憑證驗證。QEMU 裡的 BMC 可以透過 NAT 連外，是已接受的例外（AC-5）。OpenBMC 預設帳密只出現在範例設定和文件裡；程式從設定檔或環境變數讀，密碼不出現在指令參數和產出檔案（AC-5、AC-6）。
- 映像檔、可寫副本和報告都不進 git。

## 未決問題

- 映像檔備份：Jenkins 只保留最新建置。實作時先用試跑下載的版本，設定檔記錄 sha256，不符合時警告並不套用已知發現。要不要另外備份到別處，之後再議。

## 任務拆分（粗略）

1. 環境管理：映像檔副本、QEMU 啟停、就緒等待、清理。
2. 主機板模擬器：QMP GPIO、電源鍵和 Reset 回應、故障注入指令、處理 QEMU 重置事件。
3. BMC 用戶端：IPMI（呼叫 ipmitool）和 Redfish，含逾時、重試和密碼遮蔽。
4. 測試框架：狀態查詢、收斂判定、不一致時間窗、測項結果、已知發現、失敗後繼續。
5. 測試案例：電源、故障注入、資訊與帳號、溫度 sensor、壓力回歸。
6. 報告：HTML、JUnit XML、原始 log。
7. `verify.sh` 和單元測試（假的 BMC）。
