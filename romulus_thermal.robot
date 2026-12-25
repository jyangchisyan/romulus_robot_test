*** Settings ***
Documentation     Romulus 溫度感測器，透過 SSH 在 BMC 上用 busctl 讀 D-Bus。
...               這台 BMC 目前可能沒有溫度物件；選測器只在探測到溫度感測器時才執行本 suite。
...               這裡只檢查物件、單位與讀值是否可判定，不使用教學用的 65°C 門檻。
Library           String
Library           SSHLibrary
Suite Setup       Connect To BMC
Suite Teardown    Close All Connections
Test Timeout      2 minutes

*** Variables ***
${TEMP_PATH_ROOT}     /xyz/openbmc_project/sensors/temperature
${MAPPER}             xyz.openbmc_project.ObjectMapper /xyz/openbmc_project/object_mapper xyz.openbmc_project.ObjectMapper
${VALUE_IFACE}        xyz.openbmc_project.Sensor.Value
${OPSTATUS_IFACE}     xyz.openbmc_project.State.Decorator.OperationalStatus
${BUSCTL_TIMEOUT}     15
${SSH_CMD_TIMEOUT}    25 seconds

*** Test Cases ***
Temperature Sensors Are Present On D-Bus
    ${paths}=    List Temperature Paths
    Should Not Be Empty    ${paths}    msg=D-Bus 上找不到溫度感測器

Temperature Sensor Reading Is Valid
    [Documentation]    每個溫度感測器：單位為 DegreesC、Functional 為 true、Value 可解析。
    ${paths}=    List Temperature Paths
    Should Not Be Empty    ${paths}    msg=D-Bus 上找不到溫度感測器
    FOR    ${path}    IN    @{paths}
        Temperature Reading Should Be Valid    ${path}
    END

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

List Temperature Paths
    ${out}    ${err}    ${rc}=    BMC Execute Command
    ...    busctl --timeout=${BUSCTL_TIMEOUT} call ${MAPPER} GetSubTreePaths sias ${TEMP_PATH_ROOT} 0 1 ${VALUE_IFACE}
    ${paths}=    Get Regexp Matches    ${out}    "(/xyz/openbmc_project/sensors/temperature/[^"]+)"    1
    RETURN    ${paths}

Temperature Reading Should Be Valid
    [Arguments]    ${path}
    ${service}=    Get Sensor Service    ${path}

    ${unit}=    Get Busctl Property    ${service}    ${path}    ${VALUE_IFACE}    Unit
    Should Be Equal    ${unit}    s "xyz.openbmc_project.Sensor.Value.Unit.DegreesC"
    ...    msg=${path} 單位不是 DegreesC：${unit}

    ${functional}=    Get Busctl Property    ${service}    ${path}    ${OPSTATUS_IFACE}    Functional
    Should Be Equal    ${functional}    b true    msg=${path} Functional 不是 true

    ${raw}=    Get Busctl Property    ${service}    ${path}    ${VALUE_IFACE}    Value
    ${matches}=    Get Regexp Matches    ${raw}    ^d (\\S+)$    1
    Should Not Be Empty    ${matches}    msg=${path} Value 格式無法解析：${raw}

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
