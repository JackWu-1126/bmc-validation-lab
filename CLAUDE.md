# bmc-validation-lab

BMC 韌體驗證實驗室：在 WSL Ubuntu 24.04 用 QEMU 開機真正的 OpenBMC 映像檔（ASRock e3c246d4i，x86 主機板），用 QMP 控制 GPIO 模擬主機板電源訊號，再用 Python 工具透過 IPMI（ipmitool）和 Redfish 自動跑電源、故障注入、帳號、事件紀錄等驗證，交叉比對兩邊回報的狀態，產出回歸報告和 log。v1 已完成，用 `python3 -m bmclab run` 執行，見 `README.md`。

環境怎麼開機、哪些功能在 QEMU 裡能用，見 `docs/research/2026-12-10-qemu-openbmc-spike.md`。

## 驗證

改完後執行，並用 `verify-project` skill 回報結果：

```
bash scripts/verify.sh
```

## 什麼算完成

- `scripts/verify.sh` 印出 `PASS`。
- 回報時分開講「已驗證」和「未驗證」。
- 會碰 BMC 的功能，要在 WSL 對真正開機的 OpenBMC（QEMU）實際跑過一次；只有單元測試通過不算完成。

## 寫程式的規則

- `verify.sh` 和單元測試不可以開機 QEMU、不可以連網；BMC 回應用錄好的假資料（fixture）或假的伺服器替代。對真 BMC 的測試另外手動跑，結果寫進驗收紀錄。
- BMC 帳號密碼不寫死在程式裡，從設定檔或環境變數讀；OpenBMC 預設帳密只能出現在範例設定和文件。
- OpenBMC 映像檔、QEMU 執行中的映像副本和測試 log 不進 git。
- 只連 127.0.0.1 上轉發出來的 BMC 埠，不對其他主機送 IPMI 或 Redfish 指令。

## 必須先問使用者

- commit 到主分支、merge 和 push。
- 新增相依套件（Python 套件、系統套件）。
- 下載大型檔案（映像檔、QEMU 版本），以及改用其他 OpenBMC 機型或版本。
- 改動 WSL 系統設定（安裝系統套件、建立或啟用 systemd 服務）。
- 刪除使用者的檔案或資料夾。

## 分工

依改動類型決定，不用等使用者要求：

| 改動 | 做法 |
|---|---|
| 小修正：文案、單一錯誤、只動測試或破壞項目 | 主對話直接做 |
| 新功能、改產品行為（開工前） | 先用 `product-manager` skill 訪談使用者、寫規格到 `docs/specs/`，派 `product-architect` 對照產品藍圖 `docs/product-map.md`、派新的 `plan-reviewer` 審核，使用者確認規格後，派 `system-architect` 寫技術設計到 `docs/design/`、派新的 `architecture-reviewer` 審核，才寫程式。規格的驗收標準就是下一列的完成標準 |
| 新功能、改產品行為，或改到外部 API、計費、資料、遷移、權限、安全 | 開工作分支，可以自己實作或交給 `implementer`。`verify.sh` 通過後，**併入主分支前一定要派新的 `reviewer`**，只給任務目標、完成標準和分支名稱，不給實作說明。高風險問題修完要再派新的 `reviewer`，最多來回 2 次，之後問使用者。審查和修正都結束後，才跑完整的 `check-verify.sh`，通過才併入。它很慢，和審查同時跑，常常會因為要修正而白跑 |
| 2 項以上互不相干的任務 | 用 `/delegate`，`implementer` 用 worktree 平行做 |

- 使用者明確說這次不用審查，才可以略過 `reviewer`，回報時要寫「未經 reviewer 審查」。規劃也一樣：使用者說不用規劃才略過，回報時寫「未經規劃審核」。
- 拿不準算哪一類時，當成需要審查。
- 細節見 `ai-team-template/TEAM.md`。
- 開工時看一下 `.claude/upgrade-candidates.md`：沒標「已回顧」的有 3 筆以上，或最舊的超過 14 天，就用一句話提醒使用者可以跑 `/review-project`。不要自己跑。
