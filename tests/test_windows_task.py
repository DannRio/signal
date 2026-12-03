from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from signal_bot.windows_task import TASK_NAMESPACE, build_task_xml, main


def test_task_runs_direct_project_python_at_current_user_logon(tmp_path):
    root = tmp_path / "Signal Bot & Research"
    text = build_task_xml(root, user=r"DESKTOP\Danny", monitor_args=("--paper", "--symbols", "BTC/USDT:USDT"))
    task = ET.fromstring(text)
    ns = {"t": TASK_NAMESPACE}
    assert task.findtext("t:Principals/t:Principal/t:UserId", namespaces=ns) == r"DESKTOP\Danny"
    assert task.findtext("t:Principals/t:Principal/t:LogonType", namespaces=ns) == "InteractiveToken"
    assert task.findtext("t:Principals/t:Principal/t:RunLevel", namespaces=ns) == "LeastPrivilege"
    assert task.findtext("t:Actions/t:Exec/t:Command", namespaces=ns) == str(root / ".venv" / "Scripts" / "python.exe")
    args = task.findtext("t:Actions/t:Exec/t:Arguments", namespaces=ns)
    assert "-m signal_bot.machine_cli --db" in args
    assert "monitor --paper --symbols BTC/USDT:USDT" in args
    assert task.findtext("t:Settings/t:MultipleInstancesPolicy", namespaces=ns) == "IgnoreNew"
    assert task.findtext("t:Settings/t:ExecutionTimeLimit", namespaces=ns) == "PT0S"
    assert task.findtext("t:Settings/t:RestartOnFailure/t:Count", namespaces=ns) == "3"
    assert "powershell" not in text.lower()


def test_export_is_reviewable_without_installing_or_changing_security(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Export must not invoke Task Scheduler")

    monkeypatch.setattr("signal_bot.windows_task.subprocess.run", forbidden)
    output = tmp_path / "monitor.xml"
    assert main(["export", "--project-root", str(tmp_path), "--output", str(output), "--", "--paper"]) == 0
    text = output.read_text(encoding="utf-16")
    assert "monitor --paper" in text
    assert "<RunLevel>LeastPrivilege</RunLevel>" in text


def test_invalid_identity_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="current Windows user"):
        build_task_xml(tmp_path, user="Danny\nOther")
