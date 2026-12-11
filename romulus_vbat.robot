*** Settings ***
Resource    lib/ipmi_client.robot

*** Test Cases ***
Romulus VBAT Is Readable Via IPMI
    ${out}=    Run IPMI Standard Command    sensor get vbat
    Should Match Regexp    ${out}    (?im)^Sensor ID[^:]*:\\s*vbat\\b
    Should Match Regexp    ${out}    (?im)^Sensor Reading[^:]*:\\s*[0-9.]+[^\\n]*Volts
