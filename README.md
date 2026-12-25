# Romulus BMC 測試

本專案用 Robot Framework 驗證 Romulus BMC。它可以單獨執行 VBAT、風扇、溫度 suite，也可以先探測 BMC 狀態，再只跑被選中的本地與上游案例。

## 專案結構

```text
romulus_robot_test/
├── README.md
├── .gitignore                # 忽略 .env、results/ 與本機報告
├── romulus_vars.py           # BMC 連線與認證設定
├── run_selected.py           # 探測 BMC、套規則、只跑被選中的測試
├── romulus_vbat.robot        # VBAT IPMI 測試
├── romulus_fan.robot         # 風扇 D-Bus 測試（SSH + busctl）
├── romulus_thermal.robot     # 溫度 D-Bus 測試（有溫度感測器才執行）
└── results/                  # 本機測試輸出
    └── robot-dryrun/         # 先前加入版本庫的 dry-run 紀錄
```

`.env` 只留在本機，已列入 `.gitignore`。新的測試輸出寫入 `results/`，這個目錄也已忽略；倉庫裡仍保留先前加入的 `results/robot-dryrun/`。

## 模組職責

| 檔案或資源 | 職責 |
| --- | --- |
| `run_selected.py` | 平行探測 IPMI、SSH、Redfish，組合電源、風扇、溫度特徵後選測。 |
| `romulus_vbat.robot` | 透過 IPMI 執行 `sensor get vbat`，檢查感測器名稱與電壓輸出格式。 |
| `romulus_fan.robot` | 以 SSHLibrary 登入 BMC，用 `busctl` 檢查 fan0–fan2。 |
| `romulus_thermal.robot` | 以 SSHLibrary 檢查 D-Bus 溫度物件、單位與讀值格式。 |
| `romulus_vars.py` | 設定 BMC 位址、IPMI 模式、連接埠、cipher 與帳號；密碼從環境變數讀取。 |
| 外部 `openbmc-test-automation` | 提供 IPMI keyword，以及連線就緒、Device ID、cipher、Manager 等上游案例。 |

## 測試內容

### VBAT

`romulus_vbat.robot` 檢查：

- Sensor ID 為 `vbat`
- Sensor Reading 含數字且單位為 `Volts`

它目前只檢查輸出格式，不檢查電壓是否落在合理範圍。

### 風扇

`romulus_fan.robot` 不走 IPMI，因為這台 BMC 的 IPMI sensor 表沒有風扇。它透過 SSH 讀 D-Bus：

- `/xyz/openbmc_project/sensors/fan_tach/` 下必須有 `fan0`、`fan1`、`fan2`
- 單位必須是 `RPMS`
- `Functional` 必須是 `true`
- `Value` 不可為負數

phosphor-hwmon 讀取失敗時，會把負的 errno 寫進 `Value`。例如 `-110` 代表 `ETIMEDOUT`，此時 `Functional` 仍可能是 `true`，所以必須另外檢查數值。

這支 suite 直接使用 SSHLibrary。外部 `bmc_ssh_utils.py` 在 macOS 會呼叫 GNU `ps --no-headers`，不適合在這台測試主機上使用。

### 溫度

`romulus_thermal.robot` 檢查 D-Bus `/xyz/openbmc_project/sensors/temperature/`：

- 至少有一個溫度物件
- 單位必須是 `DegreesC`
- `Functional` 必須是 `true`
- `Value` 必須能解析

它只確認讀值可判定，不使用 `ServerThermalTestingCourse` 裡 65°C、每分鐘升溫等教學門檻。那些數字不能當成這台 BMC 的安全標準。

### 依 BMC 狀態選測

`run_selected.py` 會先平行探測 IPMI、SSH、Redfish，再依特徵決定每個案例是執行、略過或棄答：

| 條件 | 執行的測試 |
| --- | --- |
| Redfish `/redfish/v1` 可達 | `Test Redfish Setup` |
| SSH 可登入 | `Test SSH Setup` |
| IPMI 可達 | `Test IPMI Setup` |
| IPMI 可達 | `Get Device ID Via IPMI` |
| IPMI 可達 | `Verify Supported Ciphers` |
| Redfish `Managers/bmc` 可讀 | `Verify Redfish BMC Manager Properties` |
| Redfish Manager 有 `FirmwareVersion` | `Verify Redfish BMC Firmware Version` |
| IPMI 可讀到 `vbat` | `Romulus VBAT Is Readable Via IPMI` |
| SSH 可登入且風扇清單可讀 | `Fan Tach Sensors Are Present On D-Bus` |
| SSH 可登入、機箱電源為 on、且 fan0–fan2 都在 | `Fan Tach Sensor Reading Is Valid` |
| D-Bus 或 Redfish 找得到溫度感測器 | `Temperature Sensors Are Present On D-Bus` |
| 找得到溫度感測器，且機箱電源為 on | `Temperature Sensor Reading Is Valid` |

選測用的特徵包括電源狀態、風扇是否存在、風扇讀值是否有效、溫度感測器數量，以及 VBAT 是否可讀。關機時風扇仍可能顯示 `Functional=true`，但 `Value` 是 `-110`，所以選測會同時看電源與讀值。

效率作法：

- IPMI、SSH、Redfish 同時探測
- 先讀電源，再決定要不要取風扇與溫度讀值
- 機箱電源為 off 時，略過風扇與溫度讀值，避免把 `-110` 當成散熱故障
- 沒有溫度感測器時，略過溫度 suite
- 電源未知、或 SSH 已登入但感測器清單讀不到時，該案例棄答，不硬跑

Manager 沒有 `FirmwareVersion` 時，版本比對也會略過。決策寫入 `results/selected-run-<UTC時間>/decision.json`，內容不含 BMC 密碼。報告會列出判定覆蓋率：已判定案例數除以候選案例數。

結束碼：

| 結束碼 | 意義 |
| --- | --- |
| `0` | 被選中的測試全部通過 |
| `1` | 至少一個被選中的測試失敗 |
| `2` | 缺少必要環境變數，或沒有任何測試被選中 |

## 環境與依賴

- Python 與 Robot Framework
- 本機 `ipmitool`
- `robotframework-sshlibrary`、`paramiko`、`psutil`
- 外部測試資源庫 `openbmc-test-automation`，需包含 `lib/ipmi_client.robot` 及其依賴
- 可連線的 Romulus BMC

上游 SSH 案例在 macOS 需要 `psutil`。若未安裝，`BMC Execute Command` 會改呼叫 GNU `ps --no-headers` 並失敗。

環境變數：

| 變數 | 用途 |
| --- | --- |
| `ROBOT_REPO` | 外部測試資源庫根目錄 |
| `BMC_TEST_IP` | BMC 位址 |
| `BMC_TEST_PASSWORD` | BMC 密碼 |

`romulus_vars.py` 會在載入時讀取 `BMC_TEST_IP` 與 `BMC_TEST_PASSWORD`。dry-run 也需要這兩個變數。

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

在專案根目錄準備環境變數。本機可用已列入 `.gitignore` 的 `.env`：

```sh
# .env 範例，請換成實際值
ROBOT_REPO=$HOME/workspace/openbmc-test-automation
BMC_TEST_IP=<BMC 位址>
BMC_TEST_PASSWORD=<BMC 密碼>
```

`run_selected.py` 會自行讀取專案根目錄的 `.env`；已存在的環境變數不會被覆蓋。單獨執行 Robot suite 時，請先載入：

```sh
set -a
source .env
set +a
```

若沒有 `.env`，請自行設定 `ROBOT_REPO`、`BMC_TEST_IP`、`BMC_TEST_PASSWORD`。

請使用已安裝上述套件的 Python，例如外部測試庫的虛擬環境：

```sh
"$ROBOT_REPO/.venv/bin/python" -m run_selected
```

### 單獨執行 VBAT

```sh
"$ROBOT_REPO/.venv/bin/python" -m robot \
  --pythonpath "$ROBOT_REPO" \
  --variablefile romulus_vars.py \
  --outputdir results/robot-run \
  romulus_vbat.robot
```

### 單獨執行風扇 suite

```sh
"$ROBOT_REPO/.venv/bin/python" -m robot \
  --variablefile romulus_vars.py \
  --outputdir results/fan-run \
  romulus_fan.robot
```

### 單獨執行溫度 suite

只有 BMC 上真的有溫度感測器時才需要跑：

```sh
"$ROBOT_REPO/.venv/bin/python" -m robot \
  --variablefile romulus_vars.py \
  --outputdir results/thermal-run \
  romulus_thermal.robot
```

執行後可開啟輸出目錄中的 `report.html` 查看摘要，或開啟 `log.html` 查看詳細步驟。

## 最近一次驗證

2026-12-25 以更新後的 `run_selected.py` 對實驗室 BMC 執行。當時 IPMI、SSH、Redfish 都可達，VBAT 為 `1.882 V`，機箱電源為 off，Manager 沒有 `FirmwareVersion`，D-Bus 與 Redfish 都沒有溫度感測器。探測耗時 `8.127` 秒，判定覆蓋率 `100%`。

| 測試 | 結果 |
| --- | --- |
| `Test Redfish Setup` | 通過 |
| `Test SSH Setup` | 通過 |
| `Test IPMI Setup` | 通過 |
| `Get Device ID Via IPMI` | 通過 |
| `Verify Supported Ciphers` | 通過 |
| `Verify Redfish BMC Manager Properties` | 通過 |
| `Romulus VBAT Is Readable Via IPMI` | 通過 |
| `Fan Tach Sensors Are Present On D-Bus` | 通過 |
| `Verify Redfish BMC Firmware Version` | 略過 |
| `Fan Tach Sensor Reading Is Valid` | 略過 |
| `Temperature Sensors Are Present On D-Bus` | 略過 |
| `Temperature Sensor Reading Is Valid` | 略過 |

這份結果只代表當時那一次執行。電源打開後應再跑一次，風扇讀值案例才會被選入。若之後出現溫度感測器，溫度 suite 也會被選入。
