"""#159572 real-runner proof driver (temporary; never merges).

The hosted runner logs on as the built-in Administrator (RID 500) with Admin Approval Mode OFF, so
the Task Scheduler hands every task the full token. Leg A is that machine as shipped. Legs B/C then
restart the desktop shell under a UAC filtered-shape token (what FilterAdministratorToken=1 gives
the reporter's explorer.exe) and start the gateway the two elevated ways: the real logon task
(schtasks /Run) and `hermes gateway start` from this elevated session. A filtered client then runs
the Desktop's discovery against it.
"""
import ctypes, json, os, subprocess, sys, time, winreg
from ctypes import wintypes
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
SIDE = sys.argv[1]
HOME = Path(os.environ["HERMES_HOME"])
OUT = Path(os.environ["RUNNER_TEMP"]) / "proof159572"
OUT.mkdir(parents=True, exist_ok=True)
PY = sys.executable
ENV = {**os.environ, "PYTHONPATH": str(REPO), "HERMES_HOME": str(HOME)}

from hermes_dir_acl import process_elevation  # noqa: E402
from tests.e2e.core.windows_update._tokens import StandardUserProcess, hand_to_user  # noqa: E402

CLIENT = r'''
import json, sys
from pathlib import Path
from hermes_dir_acl import process_is_elevated
from hermes_cli.gateway_runtime import discover_gateway_endpoint
found = discover_gateway_endpoint(Path(sys.argv[1]), timeout=15)
print("CLIENT " + json.dumps({"client_elevated": process_is_elevated(), "state": found.state,
      "reason_code": found.reason_code, "detail": (found.detail or "")[:300]}))
'''
(OUT / "client.py").write_text(CLIENT, encoding="utf-8")


def log(msg):
    print(msg, flush=True)


def run(argv, timeout=180, **kw):
    p = subprocess.run(argv, env=ENV, capture_output=True, timeout=timeout, cwd=str(REPO), **kw)
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


def shell():
    u = ctypes.WinDLL("user32")
    u.GetShellWindow.restype = wintypes.HWND
    hw = u.GetShellWindow()
    pid = wintypes.DWORD()
    if hw:
        u.GetWindowThreadProcessId(hw, ctypes.byref(pid))
    return {"pid": pid.value, "elevated": process_elevation(pid.value) if pid.value else None}


def gw_pid():
    try:
        data = json.loads((HOME / "gateway.pid").read_text(encoding="utf-8"))
        pid = int(data["pid"] if isinstance(data, dict) else data)
    except Exception:
        return None
    import psutil
    return pid if psutil.pid_exists(pid) else None


def proc_facts(pid):
    import psutil
    try:
        p = psutil.Process(pid)
        parent = p.parent()
        return {"pid": pid, "elevated": process_elevation(pid), "parent": parent.name() if parent else None,
                "parent_pid": parent.pid if parent else None}
    except Exception as exc:
        return {"pid": pid, "error": repr(exc)}


def wait_gateway(timeout=240):
    end = time.time() + timeout
    while time.time() < end:
        pid = gw_pid()
        if pid:
            time.sleep(8)  # let it finish booting the control pipe
            if gw_pid() == pid:
                return pid
        time.sleep(2)
    return None


def client(filtered):
    logf = OUT / f"client-{time.time_ns()}.log"
    argv = [PY, str(OUT / "client.py"), str(HOME)]
    if filtered:
        proc = StandardUserProcess(argv, cwd=REPO, env=ENV, log=logf)
        proc.wait(120)
        text = logf.read_text(encoding="utf-8", errors="replace")
    else:
        _, text = run(argv, timeout=120)
    line = next((ln for ln in text.splitlines() if ln.startswith("CLIENT ")), None)
    return json.loads(line[7:]) if line else {"error": text[-600:]}


def stop_gateway():
    rc, text = run([PY, "-m", "hermes_cli.main", "gateway", "stop"], timeout=180)
    pid = gw_pid()
    if pid:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    for _ in range(30):
        if not gw_pid():
            break
        time.sleep(1)
    time.sleep(3)
    return rc


def diag_tail():
    p = HOME / "logs" / "gateway-exit-diag.log"
    if not p.exists():
        return []
    return [ln for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()
            if "elevated_start" in ln][-3:]


def leg(name, start):
    log(f"=== leg {name}")
    out = {"side": SIDE, "leg": name, "shell": shell()}
    out["start"] = start()
    out["shell_after_start"] = shell()
    pid = wait_gateway()
    out["gateway"] = proc_facts(pid) if pid else None
    out["filtered_client"] = client(True)
    out["elevated_client"] = client(False)
    out["diag"] = diag_tail()
    out["stop_rc"] = stop_gateway()
    log("RESULT " + json.dumps(out))


def _wait_shell(expect_pid=None, seconds=30):
    for _ in range(seconds):
        s = shell()
        if s["pid"] and (expect_pid is None or s["pid"] == expect_pid):
            return s
        time.sleep(1)
    return shell()


def restart_shell_filtered():
    """The desktop shell under the UAC filtered-shape token. explorer.exe first; when it does not stay
    up (observed: it exits within seconds on the hosted runner), a minimal SetShellWindow shell."""
    key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon", 0,
                         winreg.KEY_SET_VALUE)
    winreg.SetValueEx(key, "AutoRestartShell", 0, winreg.REG_DWORD, 0)
    subprocess.run(["taskkill", "/F", "/IM", "explorer.exe"], capture_output=True)
    time.sleep(3)
    explorer = StandardUserProcess([r"C:\Windows\explorer.exe"], cwd=Path(r"C:\Windows"), env=dict(os.environ),
                                   log=OUT / "explorer.log")
    first = _wait_shell(explorer.pid)
    time.sleep(30)
    if explorer.poll() is None and shell()["pid"] == explorer.pid:
        return {"kind": "explorer.exe", **shell()}
    subprocess.run(["taskkill", "/F", "/IM", "explorer.exe"], capture_output=True)
    fake = StandardUserProcess([PY, str(REPO / "proof159572" / "fake_shell.py")], cwd=REPO, env=ENV,
                               log=OUT / "fake_shell.log")
    globals()["_FAKE"] = fake
    s = _wait_shell(fake.pid)
    time.sleep(5)
    return {"kind": "fake SetShellWindow shell", "explorer_first": first, "explorer_exit": explorer.poll(),
            "fake_log": (OUT / "fake_shell.log").read_text(encoding="utf-8", errors="replace").strip(), **s}


def main():
    regs = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System")
    def reg(n):
        try:
            return winreg.QueryValueEx(regs, n)[0]
        except OSError:
            return "absent"
    log("MACHINE " + json.dumps({n: reg(n) for n in ("EnableLUA", "FilterAdministratorToken")} |
                                {"user": subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True)
                                 .stdout.decode("mbcs", "replace").strip(), "driver_elevated": process_elevation()}))
    hand_to_user(HOME)  # the user's own home, as on a real machine (the filtered client reads it)
    log(str(run([PY, "-m", "hermes_cli.main", "config", "set", "gateway.respawn_storm.max_starts", "0"])))
    rc, text = run([PY, "-c", "from hermes_cli import gateway_windows as g; g.install(start_now=False, "
                    "start_on_login=True); print('TASK', g.get_task_name())"])
    log(f"install rc={rc}\n{text[-1500:]}")
    task = next(ln.split(" ", 1)[1].strip() for ln in text.splitlines() if ln.startswith("TASK "))
    from hermes_cli.gateway_windows import _decode_schtasks_output
    xml = _decode_schtasks_output(subprocess.run(["schtasks", "/Query", "/TN", task, "/XML"], capture_output=True).stdout)
    log("PRINCIPAL " + xml[xml.find("<Principals>"):xml.find("</Principals>")].replace("\r\n", " "))
    logon_task = lambda: run(["schtasks", "/Run", "/TN", task])[0]  # noqa: E731
    leg("A_logon_task_shell_elevated", logon_task)
    log("SHELL " + json.dumps(restart_shell_filtered()))
    leg("B_logon_task_shell_filtered", logon_task)
    leg("C_gateway_start_from_admin_prompt", lambda: run([PY, "-m", "hermes_cli.main", "gateway", "start"])[0])
    run(["schtasks", "/Delete", "/F", "/TN", task])


main()
