*** Settings ***
Documentation     Romulus fan tach sensors，透過 SSH 在 BMC 上用 busctl 讀 D-Bus。
...               IPMI 的 sensor 表沒有定義風扇，所以這裡直接檢查 D-Bus。
...               phosphor-hwmon 讀取失敗時會把負的 errno（例如 -110 = ETIMEDOUT）
...               寫進 Value，且 Functional 仍為 true，因此需要明確檢查數值。
...               不使用 bmc_ssh_utils：其 func_timer 在 macOS 會呼叫 GNU ps
...               （ps --no-headers），導致 SSH 指令尚未回傳就失敗。
Library           String
Library           SSHLibrary
Suite Setup       Connect To BMC
Suite Teardown    Close All Connections
Test Timeout      2 minutes

*** Variables ***
@{FAN_NAMES}          fan0    fan1    fan2
${FAN_PATH_ROOT}      /xyz/openbmc_project/sensors/fan_tach
${MAPPER}             xyz.openbmc_project.ObjectMapper /xyz/openbmc_project/object_mapper xyz.openbmc_project.ObjectMapper
${VALUE_IFACE}        xyz.openbmc_project.Sensor.Value
${OPSTATUS_IFACE}     xyz.openbmc_project.State.Decorator.OperationalStatus
# busctl 單次呼叫上限（秒）；風扇讀取卡住時讓 busctl 自己放棄，而不是整支測試掛住。
${BUSCTL_TIMEOUT}     15
${SSH_CMD_TIMEOUT}    25 seconds

*** Test Cases ***
Fan Tach Sensors Are Present On D-Bus
    ${out}    ${err}    ${rc}=    BMC Execute Command
    ...    busctl --timeout=${BUSCTL_TIMEOUT} call ${MAPPER} GetSubTreePaths sias ${FAN_PATH_ROOT} 0 1 ${VALUE_IFACE}
    FOR    ${fan}    IN    @{FAN_NAMES}
        Should Contain    ${out}    "${FAN_PATH_ROOT}/${fan}"
        ...    msg=D-Bus 上找不到 ${FAN_PATH_ROOT}/${fan}
    END

Fan Tach Sensor Reading Is Valid
    [Documentation]    每個風扇：Value 要在時限內讀得到、單位為 RPMS、不可為負數，且 Functional 為 true。
    [Template]    Fan Reading Should Be Valid
    fan0
    fan1
    fan2

*** Keywords ***
Connect To BMC
    Open Connection    ${OPENBMC_HOST}    timeout=30 seconds
    Login    ${OPENBMC_USERNAME}    ${OPENBMC_PASSWORD}

BMC Execute Command
    [Arguments]    ${cmd}
    ${out}    ${err}    ${rc}=    Execute Command    ${cmd}
    ...    return_stdout=True    return_stderr=True    return_rc=True
    ...    timeout=${SSH_CMD_TIMEOUT}
    Should Be Equal As Integers    ${rc}    0
    ...    msg=BMC 指令失敗（rc=${rc}）：${cmd}${\n}${err}
    RETURN    ${out}    ${err}    ${rc}

Fan Reading Should Be Valid
    [Arguments]    ${fan}
    ${path}=    Set Variable    ${FAN_PATH_ROOT}/${fan}
    ${service}=    Get Sensor Service    ${path}

    ${unit}=    Get Busctl Property    ${service}    ${path}    ${VALUE_IFACE}    Unit
    Should Be Equal    ${unit}    s "xyz.openbmc_project.Sensor.Value.Unit.RPMS"
    ...    msg=${fan} 單位不是 RPMS：${unit}

    ${functional}=    Get Busctl Property    ${service}    ${path}    ${OPSTATUS_IFACE}    Functional
    Should Be Equal    ${functional}    b true    msg=${fan} Functional 不是 true

    ${raw}=    Get Busctl Property    ${service}    ${path}    ${VALUE_IFACE}    Value
    ${matches}=    Get Regexp Matches    ${raw}    ^d (\\S+)$    1
    Should Not Be Empty    ${matches}    msg=${fan} Value 格式無法解析：${raw}
    ${value}=    Convert To Number    ${matches}[0]
    Should Be True    ${value} >= 0
    ...    msg=${fan} 讀值 ${value} 為負數（可能是 hwmon 讀取錯誤碼，-110 = ETIMEDOUT）

Get Sensor Service
    [Arguments]    ${path}
    ${out}    ${err}    ${rc}=    BMC Execute Command
    ...    busctl --timeout=${BUSCTL_TIMEOUT} call ${MAPPER} GetObject sas ${path} 0
    ${matches}=    Get Regexp Matches    ${out}    a\\{sas\\} \\d+ "([^"]+)"    1
    Should Not Be Empty    ${matches}    msg=ObjectMapper 找不到 ${path} 的服務
    RETURN    ${matches}[0]

Get Busctl Property
    [Arguments]    ${service}    ${path}    ${iface}    ${prop}
    ${out}    ${err}    ${rc}=    BMC Execute Command
    ...    busctl --timeout=${BUSCTL_TIMEOUT} get-property ${service} ${path} ${iface} ${prop}
    ${out}=    Strip String    ${out}
    RETURN    ${out}
