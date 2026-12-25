"""Operator terminals: open a configured command in a new desktop terminal window.

For steps a human must attend, such as a guarded game host that asks for confirmation.
The operator still answers every prompt in that window. Safeguards:
- refused inside provider runs (HANDOFF_PROVIDER set), so agents cannot open terminals;
- refused while .handoff/config.json differs from HEAD, so an uncommitted edit cannot
  change the command that runs outside any sandbox;
- never relaunched while its readiness check passes, or while an earlier launch is still
  inside its timeout window (the operator may still be answering prompts).
"""
import os
import shutil
import subprocess
import time

from . import store

LAUNCHERS = (
    ("konsole", ["konsole", "-e", "bash", "-lc", "{cmd}"]),
    ("gnome-terminal", ["gnome-terminal", "--", "bash", "-lc", "{cmd}"]),
    ("xterm", ["xterm", "-e", "bash", "-lc", "{cmd}"]),
)


class TerminalError(Exception):
    pass


def guard():
    if os.environ.get("HANDOFF_PROVIDER"):
        raise TerminalError("operator terminals cannot be opened from inside a provider run")


def config_committed(repo):
    rel = os.path.join(".handoff", "config.json")
    tracked = subprocess.run(["git", "-C", repo, "ls-files", "--error-unmatch", rel],
                             capture_output=True).returncode == 0
    clean = subprocess.run(["git", "-C", repo, "diff", "--quiet", "HEAD", "--", rel]).returncode == 0
    return tracked and clean


def spec_for(cfg, name):
    spec = (cfg.get("terminals") or {}).get(name)
    if not spec or not spec.get("command"):
        raise TerminalError(f"no terminal {name!r} in .handoff/config.json terminals")
    return spec


def is_ready(repo, spec):
    if not spec.get("ready"):
        return False
    try:
        return subprocess.run(spec["ready"], shell=True, cwd=repo, capture_output=True, timeout=30).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def launcher_argv(cfg, name, command):
    wrapped = (f"{command}; status=$?; echo; echo \"[handoff] terminal '{name}' exited with status $status. "
               f"Press Enter to close.\"; read -r _")
    template = cfg.get("terminal_launcher")
    if not template:
        for binary, tmpl in LAUNCHERS:
            if shutil.which(binary):
                template = tmpl
                break
    if not template:
        raise TerminalError("no terminal emulator found (konsole, gnome-terminal, xterm); set terminal_launcher")
    return [part.replace("{cmd}", wrapped) for part in template]


def ensure(cfg, paths, name, *, log, out, sleep=time.sleep, clock=time.time, force=False, wait=True):
    """Make sure terminal `name` is open and ready. Returns (ok, detail)."""
    guard()
    spec = spec_for(cfg, name)
    if not config_committed(paths.repo):
        raise TerminalError(".handoff/config.json is untracked or has uncommitted changes; review and commit it "
                            "before opening operator terminals")
    if is_ready(paths.repo, spec):
        return True, "already ready"
    marker_path = os.path.join(paths.run, "terminals.json")
    markers = store.read_json_recover(marker_path, {}, None) or {}
    timeout = float(spec.get("timeout_minutes", 20)) * 60
    last = markers.get(name) or {}
    if force or clock() - last.get("launched_at", 0) > timeout:
        argv = launcher_argv(cfg, name, spec["command"])
        # A short-lived sh backgrounds the launcher and exits, so the window outlives this process
        # and nothing is left to reap.
        subprocess.run(["sh", "-c", 'setsid "$@" </dev/null >/dev/null 2>&1 &', "sh", *argv],
                       cwd=paths.repo, check=True, timeout=30)
        markers[name] = {"launched_at": clock(), "argv0": argv[0]}
        store.write_json(marker_path, markers)
        log("terminal_opened", echo=True, terminal=name, command=spec["command"], launcher=argv[0])
        out(f"[handoff] opened terminal '{name}'. Answer its prompts in that window.")
    else:
        out(f"[handoff] terminal '{name}' was opened {int((clock() - last['launched_at']) / 60)} min ago and is not "
            f"ready yet; waiting instead of opening another (use `handoff terminal {name} --force` to relaunch).")
    if not spec.get("ready"):
        return True, "opened (no readiness check configured)"
    if not wait:
        return False, "opened; not waiting"
    deadline = clock() + timeout
    out(f"[handoff] waiting up to {int(timeout / 60)} min for: {spec['ready']}")
    while clock() < deadline:
        if is_ready(paths.repo, spec):
            log("terminal_ready", echo=True, terminal=name)
            return True, "ready"
        sleep(5)
    log("terminal_not_ready", echo=True, terminal=name, waited_min=int(timeout / 60))
    return False, f"not ready after {int(timeout / 60)} min"
