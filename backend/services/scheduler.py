"""
In-process scheduler: one daemon thread started with the web server.

It only runs where IPR_SCHEDULER=1 is set. Production sets it; the test site and local runs
do not, because they share the production database and would otherwise send the Friday email
too. Even if two servers do run it, weekly_digests.week_key is unique, so the week is written
and sent once.

Every minute it asks weekly_digest.due_week_key(): on a Friday from 06:00 Central (until
18:00, so a server that was restarting at 06:00 still sends) it runs the weekly write-up.
"""
import os
import threading
import time

_started = False


def enabled() -> bool:
    return os.environ.get("IPR_SCHEDULER", "").strip().lower() in ("1", "true", "yes", "on")


def record_deploy():
    """Note which code version this server is running (Railway provides the commit). Feeds the
    weekly write-up's list of deployed changes. Silent when the table is not there yet."""
    sha = os.environ.get("RAILWAY_GIT_COMMIT_SHA", "").strip()
    if not sha:
        return
    try:
        from db import get_db, cursor
        with get_db() as conn:
            cursor(conn).execute(
                """INSERT INTO deploy_log (sha, environment, message, branch) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (sha, environment) DO NOTHING""",
                (sha, os.environ.get("RAILWAY_ENVIRONMENT_NAME", ""),
                 (os.environ.get("RAILWAY_GIT_COMMIT_MESSAGE") or "")[:2000],
                 os.environ.get("RAILWAY_GIT_BRANCH", "")))
    except Exception as e:
        print(f"[scheduler] deploy not recorded: {type(e).__name__}", flush=True)


def _loop():
    from services import weekly_digest
    done_for = None
    while True:
        try:
            wk = weekly_digest.due_week_key()
            if wk and wk != done_for:
                r = weekly_digest.run(wk, trigger="schedule")
                if r.get("status") != "error":       # a DB hiccup while claiming is retried next minute
                    done_for = wk
        except Exception as e:
            print(f"[scheduler] {type(e).__name__}: {e}", flush=True)
        time.sleep(60)


def start():
    global _started
    record_deploy()
    if _started or not enabled():
        print(f"[scheduler] {'already running' if _started else 'off (IPR_SCHEDULER not set)'}", flush=True)
        return
    _started = True
    threading.Thread(target=_loop, name="ipr-scheduler", daemon=True).start()
    print("[scheduler] on: weekly write-up Fridays 06:00 America/Chicago", flush=True)
