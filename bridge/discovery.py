"""Find a locally installed Codex executable without changing the user's account."""
import json
import os
from pathlib import Path
import shutil
import subprocess


def find_codex(explicit=None):
    if explicit is not None:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file() or path.suffix.lower() != ".exe":
            raise ValueError("找不到指定的 Codex 可执行文件。")
        return path
    command = shutil.which("codex.exe")
    if command:
        return Path(command).resolve()
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = (
        "[Console]::OutputEncoding = [Text.UTF8Encoding]::new(); "
        "$packages = @(Get-AppxPackage | Where-Object Name -in @('OpenAI.Codex','OpenAI.ChatGPT') "
        "| Sort-Object -Property @{Expression={$_.Name -eq 'OpenAI.Codex'};Descending=$true},"
        "@{Expression={$_.Version};Descending=$true}); "
        "ConvertTo-Json -Compress -InputObject @($packages.InstallLocation)"
    )
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, encoding="utf-8", errors="replace", timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode == 0 and result.stdout.strip():
        locations = json.loads(result.stdout)
        for location in filter(None, locations):
            for relative in ("app/resources/codex.exe", "resources/codex.exe", "codex.exe"):
                candidate = Path(location) / relative
                if candidate.is_file():
                    return candidate
    raise ValueError("请先安装并打开官方 Codex Windows 桌面应用，再运行安装器。")
