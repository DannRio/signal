"""Explicit current-user Windows Task Scheduler setup; never installs on import."""
from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"


def current_windows_user() -> str:
    username = os.environ.get("USERNAME") or getpass.getuser()
    domain = os.environ.get("USERDOMAIN")
    return f"{domain}\\{username}" if domain else username


def build_task_xml(project_root: str | Path, *, monitor_args: tuple[str, ...] = (),
                   database: str | Path | None = None, user: str | None = None) -> str:
    """Run the project's Python at the current user's interactive logon.

    No PowerShell, password storage, elevation, security changes, or background
    execution as another account. The computer must be awake and the user logged
    in; a console CLI can still stop the monitor through its persisted control.
    """
    root_path = Path(project_root).resolve()
    python_path = root_path / ".venv" / "Scripts" / "python.exe"
    db_path = Path(database) if database is not None else root_path / "data" / "signal_machine.db"
    if not db_path.is_absolute():
        db_path = root_path / db_path
    identity = user or current_windows_user()
    if not identity.strip() or any(character in identity for character in "\r\n\x00"):
        raise ValueError("Task user must identify the current Windows user.")
    args = ("-m", "signal_bot.machine_cli", "--db", str(db_path.resolve()), "monitor", *monitor_args)
    if any(not isinstance(value, str) or "\x00" in value for value in args):
        raise ValueError("Task arguments must be strings without NUL characters.")
    ET.register_namespace("", TASK_NAMESPACE)
    task = ET.Element(f"{{{TASK_NAMESPACE}}}Task", version="1.2")

    def child(parent: ET.Element, name: str, value: Any = None, **attributes: str) -> ET.Element:
        node = ET.SubElement(parent, name, attributes)
        if value is not None:
            node.text = str(value)
        return node

    registration = child(task, "RegistrationInfo")
    child(registration, "Description", "Signal Bot public-market monitor. Current user; no exchange orders.")
    triggers = child(task, "Triggers")
    trigger = child(triggers, "LogonTrigger")
    child(trigger, "Enabled", "true")
    child(trigger, "UserId", identity)
    principals = child(task, "Principals")
    principal = child(principals, "Principal", id="CurrentUser")
    child(principal, "UserId", identity)
    child(principal, "LogonType", "InteractiveToken")
    child(principal, "RunLevel", "LeastPrivilege")
    settings = child(task, "Settings")
    for name, value in (("MultipleInstancesPolicy", "IgnoreNew"), ("DisallowStartIfOnBatteries", "false"),
                        ("StopIfGoingOnBatteries", "false"), ("AllowHardTerminate", "false"),
                        ("StartWhenAvailable", "true"), ("RunOnlyIfNetworkAvailable", "true"),
                        ("AllowStartOnDemand", "true"), ("Enabled", "true"), ("Hidden", "false"),
                        ("WakeToRun", "false"), ("ExecutionTimeLimit", "PT0S")):
        child(settings, name, value)
    restart = child(settings, "RestartOnFailure")
    child(restart, "Interval", "PT1M")
    child(restart, "Count", "3")
    actions = child(task, "Actions", Context="CurrentUser")
    execute = child(actions, "Exec")
    child(execute, "Command", str(python_path))
    child(execute, "Arguments", subprocess.list2cmdline(list(args)))
    child(execute, "WorkingDirectory", str(root_path))
    return '<?xml version="1.0" encoding="UTF-16"?>\n' + ET.tostring(task, encoding="unicode")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage the current-user Signal Bot logon task without PowerShell.")
    parser.add_argument("action", choices=("install", "uninstall", "status", "export"))
    parser.add_argument("--task-name", default="SignalBotMonitor")
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--db", default=None)
    parser.add_argument("--output", type=Path, default=None, help="XML destination for export.")
    args, monitor_args = parser.parse_known_args(argv)
    if monitor_args[:1] == ["--"]:
        monitor_args = monitor_args[1:]
    if not args.task_name.strip() or any(character in args.task_name for character in '\r\n\x00"'):
        parser.error("task-name must be a nonempty task name without quotes or control characters.")
    root_path = args.project_root.resolve()
    if args.action == "export":
        if args.output is None:
            parser.error("export requires --output.")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(build_task_xml(root_path, monitor_args=tuple(monitor_args), database=args.db), encoding="utf-16")
        print(f"Task XML written to {args.output}. No task has been installed.")
        return 0
    if os.name != "nt":
        parser.error("Task installation, removal and status require Windows. Use export to review the XML elsewhere.")
    if args.action == "install":
        python_path = root_path / ".venv" / "Scripts" / "python.exe"
        if not python_path.is_file():
            parser.error(f"Project virtual-environment Python is missing: {python_path}")
        descriptor, filename = tempfile.mkstemp(suffix=".xml", prefix="signal-monitor-")
        os.close(descriptor)
        try:
            Path(filename).write_text(build_task_xml(root_path, monitor_args=tuple(monitor_args), database=args.db), encoding="utf-16")
            result = subprocess.run(["schtasks.exe", "/Create", "/TN", args.task_name, "/XML", filename, "/F"], check=False)
        finally:
            Path(filename).unlink(missing_ok=True)
        if result.returncode == 0:
            print("Installed the current-user logon task. It starts at next sign-in; use Task Scheduler to run it now.")
        return result.returncode
    command = ["schtasks.exe", "/Delete", "/TN", args.task_name, "/F"] if args.action == "uninstall" else ["schtasks.exe", "/Query", "/TN", args.task_name, "/V", "/FO", "LIST"]
    result = subprocess.run(command, check=False)
    if args.action == "uninstall" and result.returncode == 0:
        print("Removed the logon task. An already running monitor can be stopped with monitor-stop.")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
