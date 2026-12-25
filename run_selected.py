#!/usr/bin/env python3
"""Probe the BMC, apply selection rules, then run only the chosen Robot tests."""

from __future__ import annotations

import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from base64 import b64encode
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FAN_NAMES = ("fan0", "fan1", "fan2")
FAN_PATH_ROOT = "/xyz/openbmc_project/sensors/fan_tach"
MAPPER = (
    "xyz.openbmc_project.ObjectMapper "
    "/xyz/openbmc_project/object_mapper "
    "xyz.openbmc_project.ObjectMapper"
)
VBAT_TEST = "Romulus VBAT Is Readable Via IPMI"
FAN_PRESENT_TEST = "Fan Tach Sensors Are Present On D-Bus"
FAN_READING_TEST = "Fan Tach Sensor Reading Is Valid"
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


def probe_ssh(host: str, password: str) -> dict:
    status = {
        "ok": False,
        "fans_present": [],
        "fan_values": {},
        "error": "",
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
        list_cmd = (
            "busctl --timeout=15 call "
            f"{MAPPER} GetSubTreePaths sias {FAN_PATH_ROOT} 0 1 "
            "xyz.openbmc_project.Sensor.Value"
        )
        rc, out, err = ssh_exec(client, list_cmd)
        if rc != 0:
            status["error"] = err or out or f"busctl rc={rc}"
            return status
        present = [
            fan
            for fan in FAN_NAMES
            if f'"{FAN_PATH_ROOT}/{fan}"' in out
        ]
        status["fans_present"] = present
        for fan in present:
            path = f"{FAN_PATH_ROOT}/{fan}"
            svc_rc, svc_out, _ = ssh_exec(
                client,
                "busctl --timeout=15 call "
                f"{MAPPER} GetObject sas {path} 0",
            )
            if svc_rc != 0:
                status["fan_values"][fan] = None
                continue
            match = re.search(r'a\{sas\} \d+ "([^"]+)"', svc_out)
            if not match:
                status["fan_values"][fan] = None
                continue
            service = match.group(1)
            val_rc, val_out, _ = ssh_exec(
                client,
                "busctl --timeout=15 get-property "
                f"{service} {path} xyz.openbmc_project.Sensor.Value Value",
            )
            if val_rc != 0:
                status["fan_values"][fan] = None
                continue
            parts = val_out.split()
            try:
                status["fan_values"][fan] = float(parts[1])
            except (IndexError, ValueError):
                status["fan_values"][fan] = None
        return status
    except Exception as exc:  # noqa: BLE001 - probe must not crash the runner
        status["error"] = str(exc)
        return status
    finally:
        client.close()


def ssh_exec(client, command: str) -> tuple[int, str, str]:
    _, stdout, stderr = client.exec_command(command, timeout=20)
    out = stdout.read().decode("utf-8", "replace").strip()
    err = stderr.read().decode("utf-8", "replace").strip()
    rc = stdout.channel.recv_exit_status()
    return rc, out, err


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
    return status


def decision(suite: str, test: str, run: bool, reason: str, origin: str) -> dict:
    return {
        "suite": suite,
        "test": test,
        "run": run,
        "reason": reason,
        "origin": origin,
    }


def select_tests(probe: dict) -> list[dict]:
    decisions = []

    decisions.append(
        decision(
            SETUP_SUITE,
            "Test Redfish Setup",
            probe["redfish_ok"],
            "Redfish /redfish/v1 可達" if probe["redfish_ok"] else "Redfish 不可達，略過 Redfish 就緒檢查",
            "upstream",
        )
    )
    decisions.append(
        decision(
            SETUP_SUITE,
            "Test SSH Setup",
            probe["ssh_ok"],
            "SSH 可登入 BMC" if probe["ssh_ok"] else "SSH 無法登入 BMC，略過 SSH 就緒檢查",
            "upstream",
        )
    )
    decisions.append(
        decision(
            SETUP_SUITE,
            "Test IPMI Setup",
            probe["ipmi_ok"],
            "IPMI 可達" if probe["ipmi_ok"] else "IPMI 不可達，略過 IPMI 就緒檢查",
            "upstream",
        )
    )
    decisions.append(
        decision(
            DEVICE_ID_SUITE,
            "Get Device ID Via IPMI",
            probe["ipmi_ok"],
            "IPMI 可達，讀取 Device ID" if probe["ipmi_ok"] else "IPMI 不可達，略過 Device ID",
            "upstream",
        )
    )
    decisions.append(
        decision(
            CIPHER_SUITE,
            "Verify Supported Ciphers",
            probe["ipmi_ok"],
            "IPMI 可達，檢查支援的 cipher" if probe["ipmi_ok"] else "IPMI 不可達，略過 cipher 檢查",
            "upstream",
        )
    )
    decisions.append(
        decision(
            MANAGER_SUITE,
            "Verify Redfish BMC Manager Properties",
            probe["redfish_manager_ok"],
            "Redfish Managers/bmc 可讀" if probe["redfish_manager_ok"] else "Redfish Manager 不可讀，略過屬性檢查",
            "upstream",
        )
    )
    firmware_ready = bool(probe["redfish_firmware_version"])
    decisions.append(
        decision(
            MANAGER_SUITE,
            "Verify Redfish BMC Firmware Version",
            firmware_ready,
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
            vbat_run,
            "IPMI 可讀到 vbat sensor" if vbat_run else "IPMI 無法讀取 vbat，略過 VBAT suite",
            "local",
        )
    )
    decisions.append(
        decision(
            "romulus_fan.robot",
            FAN_PRESENT_TEST,
            probe["ssh_ok"],
            "SSH 可登入 BMC，檢查風扇物件是否存在" if probe["ssh_ok"] else "SSH 無法登入 BMC，略過風扇存在檢查",
            "local",
        )
    )

    if not probe["ssh_ok"]:
        reading_run = False
        reading_reason = "SSH 無法登入 BMC，略過風扇讀值檢查"
    elif probe["power_state"] != "on":
        reading_run = False
        reading_reason = (
            f"機箱電源為 {probe['power_state']}，風扇轉速讀值不列入本次執行"
        )
    elif set(probe["fans_present"]) != set(FAN_NAMES):
        reading_run = False
        reading_reason = "D-Bus 上風扇物件不完整，先只跑存在檢查"
    else:
        reading_run = True
        reading_reason = "電源為 on 且 fan0–fan2 都在，檢查轉速讀值"
    decisions.append(
        decision(
            "romulus_fan.robot",
            FAN_READING_TEST,
            reading_run,
            reading_reason,
            "local",
        )
    )
    return decisions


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
    mc_rc, mc_out = run_ipmi(host, password, "mc", "info")
    power_rc, power_out = run_ipmi(host, password, "power", "status")
    vbat_rc, vbat_out = run_ipmi(host, password, "sensor", "get", "vbat")
    ssh = probe_ssh(host, password)
    redfish = probe_redfish(host, password)

    probe = {
        "host": host,
        "ipmi_ok": mc_rc == 0,
        "ipmi_mc_info": mc_out.splitlines()[:3],
        "power_state": parse_power_state(power_out) if power_rc == 0 else "unknown",
        "power_raw": power_out,
        "vbat_readable": vbat_rc == 0 and parse_vbat_reading(vbat_out) is not None,
        "vbat_reading": parse_vbat_reading(vbat_out) if vbat_rc == 0 else None,
        "ssh_ok": ssh["ok"],
        "ssh_error": ssh["error"],
        "fans_present": ssh["fans_present"],
        "fan_values": ssh["fan_values"],
        "redfish_ok": redfish["ok"],
        "redfish_manager_ok": redfish["manager_ok"],
        "redfish_firmware_version": redfish["firmware_version"],
        "redfish_manager_power_state": redfish["manager_power_state"],
        "redfish_error": redfish["error"],
    }
    decisions = select_tests(probe)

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
    print(f"  風扇讀值: {probe['fan_values'] or '無'}", flush=True)

    print("\n選測結果", flush=True)
    for item in decisions:
        action = "執行" if item["run"] else "略過"
        print(f"  [{action}] {item['test']} — {item['reason']}", flush=True)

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


if __name__ == "__main__":
    sys.exit(main())
