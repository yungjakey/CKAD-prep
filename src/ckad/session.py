"""Session state: what was attempted, how it scored, and what it touched.

State lives under $CKAD_HOME (default ~/.ckad). Resolved per call so tests and
throwaway runs can redirect it without touching the real home directory.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import shutil
import time
from pathlib import Path
from typing import Any

from ckad import cluster

SCHEMA_VERSION = 2
NS_MAX = 63  # RFC 1123 label limit


def home() -> Path:
    return Path(os.environ.get("CKAD_HOME") or (Path.home() / ".ckad"))


def sessions_dir() -> Path:
    return home() / "sessions"


def _dir(sid: str) -> Path:
    return sessions_dir() / sid


def _file(sid: str) -> Path:
    return _dir(sid) / "session.json"


def new_id(prefix: str = "") -> str:
    # the random tail keeps two sessions started in the same second apart
    return f"{prefix}{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


# -- namespaces --

def ns_prefix(sid: str) -> str:
    # A hash of the whole id, not its head: `sid[:8]` was the date, or "agent-20",
    # "validate", so concurrent sessions shared (and relabelled) each other's namespaces.
    return f"ckad-{hashlib.sha1(sid.encode()).hexdigest()[:8]}"


def namespace_for(sid: str, exercise_id: str, suffix: str = "") -> str:
    """Deterministic, DNS-safe namespace, unique per (session, exercise, suffix)."""
    slug = "".join(c if c.isalnum() else "-" for c in exercise_id.lower()).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    tail = f"-{suffix}" if suffix else ""
    ns = f"{ns_prefix(sid)}-{slug}"
    return ns[: NS_MAX - len(tail)].rstrip("-") + tail


def workdir_for(sid: str, exercise_id: str) -> Path:
    """Scratch directory for one exercise.

    Exercises write manifests (`... > pod.yaml`) and read prerequisite files.
    Running them here keeps that out of whatever directory ckad was invoked in.
    """
    slug = "".join(c if c.isalnum() else "-" for c in exercise_id.lower()).strip("-")
    path = _dir(sid) / "work" / slug
    path.mkdir(parents=True, exist_ok=True)
    return path


def ns_labels(sid: str, exercise_id: str) -> dict[str, str]:
    return {"ckad-session": sid, "ckad-exercise": exercise_id[:63]}


# -- lifecycle --

def create(
    sid: str,
    domain: str | None,
    exercise_ids: list[str],
    mode: str = "interactive",
    context: str | None = None,
    seed: int | None = None,
) -> dict[str, Any]:
    d = _dir(sid)
    d.mkdir(parents=True, exist_ok=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    session = {
        "id": sid,
        "version": SCHEMA_VERSION,
        "domain": domain,
        "mode": mode,
        "context": context,
        "seed": seed,
        "created": now,
        "updated": now,
        "status": "active",
        "exercises": [
            {
                "id": eid,
                "result": None,
                "elapsed": 0,
                "attempts": 0,
                "hints_used": 0,
                "solution_shown": False,
                "namespace": namespace_for(sid, eid),
                "checks": [],
            }
            for eid in exercise_ids
        ],
        "current": 0,
        "trace": [],
    }
    save(session)
    return session


def load(sid: str) -> dict[str, Any]:
    path = _file(sid)
    if not path.exists():
        raise FileNotFoundError(f"no such session: {sid}")
    session = json.loads(path.read_text())
    return migrate(session)


def migrate(session: dict[str, Any]) -> dict[str, Any]:
    """Bring a v1 session up to the current schema in memory."""
    if session.get("version", 1) >= SCHEMA_VERSION:
        return session
    session["version"] = SCHEMA_VERSION
    session.setdefault("mode", "interactive")
    session.setdefault("context", None)
    session.setdefault("seed", None)
    session.setdefault("updated", session.get("created"))
    for ex in session.get("exercises", []):
        ex.setdefault("attempts", 0)
        ex.setdefault("hints_used", 0)
        ex.setdefault("solution_shown", False)
        ex.setdefault("checks", [])
        ex.setdefault("namespace", namespace_for(session["id"], ex["id"]))
    return session


def save(session: dict[str, Any]) -> None:
    session["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    path = _file(session["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(session, indent=2))
    tmp.replace(path)  # atomic: a crash mid-write cannot truncate the session


def exists(sid: str) -> bool:
    return _file(sid).exists()


def list_all() -> list[dict[str, Any]]:
    """Sessions, newest first.

    Ordered by creation time, not directory name: ids carry prefixes ('agent-',
    'validate-'), so a name sort is not chronological.
    """
    root = sessions_dir()
    if not root.exists():
        return []
    out = []
    for d in root.iterdir():
        f = d / "session.json"
        if f.exists():
            try:
                out.append(migrate(json.loads(f.read_text())))
            except (json.JSONDecodeError, KeyError):
                continue
    out.sort(key=lambda s: (s.get("created") or "", s.get("id") or ""), reverse=True)
    return out


def latest_active() -> dict[str, Any] | None:
    return next((s for s in list_all() if s["status"] == "active"), None)


# -- current session pointer --
#
# `ckad agent report` must mean "the session I was just working in", even after
# it completes. Inferring that from "most recent active session" silently picks
# up unrelated sessions, so the current one is recorded explicitly.

def _pointer() -> Path:
    return home() / "current"


def set_current(sid: str) -> None:
    path = _pointer()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sid)


def get_current() -> str | None:
    path = _pointer()
    if not path.exists():
        return None
    sid = path.read_text().strip()
    return sid if sid and exists(sid) else None


def clear_current(sid: str | None = None) -> None:
    current = get_current()
    if sid is None or current == sid:
        _pointer().unlink(missing_ok=True)


def resolve(sid: str | None) -> dict[str, Any]:
    """The session a command should act on: explicit, else current, else latest active."""
    if sid:
        return load(sid)
    current = get_current()
    if current:
        return load(current)
    s = latest_active()
    if s is None:
        raise FileNotFoundError("no active session; run: ckad agent start")
    return s


def entry(session: dict[str, Any], exercise_id: str) -> dict[str, Any] | None:
    return next((e for e in session["exercises"] if e["id"] == exercise_id), None)


def current_entry(session: dict[str, Any]) -> dict[str, Any] | None:
    idx = session.get("current", 0)
    exs = session["exercises"]
    return exs[idx] if 0 <= idx < len(exs) else None


def advance(session: dict[str, Any]) -> None:
    session["current"] = next(
        (i for i, e in enumerate(session["exercises"]) if e["result"] is None),
        len(session["exercises"]),
    )


def record(
    sid: str,
    exercise_id: str,
    passed: bool,
    elapsed: float,
    checks: list[dict[str, Any]] | None = None,
    solution_shown: bool = False,
) -> dict[str, Any]:
    session = load(sid)
    e = entry(session, exercise_id)
    if e is not None:
        e["result"] = "passed" if passed else "failed"
        e["elapsed"] = round(e.get("elapsed", 0) + elapsed, 1)
        e["attempts"] = e.get("attempts", 0) + 1
        e["checks"] = checks or []
        e["solution_shown"] = e.get("solution_shown", False) or solution_shown
    advance(session)
    save(session)
    return session


def note_attempt(sid: str, exercise_id: str, elapsed: float, checks: list[dict[str, Any]]) -> dict[str, Any]:
    """Record a failed submit without consuming the exercise (agent may retry)."""
    session = load(sid)
    e = entry(session, exercise_id)
    if e is not None:
        e["elapsed"] = round(e.get("elapsed", 0) + elapsed, 1)
        e["attempts"] = e.get("attempts", 0) + 1
        e["checks"] = checks
    save(session)
    return session


def note_hint(sid: str, exercise_id: str) -> dict[str, Any]:
    session = load(sid)
    e = entry(session, exercise_id)
    if e is not None:
        e["hints_used"] = e.get("hints_used", 0) + 1
    save(session)
    return session


def setup_done(session: dict[str, Any], exercise_id: str) -> bool:
    e = entry(session, exercise_id)
    return bool(e and e.get("setup_done"))


def note_setup(sid: str, exercise_id: str) -> dict[str, Any]:
    """Record that an exercise's setup ran.

    Setup runs once per attempt: several setups reset state first (delete a
    namespace, recreate a deployment), so running one again on resume or on
    every agent command would wipe the candidate's work.
    """
    session = load(sid)
    e = entry(session, exercise_id)
    if e is not None:
        e["setup_done"] = True
    save(session)
    return session


def note_solution(sid: str, exercise_id: str) -> dict[str, Any]:
    session = load(sid)
    e = entry(session, exercise_id)
    if e is not None:
        e["solution_shown"] = True
    save(session)
    return session


def append_trace(sid: str, entry_: dict[str, Any]) -> None:
    session = load(sid)
    entry_ = {"t": time.strftime("%H:%M:%S"), **entry_}
    session.setdefault("trace", []).append(entry_)
    save(session)


def complete(sid: str) -> dict[str, Any]:
    session = load(sid)
    session["status"] = "completed"
    save(session)
    return session


def progress(session: dict[str, Any]) -> tuple[int, int]:
    done = sum(1 for e in session["exercises"] if e["result"] is not None)
    return done, len(session["exercises"])


def score(session: dict[str, Any]) -> dict[str, int | float]:
    exs = session["exercises"]
    passed = sum(1 for e in exs if e["result"] == "passed")
    done, total = progress(session)
    return {
        "passed": passed,
        "failed": done - passed,
        "pending": total - done,
        "total": total,
        "elapsed": round(sum(e.get("elapsed", 0) for e in exs), 1),
        "pass_rate": round(passed / total, 3) if total else 0.0,
    }


def kill(sid: str) -> list[str]:
    """Delete every namespace this session created. Returns the names."""
    session = load(sid)
    ctx = session.get("context") or cluster.target_context()
    names = cluster.session_namespaces(ctx, sid)
    # fall back to the declared namespaces when labels were lost
    declared = [e["namespace"] for e in session["exercises"] if e.get("namespace")]
    names = sorted(set(names) | set(declared))
    cluster.delete_namespaces(ctx, names)
    session["status"] = "killed"
    save(session)
    return names


def stale(days: float, now: float | None = None) -> list[dict[str, Any]]:
    """Active sessions nobody touched for `days`: abandoned, still holding namespaces."""
    import datetime as dt
    cutoff = (now if now is not None else time.time()) - days * 86400
    out = []
    for s in list_all():
        if s["status"] != "active":
            continue
        stamp = s.get("updated") or s.get("created") or ""
        try:
            touched = dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S").timestamp()
        except ValueError:
            touched = 0.0
        if touched < cutoff:
            out.append(s)
    return out


def delete(sid: str) -> None:
    with contextlib.suppress(FileNotFoundError, cluster.ClusterError):
        kill(sid)
    shutil.rmtree(_dir(sid), ignore_errors=True)
    clear_current(sid)
