#!/usr/bin/env python3
"""Probe the BMC, apply selection rules, then run only the chosen Robot tests."""

from __future__ import annotations

import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FAN_NAMES = ("fan0", "fan1", "fan2")
FAN_PATH_ROOT = "/xyz/openbmc_project/sensors/fan_tach"
TEMP_PATH_ROOT = "/xyz/openbmc_project/sensors/temperature"
MAPPER = (
    "xyz.openbmc_project.ObjectMapper "
    "/xyz/openbmc_project/object_mapper "
    "xyz.openbmc_project.ObjectMapper"
)
VBAT_TEST = "Romulus VBAT Is Readable Via IPMI"
FAN_PRESENT_TEST = "Fan Tach Sensors Are Present On D-Bus"
FAN_READING_TEST = "Fan Tach Sensor Reading Is Valid"
TEMP_PRESENT_TEST = "Temperature Sensors Are Present On D-Bus"
TEMP_READING_TEST = "Temperature Sensor Reading Is Valid"
SETUP_SUITE = "templates/test_openbmc_setup.robot"
DEVICE_ID_SUITE = "ipmi/test_ipmi_device_id.robot"
CIPHER_SUITE = "ipmi/test_ipmi_cipher.robot"
MANAGER_SUITE = "redfish/managers/test_managers_bmc.robot"


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        value = os.path.expandvars(value)
        os.environ.setdefault(key, value)


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"缺少環境變數 {name}")
    return value


def run_ipmi(host: str, password: str, *ipmi_args: str) -> tuple[int, str]:
    env = os.environ.copy()
    env["IPMI_PASSWORD"] = password
    cmd = [
        "ipmitool",
        "-I",
        "lanplus",
        "-C",
        "17",
        "-N",
        "3",
        "-p",
        "623",
        "-U",
        "root",
        "-E",
        "-H",
        host,
        *ipmi_args,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    output = (result.stdout or "") + (result.stderr or "")
    return result.returncode, output.strip()


def parse_power_state(output: str) -> str:
    match = re.search(r"Chassis Power is (\w+)", output, re.IGNORECASE)
    if not match:
        return "unknown"
    return match.group(1).lower()


def parse_vbat_reading(output: str) -> float | None:
    match = re.search(
        r"Sensor Reading\s*:\s*([0-9.]+)\s*.*Volts",
        output,
        re.IGNORECASE,
    )
    if not match:
        return None
    return float(match.group(1))


def parse_subtree_paths(output: str) -> list[str]:
    return re.findall(r'"(/xyz/openbmc_project/sensors/[^"]+)"', output)


def ssh_exec(client, command: str) -> tuple[int, str, str]:
    _, stdout, stderr = client.exec_command(command, timeout=20)
    out = stdout.read().decode("utf-8", "replace").strip()
    err = stderr.read().decode("utf-8", "replace").strip()
    rc = stdout.channel.recv_exit_status()
    return rc, out, err


def list_sensor_paths(client, root: str) -> tuple[list[str], str]:
    rc, out, err = ssh_exec(
        client,
        "busctl --timeout=15 call "
        f"{MAPPER} GetSubTreePaths sias {root} 0 1 "
        "xyz.openbmc_project.Sensor.Value",
    )
    if rc != 0:
        return [], err or out or f"busctl rc={rc}"
    return parse_subtree_paths(out), ""


def read_sensor_value(client, path: str) -> float | None:
    svc_rc, svc_out, _ = ssh_exec(
        client,
        "busctl --timeout=15 call "
        f"{MAPPER} GetObject sas {path} 0",
    )
    if svc_rc != 0:
        return None
    match = re.search(r'a\{sas\} \d+ "([^"]+)"', svc_out)
    if not match:
        return None
    service = match.group(1)
    val_rc, val_out, _ = ssh_exec(
        client,
        "busctl --timeout=15 get-property "
        f"{service} {path} xyz.openbmc_project.Sensor.Value Value",
    )
    if val_rc != 0:
        return None
    parts = val_out.split()
    try:
        return float(parts[1])
    except (IndexError, ValueError):
        return None


def probe_ipmi(host: str, password: str) -> dict:
    status = {
        "ok": False,
        "mc_info": [],
        "power_state": "unknown",
        "power_raw": "",
        "vbat_readable": False,
        "vbat_reading": None,
    }
    mc_rc, mc_out = run_ipmi(host, password, "mc", "info")
    status["ok"] = mc_rc == 0
    status["mc_info"] = mc_out.splitlines()[:3]
    if not status["ok"]:
        status["power_raw"] = mc_out
        return status

    power_rc, power_out = run_ipmi(host, password, "power", "status")
    status["power_raw"] = power_out
    status["power_state"] = (
        parse_power_state(power_out) if power_rc == 0 else "unknown"
    )
    vbat_rc, vbat_out = run_ipmi(host, password, "sensor", "get", "vbat")
    reading = parse_vbat_reading(vbat_out) if vbat_rc == 0 else None
    status["vbat_readable"] = reading is not None
    status["vbat_reading"] = reading
    return status


def probe_ssh_inventory(host: str, password: str) -> dict:
    status = {
        "ok": False,
        "inventory_ok": False,
        "fans_present": [],
        "temp_paths": [],
        "error": "",
        "client": None,
    }
    try:
        import paramiko
    except ImportError:
        status["error"] = "paramiko 未安裝，無法探測 SSH"
        return status

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            host,
            username="root",
            password=password,
            timeout=10,
            allow_agent=False,
            look_for_keys=False,
        )
        status["ok"] = True
        fan_paths, fan_error = list_sensor_paths(client, FAN_PATH_ROOT)
        temp_paths, temp_error = list_sensor_paths(client, TEMP_PATH_ROOT)
        status["fans_present"] = [
            fan for fan in FAN_NAMES if f"{FAN_PATH_ROOT}/{fan}" in fan_paths
        ]
        status["temp_paths"] = temp_paths
        if fan_error and not fan_paths:
            status["error"] = fan_error
            client.close()
            return status
        status["inventory_ok"] = True
        if temp_error and "not found" not in temp_error.lower():
            status["error"] = temp_error
        status["client"] = client
        return status
    except Exception as exc:  # noqa: BLE001 - probe must not crash the runner
        status["error"] = str(exc)
        client.close()
        return status


def probe_sensor_values(client, paths: list[str]) -> dict[str, float | None]:
    values: dict[str, float | None] = {}
    for path in paths:
        values[path.rsplit("/", 1)[-1]] = read_sensor_value(client, path)
    return values


def redfish_get(host: str, path: str, password: str | None = None) -> tuple[int, dict | None, str]:
    url = f"https://{host}{path}"
    request = urllib.request.Request(url)
    if password is not None:
        token = b64encode(f"root:{password}".encode("utf-8")).decode("ascii")
        request.add_header("Authorization", f"Basic {token}")
    context = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(request, context=context, timeout=10) as response:
            body = response.read().decode("utf-8", "replace")
            payload = json.loads(body) if body else {}
            return response.status, payload, ""
    except urllib.error.HTTPError as exc:
        return exc.code, None, str(exc)
    except Exception as exc:  # noqa: BLE001 - probe must not crash the runner
        return 0, None, str(exc)


def probe_redfish(host: str, password: str) -> dict:
    status = {
        "ok": False,
        "manager_ok": False,
        "firmware_version": None,
        "manager_power_state": None,
        "thermal_metrics_ok": False,
        "thermal_readings": [],
        "error": "",
    }
    root_status, root_payload, root_error = redfish_get(host, "/redfish/v1")
    if root_status != 200 or not isinstance(root_payload, dict):
        status["error"] = root_error or f"Redfish root HTTP {root_status}"
        return status
    status["ok"] = True

    mgr_status, manager, mgr_error = redfish_get(
        host, "/redfish/v1/Managers/bmc", password
    )
    if mgr_status != 200 or not isinstance(manager, dict):
        status["error"] = mgr_error or f"Managers/bmc HTTP {mgr_status}"
        return status
    status["manager_ok"] = True
    firmware = manager.get("FirmwareVersion")
    status["firmware_version"] = firmware if firmware else None
    status["manager_power_state"] = manager.get("PowerState")

    metrics_status, metrics, _ = redfish_get(
        host,
        "/redfish/v1/Chassis/chassis/ThermalSubsystem/ThermalMetrics",
        password,
    )
    if metrics_status == 200 and isinstance(metrics, dict):
        status["thermal_metrics_ok"] = True
        readings = metrics.get("TemperatureReadingsCelsius") or []
        status["thermal_readings"] = readings if isinstance(readings, list) else []
    return status


def decision(
    suite: str,
    test: str,
    status: str,
    reason: str,
    origin: str,
) -> dict:
    return {
        "suite": suite,
        "test": test,
        "run": status == "run",
        "status": status,
        "reason": reason,
        "origin": origin,
    }


def fan_values_valid(fan_values: dict) -> bool:
    if set(fan_values) != set(FAN_NAMES):
        return False
    return all(
        isinstance(value, (int, float)) and value >= 0
        for value in fan_values.values()
    )


def temp_values_valid(temp_values: dict) -> bool:
    if not temp_values:
        return False
    return all(isinstance(value, (int, float)) for value in temp_values.values())


def select_tests(probe: dict) -> list[dict]:
    decisions = []

    decisions.append(
        decision(
            SETUP_SUITE,
            "Test Redfish Setup",
            "run" if probe["redfish_ok"] else "skip",
            "Redfish /redfish/v1 可達" if probe["redfish_ok"] else "Redfish 不可達，略過 Redfish 就緒檢查",
            "upstream",
        )
    )
    decisions.append(
        decision(
            SETUP_SUITE,
            "Test SSH Setup",
            "run" if probe["ssh_ok"] else "skip",
            "SSH 可登入 BMC" if probe["ssh_ok"] else "SSH 無法登入 BMC，略過 SSH 就緒檢查",
            "upstream",
        )
    )
    decisions.append(
        decision(
            SETUP_SUITE,
            "Test IPMI Setup",
            "run" if probe["ipmi_ok"] else "skip",
            "IPMI 可達" if probe["ipmi_ok"] else "IPMI 不可達，略過 IPMI 就緒檢查",
            "upstream",
        )
    )
    decisions.append(
        decision(
            DEVICE_ID_SUITE,
            "Get Device ID Via IPMI",
            "run" if probe["ipmi_ok"] else "skip",
            "IPMI 可達，讀取 Device ID" if probe["ipmi_ok"] else "IPMI 不可達，略過 Device ID",
            "upstream",
        )
    )
    decisions.append(
        decision(
            CIPHER_SUITE,
            "Verify Supported Ciphers",
            "run" if probe["ipmi_ok"] else "skip",
            "IPMI 可達，檢查支援的 cipher" if probe["ipmi_ok"] else "IPMI 不可達，略過 cipher 檢查",
            "upstream",
        )
    )
    decisions.append(
        decision(
            MANAGER_SUITE,
            "Verify Redfish BMC Manager Properties",
            "run" if probe["redfish_manager_ok"] else "skip",
            "Redfish Managers/bmc 可讀" if probe["redfish_manager_ok"] else "Redfish Manager 不可讀，略過屬性檢查",
            "upstream",
        )
    )
    firmware_ready = bool(probe["redfish_firmware_version"])
    decisions.append(
        decision(
            MANAGER_SUITE,
            "Verify Redfish BMC Firmware Version",
            "run" if firmware_ready else "skip",
            (
                "Redfish Manager 有 FirmwareVersion"
                if firmware_ready
                else "Redfish Manager 沒有 FirmwareVersion，略過版本比對"
            ),
            "upstream",
        )
    )

    vbat_run = probe["ipmi_ok"] and probe["vbat_readable"]
    decisions.append(
        decision(
            "romulus_vbat.robot",
            VBAT_TEST,
            "run" if vbat_run else "skip",
            "IPMI 可讀到 vbat sensor" if vbat_run else "IPMI 無法讀取 vbat，略過 VBAT suite",
            "local",
        )
    )

    if not probe["ssh_ok"]:
        present_status, present_reason = "skip", "SSH 無法登入 BMC，略過風扇存在檢查"
    elif not probe["ssh_inventory_ok"]:
        present_status, present_reason = "abstain", "SSH 已登入，但風扇清單讀不到，風扇存在檢查棄答"
    else:
        present_status, present_reason = "run", "SSH 可登入 BMC，檢查風扇物件是否存在"
    decisions.append(
        decision(
            "romulus_fan.robot",
            FAN_PRESENT_TEST,
            present_status,
            present_reason,
            "local",
        )
    )

    if not probe["ssh_ok"]:
        reading_status, reading_reason = "skip", "SSH 無法登入 BMC，略過風扇讀值檢查"
    elif not probe["ssh_inventory_ok"]:
        reading_status, reading_reason = "abstain", "風扇清單讀不到，風扇讀值檢查棄答"
    elif probe["power_state"] == "unknown":
        reading_status, reading_reason = "abstain", "機箱電源未知，風扇讀值檢查棄答"
    elif probe["power_state"] != "on":
        reading_status, reading_reason = (
            "skip",
            f"機箱電源為 {probe['power_state']}，風扇轉速讀值不列入本次執行",
        )
    elif set(probe["fans_present"]) != set(FAN_NAMES):
        reading_status, reading_reason = "skip", "D-Bus 上風扇物件不完整，先只跑存在檢查"
    elif not probe["fan_values_sampled"]:
        reading_status, reading_reason = "abstain", "電源為 on，但風扇讀值尚未取得，棄答"
    else:
        reading_status = "run"
        if fan_values_valid(probe["fan_values"]):
            reading_reason = "電源為 on 且 fan0–fan2 讀值有效，檢查轉速讀值"
        else:
            reading_reason = "電源為 on 且風扇讀值異常或無效，執行讀值檢查以確認故障"
    decisions.append(
        decision(
            "romulus_fan.robot",
            FAN_READING_TEST,
            reading_status,
            reading_reason,
            "local",
        )
    )

    temp_present = bool(probe["temp_paths"] or probe["redfish_thermal_readings"])
    if not probe["ssh_ok"] and not probe["redfish_thermal_readings"]:
        temp_present_status, temp_present_reason = (
            "skip",
            "SSH 無法登入，且 Redfish 沒有溫度讀值，略過溫度存在檢查",
        )
    elif probe["ssh_ok"] and not probe["ssh_inventory_ok"] and not probe["redfish_thermal_readings"]:
        temp_present_status, temp_present_reason = (
            "abstain",
            "溫度清單讀不到，溫度存在檢查棄答",
        )
    elif not temp_present:
        temp_present_status, temp_present_reason = (
            "skip",
            "BMC 沒有溫度感測器，無法套用散熱特徵，略過溫度檢查",
        )
    else:
        temp_present_status, temp_present_reason = (
            "run",
            "已發現溫度感測器，檢查溫度物件是否存在",
        )
    decisions.append(
        decision(
            "romulus_thermal.robot",
            TEMP_PRESENT_TEST,
            temp_present_status,
            temp_present_reason,
            "local",
        )
    )

    if temp_present_status != "run":
        temp_reading_status = temp_present_status
        temp_reading_reason = (
            "沒有可判定的溫度感測器，略過溫度讀值檢查"
            if temp_present_status == "skip"
            else "溫度感測器狀態無法判定，溫度讀值檢查棄答"
        )
    elif probe["power_state"] == "unknown":
        temp_reading_status, temp_reading_reason = (
            "abstain",
            "機箱電源未知，溫度讀值檢查棄答",
        )
    elif probe["power_state"] != "on":
        temp_reading_status, temp_reading_reason = (
            "skip",
            f"機箱電源為 {probe['power_state']}，溫度讀值不列入本次執行",
        )
    elif probe["temp_paths"] and not probe["temp_values_sampled"]:
        temp_reading_status, temp_reading_reason = (
            "abstain",
            "電源為 on，但溫度讀值尚未取得，棄答",
        )
    else:
        temp_reading_status = "run"
        if probe["temp_paths"] and temp_values_valid(probe["temp_values"]):
            temp_reading_reason = "電源為 on 且溫度讀值有效，檢查溫度讀值"
        elif probe["redfish_thermal_readings"] and not probe["temp_paths"]:
            temp_reading_reason = "Redfish 有溫度讀值，檢查溫度讀值"
        else:
            temp_reading_reason = "電源為 on 且溫度讀值異常或無效，執行讀值檢查以確認故障"
    decisions.append(
        decision(
            "romulus_thermal.robot",
            TEMP_READING_TEST,
            temp_reading_status,
            temp_reading_reason,
            "local",
        )
    )
    return decisions


def summarize_decisions(decisions: list[dict]) -> dict:
    total = len(decisions)
    run_count = sum(1 for item in decisions if item["status"] == "run")
    skip_count = sum(1 for item in decisions if item["status"] == "skip")
    abstain_count = sum(1 for item in decisions if item["status"] == "abstain")
    decided = run_count + skip_count
    coverage = None if total == 0 else decided / total * 100
    return {
        "candidates": total,
        "run": run_count,
        "skip": skip_count,
        "abstain": abstain_count,
        "coverage_percent": coverage,
    }


def run_robot(
    suite_path: Path,
    tests: list[str],
    outputdir: Path,
    robot_repo: Path,
    cwd: Path,
) -> int:
    cmd = [
        sys.executable,
        "-m",
        "robot",
        "--pythonpath",
        str(robot_repo),
        "--pythonpath",
        str(robot_repo / "lib"),
        "--variablefile",
        str(ROOT / "romulus_vars.py"),
        "--outputdir",
        str(outputdir),
    ]
    for test in tests:
        cmd.extend(["--test", test])
    cmd.append(str(suite_path))
    print("執行:", " ".join(cmd), flush=True)
    result = subprocess.run(cmd, cwd=cwd)
    return result.returncode


def main() -> int:
    load_dotenv(ROOT / ".env")
    host = require_env("BMC_TEST_IP")
    password = require_env("BMC_TEST_PASSWORD")
    robot_repo = Path(require_env("ROBOT_REPO")).expanduser().resolve()

    print(f"探測 BMC {host} ...", flush=True)
    probe_started = time.monotonic()
    ssh_client = None
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            ipmi_future = pool.submit(probe_ipmi, host, password)
            ssh_future = pool.submit(probe_ssh_inventory, host, password)
            redfish_future = pool.submit(probe_redfish, host, password)
            ipmi = ipmi_future.result()
            ssh = ssh_future.result()
            redfish = redfish_future.result()

        ssh_client = ssh.pop("client", None)
        fan_values: dict = {}
        temp_values: dict = {}
        fan_values_sampled = False
        temp_values_sampled = False
        power_state = ipmi["power_state"]

        # 電源關閉時，風扇與溫度讀值通常是無效錯誤碼；先看電源，再決定要不要讀值。
        if ssh_client is not None and ssh["inventory_ok"] and power_state != "off":
            if ssh["fans_present"]:
                fan_paths = [f"{FAN_PATH_ROOT}/{fan}" for fan in ssh["fans_present"]]
                fan_values = probe_sensor_values(ssh_client, fan_paths)
                fan_values_sampled = True
            if ssh["temp_paths"]:
                temp_values = probe_sensor_values(ssh_client, ssh["temp_paths"])
                temp_values_sampled = True
        probe_seconds = round(time.monotonic() - probe_started, 3)

        probe = {
            "host": host,
            "ipmi_ok": ipmi["ok"],
            "ipmi_mc_info": ipmi["mc_info"],
            "power_state": power_state,
            "power_raw": ipmi["power_raw"],
            "vbat_readable": ipmi["vbat_readable"],
            "vbat_reading": ipmi["vbat_reading"],
            "ssh_ok": ssh["ok"],
            "ssh_inventory_ok": ssh["inventory_ok"],
            "ssh_error": ssh["error"],
            "fans_present": ssh["fans_present"],
            "fan_values": fan_values,
            "fan_values_sampled": fan_values_sampled,
            "temp_paths": ssh["temp_paths"],
            "temp_values": temp_values,
            "temp_values_sampled": temp_values_sampled,
            "redfish_ok": redfish["ok"],
            "redfish_manager_ok": redfish["manager_ok"],
            "redfish_firmware_version": redfish["firmware_version"],
            "redfish_manager_power_state": redfish["manager_power_state"],
            "redfish_thermal_metrics_ok": redfish["thermal_metrics_ok"],
            "redfish_thermal_readings": redfish["thermal_readings"],
            "redfish_error": redfish["error"],
            "probe_seconds": probe_seconds,
            "features": {
                "power_state": power_state,
                "fans_present": ssh["fans_present"],
                "fan_values_valid": fan_values_valid(fan_values) if fan_values_sampled else None,
                "temp_sensor_count": len(ssh["temp_paths"]) + len(redfish["thermal_readings"]),
                "vbat_readable": ipmi["vbat_readable"],
            },
        }
        decisions = select_tests(probe)
        summary = summarize_decisions(decisions)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_root = ROOT / "results" / f"selected-run-{stamp}"
        out_root.mkdir(parents=True, exist_ok=True)

        print("\nBMC 狀態", flush=True)
        print(f"  IPMI: {'可達' if probe['ipmi_ok'] else '不可達'}", flush=True)
        print(f"  電源: {probe['power_state']}", flush=True)
        print(f"  VBAT: {probe['vbat_reading']}", flush=True)
        print(f"  SSH: {'可登入' if probe['ssh_ok'] else probe['ssh_error']}", flush=True)
        print(
            f"  Redfish: {'可達' if probe['redfish_ok'] else probe['redfish_error']}",
            flush=True,
        )
        print(
            f"  Manager: {'可讀' if probe['redfish_manager_ok'] else '不可讀'}"
            f"，FirmwareVersion={probe['redfish_firmware_version']}",
            flush=True,
        )
        print(f"  風扇物件: {probe['fans_present'] or '無'}", flush=True)
        print(
            f"  風扇讀值: {probe['fan_values'] or ('未取樣' if not fan_values_sampled else '無')}",
            flush=True,
        )
        print(f"  溫度物件: {probe['temp_paths'] or '無'}", flush=True)
        print(
            f"  Redfish 溫度讀值: {probe['redfish_thermal_readings'] or '無'}",
            flush=True,
        )
        print(f"  探測耗時: {probe_seconds} 秒", flush=True)

        print("\n選測結果", flush=True)
        labels = {"run": "執行", "skip": "略過", "abstain": "棄答"}
        for item in decisions:
            print(
                f"  [{labels[item['status']]}] {item['test']} — {item['reason']}",
                flush=True,
            )
        coverage = summary["coverage_percent"]
        coverage_text = "無法計算" if coverage is None else f"{coverage:.2f}%"
        print(
            f"  判定覆蓋率: {coverage_text} "
            f"（執行 {summary['run']}、略過 {summary['skip']}、棄答 {summary['abstain']}）",
            flush=True,
        )

        selected = [item for item in decisions if item["run"]]
        runs = []
        exit_code = 0
        if not selected:
            exit_code = 2
            print("\n沒有可執行的測試。", flush=True)
        else:
            grouped: dict[tuple[str, str], list[str]] = {}
            for item in selected:
                grouped.setdefault((item["origin"], item["suite"]), []).append(item["test"])
            for (origin, suite), tests in grouped.items():
                if origin == "local":
                    suite_path = ROOT / suite
                    cwd = ROOT
                else:
                    suite_path = robot_repo / suite
                    cwd = robot_repo
                suite_dir = out_root / Path(suite).stem
                rc = run_robot(suite_path, tests, suite_dir, robot_repo, cwd)
                runs.append(
                    {
                        "origin": origin,
                        "suite": suite,
                        "tests": tests,
                        "returncode": rc,
                    }
                )
                if rc != 0:
                    exit_code = 1

        report = {
            "generated_at": stamp,
            "probe": probe,
            "decisions": decisions,
            "selection_summary": summary,
            "runs": runs,
            "exit_code": exit_code,
        }
        report_path = out_root / "decision.json"
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"\n決策紀錄: {report_path}", flush=True)
        return exit_code
    finally:
        if ssh_client is not None:
            ssh_client.close()


if __name__ == "__main__":
    sys.exit(main())
