"""Static guardrails for the two resident-host scheduled-task registrars.

These tests only read the PowerShell registrar sources as text/AST-like slices.
They never call schtasks or register an OS task.  They assert that BOTH the
ScheduledTasks-module branch and the schtasks fallback branch of BOTH scripts
carry an unbounded-by-default execution limit and a real failure-restart
setting.  The fallback must use a task XML because schtasks.exe has no native
switch for either setting.
"""

from __future__ import annotations

from pathlib import Path
import re
import xml.etree.ElementTree as ET

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = {
    "supervisor": REPO_ROOT / "scripts" / "register-supervisor-task.ps1",
    "core_host": REPO_ROOT / "scripts" / "register-core-host-task.ps1",
}


def _text(name: str) -> str:
    return SCRIPTS[name].read_text(encoding="utf-8")


def _matching_brace(text: str, open_idx: int) -> int:
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    raise AssertionError("unbalanced braces in PowerShell source")


def _branches(text: str) -> tuple[str, str]:
    """Return (module_branch_body, fallback_branch_body)."""
    start = text.index("if ($scheduledTasks)")
    module_open = text.index("{", start)
    module_close = _matching_brace(text, module_open)
    module = text[module_open + 1 : module_close]
    else_kw = text.index("else", module_close)
    fallback_open = text.index("{", else_kw)
    fallback_close = _matching_brace(text, fallback_open)
    fallback = text[fallback_open + 1 : fallback_close]
    return module, fallback


def _heredoc(text: str) -> str:
    """Extract the PowerShell @\" ... \"@ task-XML here-string from a branch."""
    match = re.search(r'@"\s*\r?\n(.*?)\r?\n"@', text, re.DOTALL)
    assert match, "task XML here-string not found"
    return match.group(1)


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_registrar_has_both_branches(name):
    text = _text(name)
    module, fallback = _branches(text)
    assert "Register-ScheduledTask" in module
    assert "schtasks.exe" in fallback


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_execution_limit_is_configurable_and_never_defaults_to_23h(name):
    text = _text(name)
    module, fallback = _branches(text)
    # Default is unbounded; no hard-coded 23h truncation anywhere in either branch.
    assert "[int]$ExecutionTimeLimitHours = 0" in text
    assert "'PT0S'" in text
    assert "PT23H" not in text
    assert "-Hours 23" not in module and "-Hours 23" not in fallback
    # Both branches reference the same computed, configurable limit.
    assert "-ExecutionTimeLimit $executionLimit" in module
    assert "<ExecutionTimeLimit>$executionLimitXml</ExecutionTimeLimit>" in fallback


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_module_branch_has_failure_restart(name):
    module, _ = _branches(_text(name))
    assert "-RestartCount 3" in module
    assert "-RestartInterval (New-TimeSpan -Minutes 1)" in module


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_fallback_uses_task_xml_with_restart_on_failure(name):
    _, fallback = _branches(_text(name))
    # schtasks.exe cannot express these settings on the command line.
    assert "schtasks.exe /Create" in fallback
    assert "/XML $xmlPath" in fallback
    assert "no command-line switch for ExecutionTimeLimit" in fallback
    assert "<RestartOnFailure>" in fallback
    assert "<Interval>PT1M</Interval>" in fallback
    assert "<Count>3</Count>" in fallback


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_fallback_preserves_runlevel_semantics(name):
    _, fallback = _branches(_text(name))
    assert "<RunLevel>" in fallback
    assert "/RL" in fallback  # XML RunLevel is documented as the /RL equivalent


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_fallback_xml_template_is_well_formed(name):
    _, fallback = _branches(_text(name))
    xml = _heredoc(fallback)
    # Substitute interpolations with sample values; drop the UTF-16 declaration
    # so ElementTree can parse the Python str as UTF-8 bytes.
    samples = {
        "$mode": "dispatch",
        "$userId": "EXAMPLE\\user",
        "$cmd": "C:\\repo\\scripts\\run.cmd",
        "$arguments": "-CoordRoot &quot;C:\\repo\\coord&quot;",
        "$workDir": "C:\\repo",
        "$triggerXml": "<LogonTrigger><Enabled>true</Enabled></LogonTrigger>",
        "$principalXml": "<UserId>EXAMPLE\\user</UserId>",
        "$batteryXml": "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>",
        "$executionLimitXml": "PT0S",
    }
    for placeholder, value in samples.items():
        xml = xml.replace(placeholder, value)
    xml = xml.replace('encoding="UTF-16"', 'encoding="UTF-8"')
    root = ET.fromstring(xml.encode("utf-8"))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.find("t:Settings/t:ExecutionTimeLimit", ns).text == "PT0S"
    assert root.find("t:Settings/t:RestartOnFailure/t:Count", ns).text == "3"
