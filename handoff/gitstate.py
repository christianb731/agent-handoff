"""Read-only Git inspection plus an optional normal (never forced) push."""
import subprocess


def _git(repo, *args, timeout=30, strip=True):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout.strip() if strip else p.stdout, p.stderr.strip()


def snapshot(repo, max_files=40):
    rc, top, _ = _git(repo, "rev-parse", "--show-toplevel")
    if rc != 0:
        return {"is_repo": False}
    snap = {"is_repo": True}
    snap["branch"] = _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")[1] or "(detached)"
    rc, head, _ = _git(repo, "rev-parse", "HEAD")
    snap["head"] = head if rc == 0 else None
    rc, up, _ = _git(repo, "rev-parse", "--abbrev-ref", "@{upstream}")
    snap["upstream"] = up if rc == 0 else None
    if snap["upstream"]:
        rc, counts, _ = _git(repo, "rev-list", "--left-right", "--count", "HEAD...@{upstream}")
        if rc == 0:
            ahead, behind = counts.split()
            snap["ahead"], snap["behind"] = int(ahead), int(behind)
    rc, status, _ = _git(repo, "status", "--porcelain=v1", "--untracked-files=normal", strip=False)
    # Porcelain columns are positional: stripping would shift the first line (" M path").
    lines = [ln for ln in status.splitlines() if ln and not ln[3:].startswith(".handoff/")]
    snap["dirty_count"] = len(lines)
    snap["dirty"] = lines[:max_files]
    snap["staged"] = sum(1 for ln in lines if ln[0] not in " ?")
    rc, stat, _ = _git(repo, "diff", "--shortstat", "HEAD")
    snap["diff_stat"] = stat if rc == 0 else ""
    return snap


def log_since(repo, old_head, limit=20):
    if not old_head:
        return []
    rc, out, _ = _git(repo, "log", "--oneline", f"-{limit}", f"{old_head}..HEAD")
    return out.splitlines() if rc == 0 else [f"(cannot compare with {old_head[:10]})"]


def push(repo, remote="origin"):
    """Normal push of the current branch. Never forces. Returns (ok, detail)."""
    snap = snapshot(repo)
    if not snap.get("is_repo") or snap.get("branch") in (None, "(detached)"):
        return False, "not on a branch"
    rc, out, err = _git(repo, "push", "--no-follow-tags", remote, f"HEAD:refs/heads/{snap['branch']}", timeout=120)
    if rc != 0:
        return False, err or out
    rc, remote_tip, err = _git(repo, "ls-remote", "--exit-code", remote, f"refs/heads/{snap['branch']}")
    tip = remote_tip.split()[0] if rc == 0 and remote_tip else None
    if tip != snap["head"]:
        return False, f"remote tip {tip} differs from local {snap['head']}"
    return True, f"verified {remote}/{snap['branch']} at {snap['head'][:10]}"
