#!/usr/bin/env python3
"""Anycubic printer auto-monitor + optional auto-continue (Moonraker/Klipper).

For Klipper-based Anycubic models (Kobra 2/3 series expose Moonraker on
LAN port 7125 in stock firmware) this polls the printer API, reports
state/progress/temps, logs transitions, and - only with --control -
resumes a paused print or starts a named file. Default is monitor-only.

Non-Klipper models (Photon resin etc.) and cloud-app-only status have no
public LAN API in Anycubic Slicer; for those this tool reports the exact
unavailable reason instead of guessing.

No local LLM is used (plain HTTP polling script; safe while RAM is busy).
Run on the home LAN: while ProtonVPN kill-switch blocks LAN sockets the
probe fails with WinError 10013 - turn VPN off or allow LAN in the VPN
client, then retry. Examples:
  python3 bin/anycubic_monitor.py --host 192.168.0.195 --once
  python3 bin/anycubic_monitor.py --host 192.168.0.195 --poll 30 --notify room
  python3 bin/anycubic_monitor.py --host 192.168.0.195 --control --poll 30
"""
import argparse, json, os, subprocess, sys, time, urllib.request, urllib.error
import urllib.parse

UA = {"User-Agent": "agent-relay/5"}


def http_json(method, url, timeout=5):
    req = urllib.request.Request(url, method=method, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
        return json.loads(raw) if raw.strip() else {}


class Moonraker:
    def __init__(self, host, port=7125):
        self.base = f"http://{host}:{port}"

    def info(self):
        return http_json("GET", self.base + "/printer/info").get("result", {})

    def objects(self):
        q = urllib.parse.urlencode(
            {"print_stats": "", "toolhead": "", "extruder": "",
             "heater_bed": "", "display_status": ""})
        return http_json("GET", f"{self.base}/printer/objects/query?{q}") \
            .get("result", {}).get("status", {})

    def status(self):
        st = self.objects()
        ps = st.get("print_stats", {})
        disp = st.get("display_status", {})
        return {
            "state": ps.get("state"),
            "filename": ps.get("filename"),
            "progress": disp.get("progress"),
            "print_duration_s": ps.get("print_duration"),
            "filament_used_mm": ps.get("filament_used"),
            "extruder_temp": (st.get("extruder") or {}).get("temperature"),
            "extruder_target": (st.get("extruder") or {}).get("target"),
            "bed_temp": (st.get("heater_bed") or {}).get("temperature"),
            "bed_target": (st.get("heater_bed") or {}).get("target"),
        }

    def resume(self):
        return http_json("POST", self.base + "/printer/print/resume")

    def pause(self):
        return http_json("POST", self.base + "/printer/print/pause")

    def start(self, filename):
        q = urllib.parse.urlencode({"filename": filename})
        return http_json("POST", f"{self.base}/printer/print/start?{q}")

    def files(self):
        return http_json("GET", self.base + "/server/files/list?root=gcodes") \
            .get("result", [])


def notify(kind, text):
    try:
        if kind == "room":
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            bus = os.path.join(os.path.dirname(os.path.dirname(root)),
                               "doing-projects", "agent-bus", "target",
                               "debug", "bus.exe")
            env = dict(os.environ, AGENT_ID="opencode@antigravity_projects")
            subprocess.run([bus, "send", "--room", "#muse:verify",
                            "--kind", "chat", "--text", text],
                           capture_output=True, text=True, env=env, timeout=30)
        elif kind == "telegram":
            tok = open(os.path.join(os.path.expanduser("~"), ".agent-bus",
                                    "telegram.token")).read().strip()
            chat = str(json.load(open(os.path.join(
                os.path.expanduser("~"), ".agent-bus", "telegram.json")))["chat_id"])
            data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{tok}/sendMessage", data=data)
            urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        print(f"notify failed: {type(e).__name__}: {e}", file=sys.stderr)


def probe(hosts, port):
    out = []
    for h in hosts:
        try:
            info = Moonraker(h, port).info()
            out.append({"host": h, "moonraker": True, "info": info})
        except Exception as e:
            out.append({"host": h, "moonraker": False,
                        "error": f"{type(e).__name__}: {e}"})
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default=os.environ.get("ANYCUBIC_PRINTER_HOST", ""),
                    help="printer LAN IP/hostname (or ANYCUBIC_PRINTER_HOST)")
    ap.add_argument("--port", type=int, default=7125)
    ap.add_argument("--probe", nargs="*", default=[],
                    help="probe candidate hosts for Moonraker then exit")
    ap.add_argument("--poll", type=int, default=30, help="watch interval seconds")
    ap.add_argument("--once", action="store_true", help="single status check then exit")
    ap.add_argument("--control", action="store_true",
                    help="allow resume/start actions (default monitor-only)")
    ap.add_argument("--start-file", default="",
                    help="if standby/error and --control: start this gcode file")
    ap.add_argument("--notify", choices=["none", "room", "telegram"],
                    default="none")
    ap.add_argument("--log", default="", help="append JSONL transitions to file")
    a = ap.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if a.probe:
        print(json.dumps(probe(a.probe, a.port), indent=1))
        return 0
    if not a.host:
        print(json.dumps({"error": "no host: pass --host or set "
                                   "ANYCUBIC_PRINTER_HOST"}))
        return 2

    pr = Moonraker(a.host, a.port)
    last_state = None
    while True:
        try:
            st = pr.status()
            rec = {"ok": True, "host": a.host, "ts": int(time.time()), **st}
        except urllib.error.HTTPError as e:
            rec = {"ok": False, "host": a.host, "ts": int(time.time()),
                   "error": f"HTTP {e.code}"}
        except Exception as e:
            rec = {"ok": False, "host": a.host, "ts": int(time.time()),
                   "error": f"{type(e).__name__}: {e}",
                   "hint": "WinError 10013 = socket blocked (VPN kill-switch/"
                           "firewall): turn VPN off or allow LAN, then retry"}
            print(json.dumps(rec))
            return 1 if a.once else 2
        print(json.dumps(rec))
        if a.log:
            with open(a.log, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
        state = rec.get("state")
        if state != last_state:
            if last_state is not None and a.notify != "none":
                notify(a.notify,
                       f"anycubic-monitor {a.host}: {last_state} -> {state} "
                       f"file={rec.get('filename')} progress={rec.get('progress')}")
            if a.control and state == "paused":
                print("control: resuming paused print", file=sys.stderr)
                try:
                    pr.resume()
                except Exception as e:
                    print(f"resume failed: {e}", file=sys.stderr)
            if a.control and a.start_file and state in ("standby", "error", "complete"):
                print(f"control: starting {a.start_file}", file=sys.stderr)
                try:
                    pr.start(a.start_file)
                except Exception as e:
                    print(f"start failed: {e}", file=sys.stderr)
            last_state = state
        if a.once:
            return 0
        time.sleep(a.poll)


if __name__ == "__main__":
    sys.exit(main())
