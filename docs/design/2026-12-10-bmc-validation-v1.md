# BMC 驗證套件 v1 技術設計

規格：docs/specs/2026-12-10-bmc-validation-v1.md（第 4 版）
狀態：已確認（2026-12-10，使用者決定直接開工；最後一次修改未經第 3 輪審查）

## 做法摘要

一個 Python 套件 `bmclab`，只用標準函式庫，單一程序加幾條執行緒。主執行緒依序跑測項，「主機板模擬器」執行緒獨佔 QMP，「輪詢」執行緒每 0.5 秒查一輪三方狀態。QEMU 是唯一的長駐子程序，`ipmitool` 每次呼叫一個短命子程序。測項只依賴可替換的介面（BMC 用戶端、模擬器、時鐘），單元測試用假的 BMC 和假時鐘跑完整流程，不開 QEMU。

## 實測結果（2026-12-10）

原始映像檔 sha256 `d58b9b1a95b9655197928b8aacc7b8ac615b8ac59bdc82036fbd7bb8f6607b1d`，QEMU 8.2.2。標「最終環境」的是加掛 FRU 和 tmp421 後重測的。

### 最終環境和原環境比較

| 項目 | 原環境 | 最終環境 |
|---|---|---|
| IPMI 和 Redfish 就緒 | 52～56 秒 | 56～58 秒（3 次）；溫度 sensor 和 Redfish 幾乎同時可讀 |
| On 到 POST 完成 | 約 3.2 秒 | 3.1～3.3 秒 |
| Soft／ForceOff | 0.7／4.3 秒 | 0.6～0.8／4.3～4.6 秒 |
| Reset 到 POST 重新完成 | 未計時 | 約 3.5 秒 |
| PowerCycle 到 POST 完成 | 約 12.7 秒 | 約 12.4 秒（Off 4.0、On 5.3、POST 3.1） |
| PWROK 掉電到三方 Off | 0.4 秒 | 0.4～0.9 秒（6 次） |
| BMC 冷重開 | 約 57 秒 | 61.4、61.1 秒（2 次），恢復後三方 On |
| 一輪查詢（電源操作中） | 中位 317、最大 547 毫秒 | 中位 334、p95 464、最大 746 毫秒 |

結論：加掛後原本的測試都成立。IPMI、Redfish 各種電源操作都重跑過。

### 溫度 sensor（AC-29）

- 設定 30.5 → 54.5 → 60.5 → 30.5 度，讀值 30／54／60／30，Health 依序 OK／Warning／Critical／OK，**每段 0.4～1.1 秒**。共 7 輪 28 段全部正確（關機 2 輪、開機 4 輪、冷重開後 1 輪）。
- **主機開著和關著行為相同**，所以不需要特定起始狀態。Critical 不會讓主機關機。
- 一律設 x.5 度：QEMU 設整數度時讀值少 1 度。Warning 門檻 54、Critical 門檻 55，54.5 度落在中間。
- 設定前的初始值是 0 度，Health 也是 OK，所以 normal 一定要同時比讀值。
- 冷重開後 QEMU 裡的溫度值還在（設 41.5、重開後讀 41），sensor 約 62 秒後恢復。

### SEL 和 EventLog（影響 AC-15）

- **電壓告警不會寫進 SEL，也不會寫進 EventLog。**EventLog 全程 0 筆。
- **但 SEL 會被別的東西寫入：**BMC 的 `health-monitor` 在 CPU 使用率跨過門檻時新增 SEL（回到 80% 以下、升到 Critical 都會）。3 次實驗都出現過，大約在就緒後 1～3 分鐘，重負載前後也會。單次執行最多看到 5 筆，時間不固定。
- 這些 SEL 的內容全部一樣（`System Event #0x01`、`020000`、`Undetermined system hardware failure`），**從 IPMI 分不出是不是掉電造成的**。Redfish Journal 分得出來：每筆告警都有一行 `health-monitor: OPENBMC_MESSAGE_ID={…Metric.Threshold…}`。對照 5 筆，SEL 和 Journal 的時間**都在同一秒**。升到 Critical 時，Journal 會再多一行 `ASSERT: Health Metric CPU…`，但 SEL 只有一筆。
- **Redfish 回傳的 Journal 訊息完整，沒有被截斷。**實測抓到 CPU 升到 Critical 的告警，873 字元，JSON 解得開，按 `Id` 單獨讀也一樣；4 筆 `OPENBMC_MESSAGE_ID` 紀錄都和 BMC 本機 `journalctl` 完全相同。
- 逐筆讀 4 筆 SEL 花 1.1 秒。讀不存在的編號回 `rsp=0xcb`，所以 `0xcb` 不一定代表清單是空的。
- 6 次 PWROK 掉電的 15 秒內，SEL 和 EventLog 都沒有新增，**KF-1 重現**。碰巧撞上 CPU 告警時會誤判成通過，所以要扣除（規則見「AC-15 的扣除規則」）。
- 開機另有 3 筆 SEL：`RebootCause`、`InventoryAdded`（加掛 FRU 才有）、`StateChanged`，最後一筆會在就緒後才出現。

### Redfish BMC Journal（AC-16）

- 卡住 POST 時沒有完成紀錄，放行後 1.0～1.3 秒就讀到，3 次都一樣。
- 每筆的 `Id` 是 base64，解開是 systemd 游標：`s=…;i=<16 進位流水號>;b=<開機識別碼>;m=…;t=…;x=…`。
- Journal 每秒約增加 20 筆，幾乎都是我們自己輪詢造成的登入紀錄。5 分鐘約 7800 筆，BMC 的上限是 64 MB，目前只用 11 MB。
- 一頁最多 1000 筆，有 `nextLink`。只拿筆數約 0.3 秒，讀 200 筆含取筆數共 0.7～1.3 秒，整頁 1000 筆 2.7 秒。
- 讀取期間一輪查詢最大 918 毫秒，偶爾會記一次「無法取得」。
- BMC 時鐘停在映像檔的日期，沒看到跳動，但它有開對時服務，可能連上外網後跳掉，所以不用時間比對。

### 開機與腳位（影響模擬器）

- BMC 重置後（含第一次開機），GPIO 變成輸入、讀值 0。約 37.5 秒後才把 PSOUT、RESETCON 設成輸出。
- RESETCON 會停在 0，直到 BMC 下一次寫同組 GPIO 才變 1（推測是 QEMU 在腳位還是輸入時丟掉輸出值），所以「等兩支腳位都變高」永遠等不到。
- 解法是模擬上拉電阻：重置後由模擬器用 `qom-set` 把兩支腳位寫成 1，之後真的按鍵和 Reset 脈衝都判斷正確。
- 用 QMP `human-monitor-command` 的 `xp /1wx 0x1e780004` 讀方向暫存器：bit 25 是 PSOUT、bit 27 是 RESETCON，1 是輸出。

### 帳號與密碼（原環境）

- 規則：8～20 字元、至少 2 類字元、不能有長遞增序列。
- 唯讀帳號讀取 200、ForceOff 403。
- 錯誤密碼：Redfish 401，但整個 Redfish 會停約 1.8 秒。IPMI 密碼錯和連不上的最後一行訊息一樣，加 `-v` 看到 `RAKP 2 HMAC is invalid` 才是密碼錯。
- QEMU `restrict=on` 不能用，會擋掉 IPMI 的 UDP 回覆。

## 要改的地方

| 檔案或模組 | 改什麼 | 對應 AC |
|---|---|---|
| `bmclab/types.py` | 共用型別、例外、介面、exit code 計算 | 全部 |
| `bmclab/__main__.py`、`session.py` | 參數、訊號、一次執行的流程和清理 | AC-1～4、22、23、26～28 |
| `bmclab/config.py`、`bmclab.toml`、`bmclab.local.example.toml` | 設定和帳密（`tomllib`） | AC-5、6、27 |
| `bmclab/preflight.py`、`qemu.py`、`fru.py` | 前置檢查、QEMU 啟停、產生 FRU | AC-2～5、29 |
| `bmclab/board.py` | QMP、主機板模擬器 | AC-7～12、15～17、29 |
| `bmclab/clients.py`、`redact.py` | IPMI、Redfish、Journal、指令紀錄、遮蔽 | AC-5、6、16、19 |
| `bmclab/poller.py`、`framework.py` | 輪詢、時間窗、失聯、判定、情境執行器 | AC-13、14、22、23、27 |
| `bmclab/sel.py` | AC-15 的 CPU 告警扣除 | AC-15 |
| `bmclab/cases/info.py`、`sensor.py`、`power.py`、`fault.py`、`stress.py` | 測項 | AC-7～12、15～21、29 |
| `bmclab/report.py` | HTML、JUnit、CSV | AC-1、13、24、25 |
| `README.md` | 怎麼跑、看報告、exit code、NAT 例外 | AC-5 |
| `tests/` | `unittest` 和 `tests/fakes.py` | AC-14、22～28 |
| `scripts/verify.sh`、`scripts/mutations.txt`、`.gitignore` | 檢查、破壞項目、忽略 `bmclab.local.toml` | — |

## 資料模型與遷移

無資料庫、無遷移。以下型別全部由 T0 定在 `bmclab/types.py`，其他任務只用不改。時間一律是 `time.monotonic()`，`RunReport.wall_start` 用來換算牆上時間。

```
State  = On | Off | Transition | NA
Status = pass | fail | known | blocked | observe

Round(seq, start, end, ipmi, redfish, power, pwrok, raw)      # 一輪查詢
Window(kind, start, end, samples)      # kind: mismatch | no_data；samples 是每輪的三方值和耗時
BoardEvent(t, kind, detail)            # power_on, power_off(soft/forced/fault), reset_pulse,
                                       # post_complete, qemu_reset, guard_end
CommandRecord(t, duration, channel, request, response, test)  # 已遮蔽
SelEntry(record_id, timestamp, sensor_type, sensor_num, event_type, data)   # 解自原始位元組
JournalEntry(id, created, message)
TestResult(name, title, ac, status, finding, start, end, reason, expected, actual, evidence, kf, extra)
   # finding：發現代碼，只有測項明確判定出某個發現時才有值，見「已知發現怎麼套用」
KnownFinding(id, test, finding)
JournalMark(position, id, boot_id, seq)
CycleStat(index, ok, off_s, on_s, converge_s, total_s, reason)
EnvInfo(image_name, image_sha256, sha_ok, qemu_version, bmc_version_redfish, bmc_version_ipmi)
RunReport(wall_start, duration, outcome, exit_code, exit_meaning, env, results, rounds, windows,
          board_events, commands, cycles, bmc_reset_outage_s, console_log_path, warnings)
   # outcome: completed | interrupted | not_ready；report.py 的唯一輸入
```

例外也全部定在這裡：

| 例外 | 意思 | 執行器記成 |
|---|---|---|
| `CheckFailed(reason, finding=None, expected, actual)` | 測項判定失敗 | 失敗 |
| `CheckBlocked(reason)` | 測項無法判斷 | 無法執行 |
| `TransportError` | 連不上或逾時，沒有回應 | 依「等待和逾時怎麼判」 |
| `ReadError` | 有回應但內容不完整、解析不了 | 失敗，不帶 `finding` |
| `JournalRotated`（`ReadError` 的子類別） | 標記已被輪替掉 | 同上 |
| `BmcLost`、`BoardLost` | BMC 失聯、模擬器不在 | 無法執行 |

`exit_code(outcome, results)` 也在這裡：`not_ready` 是 2，`interrupted` 是 1，其餘照規格。

介面（`typing.Protocol`）：

```
Board:  snapshot() -> BoardState(power, post_done, pwrok, psout, reset, guard, alive, error)
        events_since(t) -> list[BoardEvent]
        drop_pwrok(); hold_post(); release_post(); set_temperature(celsius)
        start(); stop()
Ipmi:   power_status(timeout); chassis(op); sel_entries() -> list[SelEntry]; mc_info(); cold_reset(); try_password(pw)
Redfish: get(path, timeout, auth=None); post(path, body, timeout, auth=None)
        # 有 HTTP 回應一律回傳 (code, json)；連不上才丟 TransportError
JournalReader: mark() -> JournalMark; read_since(mark, before=0) -> list[JournalEntry]
        # 可能丟 TransportError、ReadError、JournalRotated
Redactor: add(secret); redact(text) -> str
Clock:  now(); sleep(s)
RoundSource: read(seq) -> Round        # 查一輪，含 0.9 秒上限和丟棄遲到的值
Poller: step()                         # 同步的一輪：讀一輪、寫進時間軸、更新失聯和時間窗
        rounds(); lost(); expected_outage() -> context manager
```

實作放在：`Redactor` 在 `redact.py`，`JournalReader` 在 `clients.py`，`Poller` 和 `RoundSource` 在 `poller.py`。

**假時鐘怎麼驅動輪詢**：判斷邏輯全部在 `Poller.step()`，它是同步的，自己不開執行緒。

- 正式執行：一條很薄的執行緒，迴圈只有 `step()` 和等到下一個 0.5 秒。
- 單元測試：**完全不開執行緒**。`FakeClock.every(0.5, poller.step)` 登記後，`FakeClock.sleep(s)` 一格一格往前走，時間到了就在同一條執行緒呼叫登記的函式，所以結果每次都一樣。`FakeBoard` 的 POST 計時也用同樣方式登記。登記的函式裡不可以再呼叫 `sleep`，`FakeClock` 會直接丟錯。
- `FakeRoundSource` 照劇本回值，劇本可以指定「這輪哪一方 `NA`、花多久」。假用戶端要模擬花時間時，呼叫 `FakeClock.sleep`。
- 真的 `RoundSource`（平行、上限、丟棄遲到的值）單獨測，用真的執行緒加 `threading.Event` 控制誰先回來，上限設成 0.05 秒，不靠猜時間。

**設定檔**

- `bmclab.toml`（進 git，沒有密碼）：映像檔名稱、完整 sha256、下載網址（規格有）、埠、已知發現 `[known_findings.KF-1]`，`test = "fault_pwrok_drop_event_logged"`、`finding = "power_loss_not_logged"`。
- `bmclab.local.toml`（不進 git）：`[bmc] user / password`。環境變數 `BMCLAB_USER`、`BMCLAB_PASSWORD` 優先。都沒有時算前置條件不符（exit 2）。

**執行期檔案**放在 `~/.local/share/bmc-lab/run-<pid>/`（不能放 `/mnt/c`，不支援 unix socket）：映像檔副本、`fru.bin`、`qmp.sock`、主控台 log。結束時 log 經過遮蔽複製到報告資料夾，再刪整個目錄。

**報告資料夾**：`report.html`、`junit.xml`、`logs/qemu-console.log`、`board.log`、`commands.jsonl`、`timeline.csv`（每一輪一行，不縮減）。

## 介面與外部服務

### QEMU

```
qemu-system-arm -m 512 -M ast2500-evb -display none
  -drive file=<run>/x86.mtd,format=raw,if=mtd
  -drive file=<run>/fru.bin,format=raw,if=none,id=fru
  -device at24c-eeprom,bus=aspeed.i2c.bus.3,address=0x57,rom-size=16384,drive=fru
  -device tmp421,id=mbtemp,bus=aspeed.i2c.bus.1,address=0x4c
  -nic user,model=ftgmac100,hostfwd=tcp:127.0.0.1:2443-:443,hostfwd=udp:127.0.0.1:2623-:623
  -serial file:<run>/qemu-console.log
  -qmp unix:<run>/qmp.sock,server=on,wait=off
```

- 不轉發 SSH（工具用不到）。`start_new_session=True`，Ctrl+C 才不會直接打到 QEMU。停止用 `terminate()`，等 5 秒再 `kill()`。
- **FRU 由 `fru.py` 在每次執行時產生**，不進 git：16384 位元組，開頭是 IPMI FRU（共同標頭、Board 區、Product 區，每區最後一位元組讓總和為 0），Board 和 Product 名稱 `E3C246D4I`、廠商 `ASRockRack`、序號 `BMCLAB0001`；位移 0x3f80 放 MAC `52:54:00:12:34:56`（網卡從這裡讀）；其餘填 0。BMC 靠這個名稱載入內建的主機板設定。

### 前置檢查

- 埠：TCP 2443 用 `SO_REUSEADDR` 試綁 127.0.0.1，上一次執行留下的 `TIME_WAIT` 不會誤報，有人在聽仍會失敗。UDP 2623 **不可**設 `SO_REUSEADDR`，否則被佔用時也會綁成功。檢查完立刻關閉。
- 檢查後到 QEMU 啟動之間仍可能被搶走：QEMU 在就緒前結束時，印出它的錯誤訊息，exit 2。
- AC-4 其他情況照規格。`shutil.which` 找程式，報告資料夾實際建一個暫存檔試寫。

### 主機板模擬器（`board.py`）

- 按鍵規則照試跑紀錄，每 20 毫秒一圈，用一把鎖保護對外的狀態。啟動時把溫度設成 30.5 度。
- **重置處理**，QMP `RESET` 事件和剛啟動時走同一段：
  1. 進入保護期，清掉按鍵計時。
  2. 寫 PSOUT=1、RESETCON=1，再寫回 PWROK=實際電源、POST=目前狀態。
  3. 保護期間不看這兩支腳位。每圈讀方向暫存器，兩支都是輸出才結束，沒有秒數上限。
- 每圈**先處理事件，再判斷腳位**：QMP 依序送出，重置後的低電位一定排在 `RESET` 事件之後。
- 溫度用 `qom-set /machine/peripheral/mbtemp temperature0 <毫度>`，經由模擬器的指令佇列，因為 QMP 只有一個連線。
- QMP 斷線或例外：記下 `error` 後結束，`alive=False`。

### IPMI 和 Redfish

- IPMI：`ipmitool -I lanplus -H 127.0.0.1 -p 2623 -U <user> -E -C 17 -N 2 -R 1`，密碼放子程序的 `IPMI_PASSWORD`。指令逾時 12 秒。AC-19 加 `-v`，看到 `RAKP 2 HMAC is invalid` 才算被拒；錯誤密碼兩邊各只試 1 次，前後各用正確密碼查一次。
- Redfish：`urllib`，base URL 寫死 `https://127.0.0.1:<埠>`，只有這個 opener 關閉憑證驗證，加 `ProxyHandler({})` 並禁止轉址，避免帳密被送到別處。逾時 8 秒，建帳號和讀 Journal 20 秒。
- **電源類指令不自動重送**，重送會變成按兩次。

### 密碼遮蔽

`Redactor` 登記 BMC 密碼、唯讀帳號密碼、錯誤密碼和它們的 Basic Auth base64。

- 所有紀錄**在產生時就遮蔽**（`CommandRecord`、log、`TestResult` 的文字都是遮蔽後才建立），之後才做 HTML 跳脫、XML 跳脫或 JSON 編碼。順序反過來的話，密碼裡的 `&`、`<`、`"` 跳脫後就比對不到。
- `Authorization` 標頭不記。JSON 的 `Password` 欄位另外直接換成 `***`。
- 隨機密碼 16 字元，四類字元輪流（大寫、小寫、數字、`-_+=`）。

### 輪詢、時間窗、失聯

- 每 0.5 秒開始一輪，IPMI 和 Redfish 各一條工作執行緒，一輪的硬上限 0.9 秒，所以任何情況下都維持每秒至少一輪。單一請求的逾時也是 0.9 秒。
- **超過上限的舊結果要丟棄：**每個請求帶輪次編號，該輪關閉時沒回來的來源記 `NA`，之後才回來的值不寫進任何輪次。前一個請求還沒結束時，不送新的，該來源記 `NA`。
- **時間窗**分兩種，都只是註記：
  - `mismatch`：至少一輪中，兩個拿得到的值不同，或有轉換中。中間夾的 `NA` 輪算在同一段內。
  - `no_data`：整段只有 `NA`，其他拿得到的值都一致。報告標成「無法取得」，**不計入**摘要的「有不一致時間窗的測項數」。
  - 從第一個這樣的輪次開始，到下一個三方都拿得到且一致的輪次開始。跨測項時按測項時間切開。
- **失聯**：任一來源連續 10 秒都是 `NA`。
- **停用失聯**（只有 AC-17 用）：`with poller.expected_outage():`。區塊內 `lost()` 永遠是否。離開區塊就重新啟用，不論是恢復、逾時、例外還是 Ctrl+C，而且 10 秒**從離開時重新算起**，停用期間的 `NA` 不計。

### 等待和逾時怎麼判

所有測項都用同一個 `wait_until(條件, 期限)`，每 0.1 秒檢查，順序固定：

1. 模擬器不在 → 丟 `BoardLost`。
2. 已經失聯 → 丟 `BmcLost`。
3. 條件成立 → 通過。只採計「指令送出完成之後才開始、期限之前開始」的輪次。
4. 到期限時：最近一輪沒有 `NA` → 逾時，失敗。**最近一輪有 `NA` → 先不判，再等到 NA 結束或滿 10 秒**：滿 10 秒就是失聯，得到「無法執行」；NA 結束但期限內沒達成，才是失敗。

**失聯停用時，第 4 點改成「到期限就判失敗」，不管當時是不是 `NA`**，否則永遠等不到失聯，不會結束。第 1 點照常。

所以 15 秒內才開始斷線（例如第 8 秒），也不會在第 15 秒被誤判成失敗。

測試指令本身：
- 有拿到回應（任何 HTTP 狀態碼，或 ipmitool 的 BMC 拒絕訊息）→ 照內容判斷，不符預期就失敗。
- 逾時或連不上（`TransportError`）→ 走第 4 點的等待：輪詢也變成失聯就是「無法執行」；輪詢一直正常，就是失敗，原因寫「指令沒有回應」。

失聯後：目前情境裡還沒有結果的測項標「無法執行」，最多等 180 秒，兩個來源同一輪都恢復才繼續下一個情境；等不到就全部標「無法執行」。`BoardLost` 直接把剩下的全部標「無法執行」。

### 情境：一次操作產生多個測項結果

```
Scenario(name, tests=[(測項名稱, 說明, AC), ...], start_state=On|Off|None, run=fn(ctx))
ctx.check(name, title...)   # with 區塊：正常離開是通過，丟 CheckFailed 是失敗（記下後繼續）
ctx.observe(name, text)     # 觀察
ctx.block(name, reason)     # 前一步失敗而做不了
ctx.defer(fn)               # 登記清理，後登記的先執行
```

- **每個宣告的測項保證剛好一個結果。**情境結束時沒有結果的測項，由執行器補：`BmcLost`、`BoardLost`、Ctrl+C、起始狀態帶不到 → 無法執行；程式例外 → 進行中的測項記失敗（原因「工具錯誤」），其餘無法執行。重複記錄視為程式錯誤。
- **已知發現怎麼套用：**失敗要變成「已知發現」，四個條件都要成立：測項失敗、測項名稱相符、`finding` 代碼相符、映像檔 sha256 相符。**`finding` 只能由測項在確認了那個發現之後，用 `CheckFailed(..., finding=…)` 明確給出**；執行器補的失敗（程式例外、逾時、讀取或解析失敗）一律沒有 `finding`，所以不會套用，exit code 是 1。程式裡只有 AC-15 的「讀完、確認沒有新增」這一處會給 `power_loss_not_logged`。
- **清理一定會跑：**`defer` 在 `finally` 執行，包括失敗、失聯、Ctrl+C。單項清理出錯只記 log，不影響下一項。清理只動模擬器（`release_post`、`set_temperature(30.5)`），BMC 失聯時也做得到。**要先 `defer` 再動手**，例如先登記 `release_post` 再 `hold_post`。
- 唯讀帳號不刪除，副本會整份丟掉。
- 起始狀態：用 Redfish On 或 ForceOff，等三方一致、腳位都未按下、（On 時）POST 完成，最多 30 秒，帶不到就標無法執行。

### 訊號和清理

- SIGINT、SIGTERM、SIGHUP 一樣處理。第一次收到時丟 `KeyboardInterrupt` 並設旗標，**之後的訊號一律忽略**；進入清理時再把三個訊號設成 `SIG_IGN`。
- 整段流程（建立執行目錄、開機、等待就緒、測試）包在同一個 `try/finally`，所以**開機等待期間按 Ctrl+C 也會**關掉 QEMU、刪副本、產生報告（所有測項都是無法執行），exit 1。
- 「啟動 QEMU」和「記下程序」之間收到訊號會漏掉 QEMU，所以這一小段延後處理：只記旗標，離開後才丟例外。
- **QEMU 一定要停得掉。**訊號在清理期間被忽略，所以每一步都要有時間上限，任何一步卡住都不能擋住停 QEMU：
  1. 叫輪詢停，最多等 2 秒。
  2. 叫模擬器停，最多等 2 秒；沒停就關掉它的 socket。
  3. 停 QEMU：`terminate()` 等 5 秒，再 `kill()` 等 5 秒。**不管前兩步成不成功都要做**，放在自己的 `finally`。
  4. 複製 log → 刪執行目錄 → 寫報告。每一步各自攔例外。
- QMP socket 的逾時是 2 秒，逾時就當模擬器故障（`error`，`alive=False`）。逾時後的 socket 不能再用 `makefile` 讀，要自己累積收到的位元組再切行。`drop_pwrok` 這類指令等模擬器處理最多 2 秒，`defer` 清理才不會卡住。
- 執行緒全部設 `daemon=True`，**不用 `ThreadPoolExecutor`**：它在程式結束時會等工作執行緒跑完，卡住的請求會讓程式關不掉。
- 子程序（含 `ipmitool`）都用 `start_new_session=True`。

### 測項

| 情境 | 測項 | 起始 | AC |
|---|---|---|---|
| info | `info_firmware_version`、`info_firmware_inventory`、`info_event_logs_readable` | 無 | AC-18 |
| auth_wrong | `auth_wrong_password_ipmi`、`auth_wrong_password_redfish`、`auth_valid_after_wrong_password` | 無 | AC-19 |
| auth_readonly | `auth_readonly_read`、`auth_readonly_reset_denied` | On | AC-20 |
| sensor_temperature | `sensor_temperature_normal`、`_warning`、`_critical`、`_recover` | 無 | AC-29 |
| 每項一個情境 | `power_on_redfish`／`_ipmi` | Off | AC-7 |
| 同上 | `power_graceful_shutdown_redfish`、`power_soft_ipmi` | On | AC-8 |
| 同上 | `power_force_off_redfish`、`power_off_ipmi` | On | AC-9 |
| 同上 | `power_force_restart_redfish`、`power_reset_ipmi` | On | AC-10 |
| 同上 | `power_cycle_redfish`／`_ipmi` | On | AC-11 |
| 同上 | `power_cycle_when_off_redfish`（觀察） | Off | AC-12 |
| fault_pwrok | `fault_pwrok_drop_power_off`、`fault_pwrok_drop_event_logged` | On | AC-15 |
| fault_post | `fault_post_hold_power_on`、`fault_post_hold_reported_incomplete`、`fault_post_release_reported_complete` | Off | AC-16 |
| fault_bmc_reset | `fault_bmc_reset_power_maintained`、`fault_bmc_reset_recovery` | On | AC-17 |
| stress | `stress_power_cycle`（1 個測項，N 次；某次失敗後帶回 On 繼續） | On | AC-21 |

依表格順序跑。AC-15 一定在 AC-17 之前。

- **AC-10**：不能只看三方都 On，因為一開始就是。要有剛好一次新的 `reset_pulse`、之後有 `post_complete`，而且沒有任何 `power_off` 事件。
- **「全程維持」**（AC-10、17、20）看模擬器事件，不看輪詢樣本。
- **AC-15**：見下面的扣除規則。
- **AC-29**：等 `/redfish/v1/Chassis/ASRock_E3C246D4I/Sensors/temperature_MB` 可讀（最多 30 秒，讀不到就是失敗），先 `defer` 設回 30.5 度，再依序設 30.5、54.5、60.5、30.5。各 15 秒，每 0.5 秒讀一次。每段獨立判定，前一段失敗照樣測下一段。只看這個 sensor 自己的 `Status.Health`。

**AC-15 的扣除規則**（`fault_pwrok_drop_event_logged`）

步驟：

1. **取基準**：起始狀態 On 之後，依序取 Journal 標記（和 AC-16 同一個讀取器）、EventLog 的 `Id` 清單、SEL 清單，接著立刻 `drop_pwrok()`。基準讀不到時照樣掉電，`fault_pwrok_drop_power_off` 正常判定。
2. **滿 15 秒時先記下截止點**：立刻用 `raw 0x0a 0x43` 要「最後一筆」（編號 `0xffff`），那筆的編號就是截止點；接著讀 EventLog；最後才逐筆讀 SEL，**截止點之後的紀錄不算**。逐筆讀要花 1 秒以上，不先定截止點的話，讀取期間新增的會混進來。
3. 新增的 SEL 用**紀錄編號**比對（不在基準裡的就是新增），不看時間、順序或筆數。
4. 照下表判定。

| SEL 和 EventLog 的讀取 | 真正的新增 | 結果 |
|---|---|---|
| EventLog 讀完 | EventLog 有新增 | 通過 |
| SEL 讀完 | 扣掉 CPU 告警後還有剩 | 通過 |
| **兩個都讀完** | 都沒有（或扣完沒有剩） | **失敗，`finding=power_loss_not_logged`**（唯一會變成 KF-1 的情況） |
| 任一個沒讀完 | 讀到的部分沒有新增 | 無法執行 |

「沒讀完」包括：

- **基準讀不到**：沒有東西可以比，那一邊就算沒讀完。基準的 Journal 標記讀不到不算，要用到時才處理。
- 掉電後讀不到：逾時、連不上、HTTP 不是 200、欄位缺漏、位元組解析不了。SEL 和 EventLog 各最多試 3 次，間隔 1 秒。截止點讀不到也算 SEL 沒讀完。
- 基準裡的 SEL 在掉電後不見了（被清空或編號重排），編號比對不可靠。
- 這段期間模擬器收到 `qemu_reset`：BMC 自己重開會產生開機紀錄。
- 需要 Journal 卻讀不到（下面）。

其他程式例外照一般規則是「失敗」，沒有 `finding`。**兩種都不會變成 KF-1，exit code 是 1。**

SEL 的讀法：`raw 0x0a 0x43 0 0 <編號低> <編號高> 0 0xff`，從編號 `0` 開始，照回應的「下一筆編號」走到 `0xffff`。回應至少要有 18 位元組，**多的忽略**（實測是 20，多 2 個 0），輸出會換行，用空白切。順序：下一筆編號 2、紀錄編號 2、紀錄類型 1、時間 4（小端序的 Unix 秒）、產生者 2、版本 1、sensor 類型 1、sensor 編號 1、事件類型 1、資料 3。**不解析 `sel elist` 的文字**，那個時間會受時區影響。

完成碼 `0xcb`：**只有要第一筆（編號 `0`）或最後一筆時才代表清單是空的**，截止點就是「沒有任何紀錄」。走到一半收到 `0xcb`，代表清單中途變了，從頭重讀，連第一次最多 3 次，還不行就算沒讀完。編號重複出現或超過 1000 筆也算沒讀完，避免無窮迴圈。EventLog 有 `nextLink` 時要讀到底。

**哪些 Journal 紀錄算 CPU 告警**，三項都要符合：
- 訊息開頭是 `health-monitor: OPENBMC_MESSAGE_ID=`，後面的 JSON 解得開。
- JSON 有一個鍵的開頭是 `xyz.openbmc_project.Metric.Threshold.`。
- 那個鍵裡的 `METRIC_NAME` 開頭是 `/xyz/openbmc_project/metric/bmc/cpu/`。

`ASSERT: Health Metric…` 那一行不算（同一次告警會重複），記憶體和儲存空間的告警也不算。JSON 解不開的不算，但要寫進證據。

**怎麼對應 SEL**（避免扣太多）：
- 只有內容是通用格式的 SEL 才可以扣：sensor 類型 `0x12`、編號 `0x01`、事件類型 `0x6f`、資料 `02 00 00`。內容不同的一定保留。
- SEL 時間和 Journal `Created` 取整秒後，相差 **1 秒以內**才對應。兩者都是 BMC 的時鐘，對時跳動也會一起跳。先配同一秒的，再配差 1 秒的。
- **一對一**：一筆 Journal 最多扣一筆 SEL，所以同一秒有 2 筆 SEL、1 筆 CPU 告警時，會剩 1 筆，仍是通過。
- **基準裡的 SEL 先配**：掉電前的告警先配給它自己的舊 SEL，不會拿去扣新的 SEL。

**延遲**：先讀 SEL 再讀 Journal，所以 SEL 看得到的告警，Journal 一定已經寫入或即將寫入。還有沒配到的 SEL 時，等 2 秒再讀一次 Journal，用第二次的結果。超過截止點的 SEL 不算，Journal 有告警但 SEL 還沒出現時也不扣任何東西。

**Journal 讀不到**（EventLog 沒有新增、只有 SEL 新增時才有關係）：每秒一次，試 3 次。仍讀不到、標記沒取到，或標記已被輪替掉 → **無法執行**，原因寫「SEL 有新增，但讀不到 Journal，無法判斷是不是 CPU 告警」。不判通過或失敗，因為兩種都可能是錯的。BMC 失聯照一般規則處理。

**證據**：不論結果，都列出新增的 SEL、扣掉哪幾筆、各對應哪一筆 Journal 紀錄，讀者可以自己複核。判失敗時若有扣除，原因寫「新增 N 筆，全部是 CPU 告警」。

剩下的風險：真正的掉電紀錄和 CPU 告警相差 1 秒內、內容又是通用格式，而 CPU 告警自己的 SEL 剛好沒寫入時，會被扣錯。實測每筆告警都有自己的 SEL，接受這個風險。

扣除寫成純函式，放在 `bmclab/sel.py`：`match_cpu_alerts(baseline, new, journal) -> list[(SelEntry, JournalEntry)]`，回傳被扣掉的新 SEL。判定在 `has_real_event(baseline, new, journal) -> bool`，內容是 `deducted = match_cpu_alerts(baseline, new, journal)` 加 `return len(new) > len(deducted)`。

**AC-16 讀 Journal 的方法**

- URI：`/redfish/v1/Managers/bmc/LogServices/Journal/Entries?$skip=<n>&$top=<m>`。
- 比對文字：訊息包含 `power-control: powerStateOn: POST Complete assert event received`。
- 「這次開機後新增」：送 On 之前取最後一筆當基準，記下它的位置和 `Id`。之後的紀錄中，開機識別碼 `b` 相同、流水號 `i` 大於基準的才算。**不用時間**，BMC 時鐘可能跳。
- 只讀新增的：從「已讀到的位置 - 1」開始讀，第一筆應該等於上次最後一筆。對不上代表舊紀錄被輪替掉，改讀最後 1000 筆再用流水號過濾；連基準都不在裡面（中間漏掉）就判失敗，原因寫「Journal 已輪替，無法判斷」。`Id` 解不開也一樣判失敗。超過一頁時接著讀到底。
- 步驟：登記 `release_post` 清理 → `hold_post` → 取基準 → Redfish On → 三方 On → 再等 8 秒（正常 POST 只要 3 秒）→ 讀 Journal，不得有完成紀錄 → `release_post` → 每 0.5 秒讀一次，最多 15 秒。放行後 15 秒內開始的讀取才算數。
- 放行後一直沒出現時，`reported_incomplete` 也判失敗，所以它的結果在最後才記錄。

**AC-17**

- **300 秒上限從送出 `mc reset cold` 起算**，到恢復為止。**這個上限優先**，不受「`NA` 時再等一下」影響：到 300 秒立刻判 `fault_bmc_reset_recovery` 失敗。
- **停用失聯的範圍**：從送出指令前，到恢復、判失敗或發生例外為止。恢復後的 15 秒收斂已經重新啟用失聯。判失敗後 BMC 仍連不上時，之後的等待會在 10 秒後判失聯，照一般規則最多再等 180 秒。
- `mc reset cold` 指令本身沒有回應不算失敗，BMC 可能已經在重開，只看 60 秒內有沒有 `qemu_reset`。
- **恢復**＝收到 `qemu_reset` 事件、保護期已結束，之後第一個兩邊都拿得到值的輪次。重置前約 9 秒 BMC 還會回應，不能當成恢復。60 秒內沒有 `qemu_reset`：`fault_bmc_reset_recovery` 失敗，`fault_bmc_reset_power_maintained` 無法執行（BMC 根本沒重開）。
- 恢復後 15 秒內三方都要 On。
- **無法連線時間**＝斷線前最後一個成功輪次的結束，到恢復輪次的結束。「最後一個成功輪次」指 `qemu_reset` 之前、或之後但保護期結束前，兩邊都拿得到值的最後一輪。從送出指令算不準，因為 BMC 收到後還會活幾秒。
- 從送出指令到恢復，模擬器不得有任何 `power_off` 事件。

### 報告

- HTML 用字串樣板加 `html.escape`，時間軸是內嵌 SVG。不寫 `xmlns`，不含任何外部 `src`／`href`。
- 摘要數字和 `junit.xml` 都從同一個 `RunReport.results` 算。
- 寫 XML 前把 XML 1.0 不允許的字元換成 `?`（`\t`、`\n`、`\r` 以外的控制字元、落單的代理字元、`U+FFFE`、`U+FFFF`），ipmitool 和主控台的輸出可能帶有這些。

**時間軸**（x 軸是時間，兩張圖上下對齊）

1. **狀態圖**，四條：IPMI、Redfish、實際電源、PWROK。連續相同的輪次合併成一段，`mismatch` 畫紅底、`no_data` 畫灰底。
2. **查詢耗時圖**：**不合併**，每一輪畫一條直線，高度是耗時，標出 0.9 秒上限線，含 `NA` 的輪次換顏色。游標停留顯示開始、結束、耗時和三方原始值。

每個測項自己的區塊放這兩張圖的局部版；有時間窗時另列表格，每輪一列（開始、耗時、三方值），超過 30 列時留前 15 和後 15 列，寫明省略幾列。

**資料量大時怎麼縮減**：預設執行約 1000 輪，全部畫出來。超過 2000 輪時（1000 次循環約 2.5 萬輪、3.5 小時），總覽的耗時圖切成最多 1000 格，每格畫該時段的**最小到最大範圍和中位數**，有 `NA` 的格子標顏色，所以慢的輪次不會被平均掉。同時：

- 圖下寫明「每格代表 N 輪，共 M 輪」和整體的最小、中位、p95、最大值。
- 附「最慢的 10 輪」表，寫時間、耗時和當時的測項。
- 壓力回歸只對失敗的循環和耗時最長的 3 次畫完整的逐輪圖。
- `timeline.csv` 永遠是每一輪一行，不縮減。

## 相依套件

無新增。

## 風險與替代方案

- **BMC 可以經 QEMU 的 NAT 連外網**（使用者已接受，寫進 README）：`restrict=on` 會弄壞 IPMI。BMC 有對時服務，可能自己連外；我們的工具只連 127.0.0.1。
- **AC-15 扣除 CPU 告警**：扣錯的情況和理由見「AC-15 的扣除規則」。換映像檔後 Journal 的文字可能變，扣不到時會誤判成通過，要看證據裡列出的 SEL。
- **方向暫存器靠 `human-monitor-command`**：輸出是給人看的文字，只在 QEMU 8.2.2 驗證過。
- **輪詢佔 BMC CPU**：每秒約 20 筆 Journal 和 CPU 告警都和它有關。拉長間隔能減輕，但會貼近每秒一輪的下限，不改。
- **SIGKILL 或斷電**：清理跑不到，QEMU 會殘留，下次前置檢查會指出被佔用的埠。
- 沒選：模擬器獨立成另一個程序（要做程序間通訊，執行緒就夠）。
- 沒選：`ipmitool shell` 長連線（一次 0.13 秒已夠快，斷線處理更麻煩）。
- 沒選：把 FRU 二進位檔放進 git（看不出內容，程式產生就好）。

## 驗證方式

單元測試在 `verify.sh` 跑；「實跑」是在 WSL 執行 `python3 -m bmclab run`。

| AC | 怎麼驗證 |
|---|---|
| AC-1 | 實跑：exit 3，三種產出都在 |
| AC-2 | 實跑兩次，比 sha256，檢查 `run-*` 已刪 |
| AC-3 | 實跑正常結束、測試中 Ctrl+C、開機等待中 Ctrl+C 各一次，用 `pgrep qemu`、`ss -ltnu` 檢查；單元測試驗清理中再收到訊號會忽略 |
| AC-4 | 單元測試每種情況；UDP、TCP 被佔用和 TCP `TIME_WAIT` 用真的 127.0.0.1 socket 測 |
| AC-5 | 單元測試檢查 QEMU 參數、opener（無 proxy、拒絕轉址）；看 README |
| AC-6 | 單元測試：跑完後搜尋所有產出，不得有密碼或 base64，含有 `&<"` 的密碼也要測；200 組隨機密碼都符合規則 |
| AC-7～12、15～21、29 | 實跑；判定邏輯另有假 BMC 單元測試 |
| AC-3 補充 | 單元測試：模擬器執行緒卡住不停、QMP 不回應時，仍會停掉 QEMU（用假程序）並寫報告 |
| AC-13 | 單元測試：一方卡住 2 秒仍每秒一輪、遲到的值被丟棄、3 萬輪的報告保留最慢值；實跑檢查 `timeline.csv` 間隔不超過 1 秒 |
| AC-14、22、26～28 | 單元測試：假 BMC 加假時鐘跑全流程 |
| AC-15 | 實跑；單元測試（`tests/test_sel.py`）見下面 |
| AC-16 | 單元測試：舊開機的紀錄不算、流水號較小不算、輪替後仍找得到、`Id` 壞掉判失敗、從未出現時兩項都失敗 |
| AC-17 | 單元測試：重置前還能回應不算恢復、超過 300 秒失敗、無法連線時間算得對、到 300 秒時正在 `NA` 也會結束、離開後失聯重新從 0 算、例外時也會重新啟用 |
| AC-23 | 單元測試：第 2 秒和第 8 秒開始斷線都得到「無法執行」、短暫 NA 後沒達成是失敗、指令逾時但輪詢正常是失敗、180 秒內恢復會繼續、模擬器中途結束 |
| AC-24 | 單元測試：解析 `junit.xml` 和摘要比對，內容含控制字元 |
| AC-25 | 單元測試檢查 `src=`／`href=`／`url(`／`@import`；畫面使用者看 |
| AC-29 | 另有單元測試：失敗、失聯、Ctrl+C 後溫度都設回 30.5 |

AC-15 的單元測試，每列一個：

| 情況 | 預期 |
|---|---|
| SEL、EventLog 都沒新增（Journal 同時壞掉也一樣） | 失敗，`finding=power_loss_not_logged`；sha256 相符時是 KF-1，exit 3 |
| EventLog 新增 1 筆 | 通過，不讀 Journal |
| 新增 1 筆 SEL，Journal 沒有 CPU 告警 | 通過 |
| 新增 1 筆 SEL，同一秒有 CPU 告警（回到正常、升到 Critical 各一次） | 失敗，證據列出扣除 |
| 新增 2 筆 SEL、1 筆 CPU 告警，同一秒 | 通過 |
| 同上，Journal 另有 `ASSERT` 行 | 通過（沒有多扣） |
| SEL 和告警差 1 秒／差 2 秒 | 失敗／通過 |
| 告警在基準前，已有自己的舊 SEL；新 SEL 差 1 秒 | 通過 |
| 告警在基準前，它的 SEL 在基準後才出現 | 失敗 |
| SEL 同一秒有 CPU 告警，但 SEL 內容不是通用格式 | 通過 |
| 記憶體告警、JSON 壞掉的告警 | 通過 |
| 第一次讀 Journal 沒有告警，2 秒後才有 | 失敗 |
| SEL 時間順序和紀錄編號順序相反 | 結果不變 |
| SEL 有新增，Journal 讀不到或標記被輪替 | 無法執行，exit 1 |
| **SEL 讀取逾時 3 次**，EventLog 沒有新增 | 無法執行，exit 1，不是 KF-1 |
| SEL 讀取逾時，但 EventLog 有新增 | 通過 |
| EventLog 回 500 或缺欄位，SEL 沒有新增 | 無法執行，exit 1 |
| SEL 回應不到 18 位元組（解析不了） | 無法執行，exit 1 |
| **解析時丟出沒預期的例外**（例如 `ValueError`） | 失敗但沒有 `finding`，exit 1，不是 KF-1 |
| 掉電前的基準讀不到 | `drop_power_off` 照常判定；`event_logged` 無法執行，exit 1 |
| 基準的 SEL 掉電後不見了、期間 BMC 重置 | 無法執行 |
| 截止點之後才新增的 SEL | 不算，失敗（KF-1） |
| 要第一筆就 `0xcb`，EventLog 沒有新增 | 清單是空的，失敗（KF-1） |
| 走到一半 `0xcb`，重讀後正常／連續 3 次 | 照重讀結果／無法執行 |

`SelEntry` 的解析用實測的位元組測：`ff ff 03 00 02 de 7e b2 6a 00 20 04 12 01 6f 02 00 00 00 00`（換行和結尾多的 2 位元組都要測），紀錄編號 3、時間 1790082782。

`framework` 另外測：同一個測項失敗但沒有 `finding`、`finding` 不符、sha256 不符，都不是已知發現。

模擬器用「假 QMP 伺服器」測：重置後腳位為 0 不觸發按鍵、方向變輸出才結束保護期、之後的 Reset 脈衝有效、按住超過 4 秒強制關機。

**`verify.sh`**：一項檢查，跑 `python3 -m unittest discover`。用 `uname -s` 判斷：`MINGW*` 或 `MSYS*` 是 Git Bash，用 `MSYS_NO_PATHCONV=1 wsl.exe --cd "$(cygpath -w "$PWD")" -e python3 …`；其他直接用 `python3`。**不可以用「有沒有 wsl.exe」判斷**，WSL 裡也有。Git Bash 的 `python3` 是 Microsoft Store 的空殼，不能用。一律用假時鐘，目標 10 秒內。

**破壞項目**

- `check-verify.sh` 在清單為空時會失敗，所以 T0 就要有一項：把 `types.py` 的 exit code 3 改成 0。T0 做完要跑 `check-verify.sh` 到 `PASS`。
- **T1～T7 不改 `mutations.txt`**，平行時會衝突。每項任務在回報附上至少 1 行破壞項目（`名稱|檔案|sed`），由協調者併入該任務時加進去，並確認那一行抓得到。完整的 `check-verify.sh` 在 T8 審查結束後才跑。
- 至少要有：收斂逾時改成永遠通過、失聯改成失敗、遲到的值沒丟棄、已知發現不看 sha256、失敗後不繼續、Redactor 失效、AC-10 不檢查 reset_pulse、保護期提早結束、Journal 不過濾基準之前的紀錄、清理沒有執行。
- **工具壞掉不可以變成 KF-1**，由 T4 附上。`framework.py` 的判斷要寫成單獨一行 `if result.name == kf.test and result.finding == kf.finding and sha_ok:`，破壞成不看代碼：

  ```
  已知發現不看發現代碼|bmclab/framework.py|s/ and result.finding == kf.finding//
  ```

  由「失敗但沒有 `finding`」的測試抓到。
- AC-15 扣除的兩個方向各一項，由 T7 附上：

  ```
  AC-15 沒扣 CPU 告警|bmclab/sel.py|s/deducted = match_cpu_alerts(baseline, new, journal)/deducted = []/
  AC-15 扣太多|bmclab/sel.py|s/return len(new) > len(deducted)/return bool(new) and not deducted/
  ```

  第二項等於「只要有扣就算失敗」，由「2 筆 SEL、1 筆 CPU 告警」那個測試抓到。
- `mutations.txt` 要是 LF：`.gitattributes` 已設 `scripts/*.txt eol=lf`，但工作目錄的檔案仍可能被編輯器存成 CRLF，改完要看 `check-verify.sh` 有沒有報 `carriage returns`。

## 任務拆分

| 任務 | 內容 | 可以改的檔案 | AC | 依賴 |
|---|---|---|---|---|
| T0 | 「資料模型」的全部型別、例外、介面和 `exit_code`；假 BMC、假 Board、假時鐘（含 `every`）、假 `RoundSource` 和一份填滿的 `RunReport` 範例；驗證腳本 | `bmclab/__init__.py`、`bmclab/cases/__init__.py`（空的）、`bmclab/types.py`、`tests/__init__.py`、`tests/fakes.py`、`tests/test_types.py`、`scripts/verify.sh`、`scripts/mutations.txt`、`.gitignore` | — | 無 |
| T1 | 設定、前置檢查、QEMU 啟停、FRU | `bmclab/config.py`、`preflight.py`、`qemu.py`、`fru.py`、`bmclab.toml`、`bmclab.local.example.toml`、對應 `tests/test_*.py` | AC-2～5、27 | T0 |
| T2 | 主機板模擬器（含溫度） | `bmclab/board.py`、`tests/test_board.py` | AC-7～12、15～17、29 | T0 |
| T3 | BMC 用戶端、SEL 逐筆讀取、Journal 讀取（標記、往後讀、輪替偵測，AC-15 和 AC-16 共用）、遮蔽 | `bmclab/clients.py`、`redact.py`、`tests/test_clients.py`、`test_redact.py` | AC-5、6、15、16、19 | T0 |
| T4 | 輪詢、時間窗、失聯、等待、情境執行器 | `bmclab/poller.py`、`framework.py`、`tests/test_poller.py`、`test_framework.py` | AC-13、14、22、23、27 | T0 |
| T5 | 報告，用 T0 的 `RunReport` 範例開發 | `bmclab/report.py`、`tests/test_report.py` | AC-13、24、25 | T0 |
| T6 | 測項：資訊與帳號、溫度、電源、壓力 | `bmclab/cases/info.py`、`sensor.py`、`power.py`、`stress.py`、`tests/test_cases_info.py`、`test_cases_sensor.py`、`test_cases_power.py`、`test_cases_stress.py` | AC-7～12、18～21、29 | T2、T3、T4 |
| T7 | 故障注入和 AC-15 的 CPU 告警扣除 | `bmclab/cases/fault.py`、`bmclab/sel.py`、`tests/test_cases_fault.py`、`test_sel.py` | AC-15～17 | T2、T3、T4 |
| T8 | 流程、測項順序、命令列、訊號、破壞項目補齊、實跑驗收 | `bmclab/session.py`、`__main__.py`、`tests/test_session.py`、`tests/fakes.py`、`scripts/mutations.txt` | AC-1～4、26～28、全部實跑 | T1、T5、T6、T7 |
| T9 | README：怎麼準備和執行、看報告、exit code、**BMC 可經 NAT 連外的例外和原因** | `README.md` | AC-5 | T8 |

- T1～T5 可以平行；T6、T7 可以平行。檔案都不重疊。T8、T9 依序做。
- `types.py` 和 `tests/fakes.py` 在 T0 之後不給平行的任務改。`types.py` 不夠用時回報協調者；只有自己用得到的假物件寫在自己的測試檔裡。

## 需要問使用者

無。
