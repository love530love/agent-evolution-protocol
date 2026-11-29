from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]


def test_deploy_once_uses_only_capability_runtime_contract_parameters():
    """A fresh deploy must not pass an undeclared -Install switch downstream."""
    deploy = (ROOT / "scripts" / "deploy-once.ps1").read_text(encoding="utf-8")
    runtime = (ROOT / "scripts" / "install-capability-runtime.ps1").read_text(
        encoding="utf-8"
    )

    invocation = next(
        line.strip()
        for line in deploy.splitlines()
        if "install-capability-runtime.ps1')" in line
        and line.lstrip().startswith("& ")
    )

    assert "-Install" not in invocation
    assert "-Python $boot" in invocation
    assert "-EnvironmentPath $target" in invocation
    assert "-Confirm:$false" in invocation
    assert "[CmdletBinding(SupportsShouldProcess)]" in runtime
    assert not re.search(r"^\s*\[switch\]\$Install(?:\s|,|$)", runtime, re.MULTILINE)


def test_fresh_machine_guide_matches_capability_runtime_interface():
    guide = (ROOT / "docs" / "DEPLOY_FRESH_MACHINE.zh-CN.md").read_text(
        encoding="utf-8"
    )

    assert ".\\scripts\\install-capability-runtime.ps1 -Install" not in guide
    assert (
        ".\\scripts\\install-capability-runtime.ps1 -Python python.exe "
        "-EnvironmentPath .\\.tools\\agent-runtime -Confirm:$false"
    ) in guide
