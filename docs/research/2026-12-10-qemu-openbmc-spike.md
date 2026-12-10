# QEMU OpenBMC 可行性試跑（2026-12-10）

目的：寫規格前確認 WSL 上用 QEMU 跑 OpenBMC 時，IPMI 和 Redfish 的哪些功能真的能用，驗收標準才不會寫出做不到的事。

## 環境

- WSL Ubuntu 24.04，QEMU 8.2.2（apt 的 `qemu-system-arm`），ipmitool 1.8.19。
- 映像檔都從 OpenBMC 官方 Jenkins `latest-master` 下載，放在 `~/.local/share/bmc-lab/`，不進 git：
  - romulus：`obmc-phosphor-image-romulus.static.mtd`，sha256 `dc2d5a2e…9e4163`，2026-12-09 建置。
  - e3c246d4i（ASRock x86 主機板）：`obmc-phosphor-image-e3c246d4i-20261209025132.static.mtd`，sha256 `d58b9b1a…f6607b1d`。不帶時間戳的同名連結下載會 404，要用帶時間戳的檔名。
    下載網址（Jenkins 只保留最新建置）：`https://jenkins.openbmc.org/job/latest-master/label=docker-builder,target=e3c246d4i/lastSuccessfulBuild/artifact/openbmc/build/tmp/deploy/images/e3c246d4i/obmc-phosphor-image-e3c246d4i-20261209025132.static.mtd`
- 預設帳密 root／0penBmc。埠轉發：SSH 2222、HTTPS（Redfish）2443、IPMI（UDP）2623，都只綁 127.0.0.1。

## 結論

**採用 e3c246d4i（x86）映像檔，跑在 QEMU 的 `ast2500-evb` 機型上，加上用 QMP 控制 GPIO 的主機板模擬器。**開機、關機、強制關機、重開機、電源循環都能完整跑完，IPMI 和 Redfish 都能操作和查詢。

romulus 不採用：它是 POWER9 平台，chassis 上電後要透過 FSI 啟動處理器，QEMU 做不到，BMC 約 4 秒後判定開機失敗並自動關機。

## 怎麼開機

```
qemu-system-arm -m 512 -M ast2500-evb -display none \
  -drive file=x86.mtd,format=raw,if=mtd \
  -device at24c-eeprom,bus=aspeed.i2c.bus.3,address=0x57,rom-size=16384 \
  -nic user,model=ftgmac100,hostfwd=tcp:127.0.0.1:2222-:22,hostfwd=tcp:127.0.0.1:2443-:443,hostfwd=udp:127.0.0.1:2623-:623 \
  -serial unix:<dir>/serial.sock,server=on,wait=off \
  -qmp unix:<dir>/qmp.sock,server=on,wait=off
```

- `x86.mtd` 是映像檔的可寫副本；BMC 會寫入設定，原檔保持不動。
- **一定要加 at24c-eeprom：**e3c246d4i 的 device tree 讓網卡（MAC0）從 I2C 匯流排 3、位址 0x57 的 24c128 EEPROM 讀 MAC 位址。EVB 機型沒有這顆 EEPROM，網卡驅動會一直卡在 deferred probe，BMC 完全沒有網路（`/sys/kernel/debug/devices_deferred` 看得到）。補上空白 EEPROM 後網卡正常，MAC 為隨機值。
- 補上 EEPROM 後，約 35 秒 Redfish 就能回應。沒補時要等 90 秒網路逾時，約 130 秒才出現登入提示。

## 主機板電源訊號（x86-power-control）

設定在 BMC 的 `/usr/share/x86-power-control/power-config-host0.json`。GPIO 名稱對到 QEMU 的 `/machine/soc/gpio` 屬性（line N → 組別 N/8、腳位 N%8）：

| 訊號 | line | QEMU 屬性 | 極性 | 方向 |
|---|---|---|---|---|
| PowerOut `BMC_PSOUT`（按電源鍵） | 25 | `gpioD1` | 低電位有效 | BMC → 主機板 |
| ResetOut `RESETCON` | 27 | `gpioD3` | 低電位有效 | BMC → 主機板 |
| PowerOk `O_PWROK` | 57 | `gpioH1` | 高電位有效 | 主機板 → BMC |
| PostComplete `FM_BIOS_POST_CMPLT_N` | 215 | `gpioAA7` | 低電位有效 | 主機板 → BMC |

試跑用的模擬器規則：電源鍵短按且主機關著 → PWROK 拉高，3 秒後 POST 完成；短按且主機開著 → 關機；按住超過 4 秒 → 強制關機，之後放開不算一次按鍵；Reset 脈衝 → POST 完成拉回未完成，3 秒後再完成。用 QMP `qom-get`／`qom-set` 每 20 毫秒輪詢一次。

## 實測結果（e3c246d4i）

| 操作 | 結果 |
|---|---|
| Redfish `On`、IPMI `chassis power on` | BMC 按電源鍵 0.19～0.21 秒，約 3 秒後兩邊都回報 On |
| IPMI `chassis power reset` | 送出 Reset 脈衝，電源維持 On |
| Redfish `GracefulShutdown` | 短按電源鍵，3 秒內兩邊都回報 Off |
| Redfish `ForceOff` | 按住電源鍵約 4.03 秒後關機 |
| Redfish `PowerCycle`、IPMI `chassis power cycle`（開著時） | 強制關機，約 5 秒後再開機，POST 完成後回 On |
| Redfish `PowerCycle`（關著時） | 回 HTTP 204，但電源維持 Off，不會開機 |
| 所有 Redfish Reset 指令 | 回 HTTP 204 |

**觀察到的不一致：**ForceOff 送出後約 4 秒內，Redfish 已回報 `Off`，IPMI 還回報 `Chassis Power is on`；實際電源在按滿 4 秒後才關。這正是驗證工具交叉比對要抓的東西，報告要能呈現這段不一致的時間窗。

## 第 2 輪實測（規格審核後補測，e3c246d4i）

| 項目 | 結果 |
|---|---|
| IPMI `chassis power soft` | 短按電源鍵，3 秒內三方都 Off |
| IPMI `chassis power off` | 按住約 4 秒後關機；前幾秒 Redfish 已回報 Off、IPMI 仍是 On（和 Redfish ForceOff 一樣的不一致時間窗） |
| Redfish `ForceRestart` | 回 204，送出 Reset 脈衝，POST 重新完成，三方全程 On |
| PWROK 突然掉電（模擬器拉低，沒有 BMC 指令） | 2 秒內 IPMI 和 Redfish 都回報 Off；**SEL 沒有新紀錄，Redfish EventLog 是空的** |
| POST 一直沒完成 | 電源 On；IPMI `OperatingSystemStatus` 讀值一直是 0h、Redfish `BootProgress` 沒有這個欄位，POST 完成前後都一樣，**對外看不出 POST 狀態** |
| 帳號鎖定 | `AccountLockoutThreshold` 為 0；錯誤密碼 Redfish 3 次 401、IPMI 1 次被拒後，root 仍正常 |
| 唯讀帳號 | Roles 有 Administrator／Operator／ReadOnly；POST `AccountService/Accounts` 建 ReadOnly 帳號回 201；用它 GET system 回 200，POST ForceOff 回 403 |
| BMC 冷重開（IPMI `mc reset cold`，主機開著） | BMC 約 50 秒恢復。**QEMU 重置整台機器，GPIO 回到預設：PWROK 變 0，低電位有效的 BMC_PSOUT 和 RESETCON 讀到 0 長達約 34 秒**；試跑模擬器把它當成按住電源鍵，強制關掉主機，BMC 恢復後回報 Off |

**QMP 同時只接受一個連線：**模擬器連著時，另一個程式再連 QMP 會一直卡住。GPIO 只能由模擬器一個程式控制，其他程式透過模擬器讀狀態、下故障指令（試跑用指令檔和狀態檔）。

**BMC 冷重開要改模擬器才測得了：**收到 QMP 的 `RESET` 事件後，模擬器要重新寫回主機板的 PWROK 和 POST 狀態，而且在 BMC 重新控制 GPIO 前，不把 PSOUT／RESETCON 的低電位當成按鍵。這個修法還沒實測。

## 其他功能在 e3c246d4i 上的現況

| 項目 | 現況 |
|---|---|
| `mc info` | Device ID 32、韌體 3.02、IPMI 2.0 |
| Redfish `Managers/bmc` | FirmwareVersion `3.2.0-dev-258-g11fd1077b6`、Health OK |
| Redfish FirmwareInventory | 有 2 筆（BMC、bios_active） |
| SDR | 只有離散型 sensor（BootProgress、OperatingSystemStatus、PowerSupplyRedundancy、CPU core 等），**沒有溫度、電壓、風扇這類數值型 sensor**；Redfish `Chassis` 是空的 |
| SEL | 有 6 筆舊紀錄（時間顯示 2026-09-22），**這次的電源操作沒有新增 SEL** |
| Redfish LogServices | 有 EventLog、PostCodes、BMC Journal |
| FRU | `fru print 0` 回 Device not present |

數值型 sensor 和 SEL 事件要靠補裝置才會有：QEMU 可以在 I2C 掛 tmp105／tmp421 等溫度感測器，溫度可以用 QMP 改。但 BMC 需要對應的 device tree 和 entity-manager 設定才會建 sensor，**還沒試過**，設計階段要先確認再寫進驗收標準。

## romulus 的紀錄（不採用，但留作對照）

- IPMI、Redfish、SDR（有 occ／cpu／dimm sensor）、SEL 都能用，約 40～60 秒開機。
- 開機：chassis 上電需要 `SYS_PWROK_BUFF`（`gpioD2`）。用 QMP 讓它跟著 `BMC_POWER_UP`（`gpioD1`）之後，chassis 能上電，但 `avsbus-disable@0`、`vrm-control@0`（I2C VRM 不存在）和 `fsi-scan`（沒有 POWER9 處理器）都失敗，`obmc-chassis-poweron@0.target` 依賴失敗，BMC 自動關機，SEL 寫入 `Undetermined system hardware failure`。

## 工具備註

- WSL 沒有 sshpass：用 `SSH_ASKPASS` 加上 `SSH_ASKPASS_REQUIRE=force` 傳密碼。
- QEMU 要在一個持續存在的 `wsl.exe` 工作階段裡前景執行；用 `nohup … &` 啟動後 `wsl.exe` 結束時，程序會一起被結束。
- BMC 的 shell 是 BusyBox：`head -n 20` 可以用，`head -20` 不行。
