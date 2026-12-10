# bmc-validation-lab

在 QEMU 裡開機真正的 OpenBMC 韌體，用一個指令自動驗證 BMC 的電源控制、故障反應、帳號權限和溫度告警，最後產生一份回歸報告。不需要實體伺服器。

驗證的重點是**交叉比對**：每次操作後，同時看 IPMI 回報、Redfish 回報和主機的實際電源，三方都對上才算通過。過程中對不上的時間會記在報告的時間軸上。

## 目前的結果

對 ASRock E3C246D4I 的 OpenBMC 映像檔實跑（2026-12-10）：31 個測項，通過 29、觀察 1、抓到 BMC 問題 1，耗時約 5 分半。

| 項目 | 內容 |
|---|---|
| **抓到的問題 KF-1** | 主機突然掉電後，IPMI SEL 和 Redfish EventLog 都沒有留下紀錄，事後無法從 BMC 追查斷電 |
| 觀察：關機時送 PowerCycle | Redfish 回 204（成功），但主機沒有開機 |
| 觀察：ForceOff 期間 | 約 4 秒內 Redfish 已回報 Off，IPMI 和實際電源還是 On |

## 測什麼

| 類別 | 測項數 | 內容 |
|---|---|---|
| 資訊與帳號 | 8 | 韌體版本、inventory、事件紀錄可讀；錯誤密碼被拒；唯讀帳號不能控制電源 |
| 溫度 sensor | 4 | 溫度升到 Warning、Critical 再降回，Redfish 的 Health 要跟著變 |
| 電源操作 | 11 | 開機、正常關機、強制關機、重開機、電源循環，IPMI 和 Redfish 各做一次 |
| 故障注入 | 7 | 突然掉電、BIOS POST 卡住、BMC 自己重開機時主機不能斷電 |
| 壓力回歸 | 1 | 連續電源循環，預設 5 次 |

## 怎麼運作

```
python3 -m bmclab run
  ├─ 複製乾淨的映像檔，開機 QEMU（AST2500，跑 OpenBMC）
  ├─ 主機板模擬器 ── QMP ──> BMC 的 GPIO：回應電源鍵和 Reset，也負責製造故障
  ├─ 每 0.5 秒查一輪 ── IPMI、Redfish、實際電源
  ├─ 依序跑測項
  └─ 關閉 QEMU，產生報告
```

QEMU 沒有真的主機板，所以電源鍵、PWROK、POST 完成這些訊號由主機板模擬器扮演，它知道的電源狀態就是比對用的「實際電源」。

## 執行

需要 WSL 或 Linux（在 Ubuntu 24.04、QEMU 8.2.2、Python 3.12 測過），不用裝任何 Python 套件。

```bash
# 1. 系統套件
sudo apt install qemu-system-arm ipmitool

# 2. 映像檔放到 ~/.local/share/bmc-lab/，檔名和下載網址見 bmclab.toml
#    OpenBMC 的 Jenkins 只保留最新建置，網址可能已失效。換成別的建置也能跑，
#    但 sha256 會不同，報告會警告，而且不套用「已知發現」。

# 3. BMC 帳密
cp bmclab.local.example.toml bmclab.local.toml

# 4. 執行
python3 -m bmclab run                # 約 5 分半
python3 -m bmclab run --cycles 20    # 壓力回歸改成 20 次
```

| exit code | 意思 |
|---|---|
| 0 | 全部通過 |
| 3 | 失敗的都是已知發現 |
| 1 | 有新的失敗、有測項無法執行，或被中斷 |
| 2 | 環境有問題，或 BMC 沒有在 300 秒內就緒 |

exit code 分成 1 和 3，CI 才分得出「還是那個已知問題」和「出現新問題」。

## 報告

每次執行產生 `reports/<時間>/`：

- `report.html`：給人看，單一檔案，離線可開。
- `junit.xml`：給 CI 讀。
- `timeline.csv`、`commands.jsonl`、`logs/`：每一輪查詢、每一個指令、主控台和模擬器的原始紀錄。密碼都換成 `***`。

## 安全

- 工具只連 127.0.0.1，QEMU 的埠也只綁 127.0.0.1。BMC 的 HTTPS 憑證是自簽的，只對這個位址關閉驗證。
- **例外：** QEMU 裡的 BMC 可以透過 NAT 連到外部網路。QEMU 的 `restrict=on` 能擋，但會讓 IPMI 收不到回覆，所以沒有開。實測沒看到 BMC 主動連外同步時間。

## 限制

- 這是模擬環境。電壓等數值 QEMU 模擬不出來，實體硬體的時序也會不同。
- 這個映像檔的 IPMI SDR 看不到溫度 sensor，所以溫度只驗 Redfish。

## 開發

```bash
bash scripts/verify.sh         # 單元測試，不開 QEMU、不連網
bash scripts/check-verify.sh   # 故意改壞程式，確認測試抓得到
```

規格、設計和可行性實測在 `docs/`。
