# Romulus VBAT IPMI 測試

本專案使用 Robot Framework，透過 IPMI 查詢 Romulus BMC 的 VBAT 感測器，確認感測器名稱與電壓讀值格式符合預期。

## 專案結構

```text
romulus_robot_test/
├── README.md
├── romulus_vars.py           # BMC 連線與認證設定
├── romulus_vbat.robot        # VBAT 測試案例
├── romulus_fan.robot         # 風扇 D-Bus sensor 測試案例（SSH + busctl）
├── output.xml               # 根目錄的舊測試結果
├── log.html / report.html    # 舊測試詳細紀錄與摘要報告
└── results/robot-dryrun/      # 較新的 dry-run 結果
    ├── output.xml
    ├── log.html
    └── report.html
```

## 模組職責

| 檔案或資源 | 職責 |
| --- | --- |
| `romulus_vbat.robot` | 匯入 IPMI keyword，執行 `sensor get vbat`，驗證回傳內容。 |
| `romulus_vars.py` | 設定 BMC 位址、IPMI 模式、連接埠、cipher 與帳號，從環境變數讀取密碼。 |
| 外部 `lib/ipmi_client.robot` | 提供 `Run IPMI Standard Command` 等共用 keyword；不包含在本目錄中。 |
| `output.xml`、`log.html`、`report.html` | Robot Framework 產生的結果、詳細紀錄與摘要報告。 |

## 執行流程

```text
Robot Framework
  → 載入 romulus_vars.py
  → 從 $ROBOT_REPO 載入 lib/ipmi_client.robot
  → 執行 Run IPMI Standard Command：sensor get vbat
  → External 模式透過本機 ipmitool 向 BMC 查詢
  → 驗證 Sensor ID 為 vbat
  → 驗證 Sensor Reading 包含數字與 Volts
  → 產生 XML 結果與 HTML 報告
```

目前只有一個測試案例：`Romulus VBAT Is Readable Via IPMI`。它檢查感測器名稱與電壓輸出格式，尚未檢查電壓是否落在合理範圍。

## 環境與依賴

- Python 與 Robot Framework。
- 外部測試資源庫，必須包含 `lib/ipmi_client.robot`，以及該資源所需的 Python 套件與其他資源。
- 實際執行 External 模式時，本機需要可用的 `ipmitool`，並能透過網路連線至 BMC。
- 環境變數 `ROBOT_REPO`：外部測試資源庫的根目錄。
- 環境變數 `BMC_TEST_IP`：BMC 位址。`romulus_vars.py` 載入時會直接讀取。
- 環境變數 `BMC_TEST_PASSWORD`：BMC 密碼。`romulus_vars.py` 載入時會直接讀取，dry-run 也需要設定。

本目錄目前沒有依賴清單或安裝腳本；外部資源庫的依賴需依其說明安裝。

`romulus_vars.py` 的目前設定如下，可依測試環境調整：

| 設定 | 值 |
| --- | --- |
| `OPENBMC_HOST` | 由 `BMC_TEST_IP` 取得 |
| `IPMI_COMMAND` | `External` |
| `IPMI_PORT` | `623` |
| `IPMI_CIPHER_LEVEL` | `17` |
| `IPMI_USERNAME` | `root` |
| `IPMI_PASSWORD` | 由 `BMC_TEST_PASSWORD` 取得 |
| `OPENBMC_USERNAME` / `OPENBMC_PASSWORD` | 沿用 IPMI 帳號與密碼 |

## 執行方式

先將 `ROBOT_REPO` 設為外部資源庫的實際路徑，並在目前 shell 中設定 `BMC_TEST_PASSWORD`。

在本專案根目錄執行 dry-run，檢查資源匯入與 keyword 是否可解析：

```sh
python -m robot --dryrun \
  --pythonpath "$ROBOT_REPO" \
  --variablefile romulus_vars.py \
  --outputdir results/robot-dryrun \
  romulus_vbat.robot
```

實際查詢 BMC 並執行斷言：

```sh
python -m robot \
  --pythonpath "$ROBOT_REPO" \
  --variablefile romulus_vars.py \
  --outputdir results/robot-run \
  romulus_vbat.robot
```

### 風扇 sensor suite

`romulus_fan.robot` 透過 SSH 在 BMC 上執行 `busctl`，檢查 `/xyz/openbmc_project/sensors/fan_tach/` 下的 fan0–fan2：
D-Bus 上必須存在、單位為 RPMS、`Functional` 為 true、讀值不可為負數。IPMI 的 sensor 表沒有定義風扇，所以這支 suite 不走 IPMI。
phosphor-hwmon 讀取失敗時會把負的 errno（例如 `-110` = ETIMEDOUT）寫進 Value，這支 suite 會把這種情況判為失敗。

需要 `BMC_TEST_IP`，並多加 `--pythonpath "$ROBOT_REPO/lib"`（`bmc_ssh_utils.py` 需要它）；本機需安裝 `robotframework-sshlibrary`：

```sh
python -m robot \
  --pythonpath "$ROBOT_REPO" \
  --pythonpath "$ROBOT_REPO/lib" \
  --variablefile romulus_vars.py \
  --outputdir results/fan-run \
  romulus_fan.robot
```

執行後可開啟輸出目錄中的 `report.html` 查看摘要，或開啟 `log.html` 查看詳細步驟。

## 既有驗證結果

以下是 2026-12-07 留存報告的狀態，不代表目前環境已重新驗證：

| 結果位置 | 狀態 | 說明 |
| --- | --- | --- |
| 根目錄 `output.xml` | 1 個案例失敗 | 找不到 `lib/ipmi_client.robot`，因此無法解析 `Run IPMI Standard Command`。 |
| `results/robot-dryrun/output.xml` | 1 個案例通過 | 當時可成功載入外部資源並解析 keyword。 |

dry-run 不會實際查詢 BMC，也不會執行輸出內容的斷言。目前留存結果尚無 VBAT 真實讀值成功的證據。
