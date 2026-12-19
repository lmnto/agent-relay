#!/usr/bin/env python3
"""Secure local pairing: Man To types the one-time code at THIS terminal.

Usage (in a local terminal, never in chat/Telegram):
    python3 local\\pair_local.py

Prompts with hidden input, writes pairing_code into gitignored
local/config.json, restarts the daemon (which auto-pairs on startup and
clears the code), then reports paired/fresh or the exact failure.
The code is never printed, logged, or sent anywhere except the relay
pairing endpoint over HTTPS.
"""
import getpass, json, os, subprocess, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(HERE, "config.json")
WT = os.path.dirname(HERE)


def restart_daemon():
    ps = (
        "$kill=Get-CimInstance Win32_Process | Where-Object "
        "{$_.Name -in @('python.exe','python3.exe') -and "
        "$_.CommandLine -like '*daemon.py*config*'}; "
        "$kill | ForEach-Object {Stop-Process -Id $_.ProcessId -Force "
        "-ErrorAction SilentlyContinue}; Start-Sleep -Seconds 1; "
        "Start-Process -FilePath \"python3\" -ArgumentList "
        "@(\"local\\daemon.py\",\"--config\",\"local\\config.json\") "
        f"-WorkingDirectory \"{WT}\" -WindowStyle Hidden"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=60)


def main():
    code = getpass.getpass("Paste/type the one-time pairing code (hidden): ").strip()
    if not code:
        print("no code entered; nothing changed")
        return 1
    with open(CFG, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["pairing_code"] = code
    with open(CFG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=1)
    print("code saved to local config (gitignored); restarting daemon...")
    restart_daemon()
    time.sleep(8)
    with open(CFG, encoding="utf-8") as f:
        after = json.load(f)
    if after.get("pairing_code"):
        print("pairing did not complete (code still present, daemon kept it "
              "for retry). Check ~/.agent-relay/daemon.err.log")
        return 2
    print("paired: code accepted and cleared from config.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
