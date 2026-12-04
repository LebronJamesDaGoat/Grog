#!/usr/bin/env python3
"""GitHub Actions scan loop (PAPER TRADING ONLY).

Runs scan.py every INTERVAL minutes for up to MAX_MIN minutes, each scan under a
wall-clock timeout, and publishes desk.db to the single-commit `data` branch
every few scans and at exit (also on SIGTERM / job cancel).
"""
import os, shutil, signal, sqlite3, subprocess, sys, time, json, threading
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import BASE, DB_PATH
import run_loop
from scan import CONFIG

INTERVAL = float(os.environ.get("DESK_INTERVAL_MIN", CONFIG.get("LOOP_INTERVAL_MIN", 4))) * 60
MAX_MIN = float(os.environ.get("DESK_MAX_MIN", 335))   # job timeout is 355 min; 335 + setup leaves ~15 min headroom for final publish + handoff
PUSH_EVERY = int(os.environ.get("DESK_PUSH_EVERY", 3))
STATE = os.path.join(BASE, "_state")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
stop = False
_pub_lock = threading.Lock()
FAST_S = float(os.environ.get('DESK_FAST_SEC', 10))
FAST_TIMES = []
CONTROL_EVERY = float(os.environ.get('DESK_CONTROL_SEC', 60))


def say(m):
    print(f"[ci_loop {time.strftime('%H:%M:%S')}] {m}", flush=True)


def _sig(*_):
    global stop
    stop = True
    say("signal received; will publish state and exit")


def dispatch_next_run():
    """Queue the next desk run (workflow_dispatch, NO reset input). The new job waits in the `practice-desk`
    concurrency group until this job ends, then loads the data branch -> no overlap, no lost state.
    Returns True on HTTP 204. Never logs the token."""
    import requests
    if not (REPO and TOKEN):
        say("handoff: no GITHUB_REPOSITORY/TOKEN; skip")
        return False
    ref = os.environ.get("GITHUB_REF_NAME") or "main"
    url = f"https://api.github.com/repos/{REPO}/actions/workflows/desk.yml/dispatches"
    hdr = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    for attempt in range(4):
        try:
            r = requests.post(url, headers=hdr, json={"ref": ref}, timeout=20)
            if r.status_code == 204:
                say(f"handoff: next desk run dispatched on {ref}")
                return True
            say(f"handoff: dispatch HTTP {r.status_code} {r.text[:120]!r}")
        except Exception as e:
            say(f"handoff: dispatch error {type(e).__name__}")
        time.sleep(5 * (attempt + 1))
    say("handoff: FAILED; the 15-min schedule fallback will restart the desk")
    return False


def publish_final(reason, tries=3):
    if not (REPO and TOKEN):
        tries = 1
    for i in range(tries):
        if publish(reason):
            return True
        say(f"final publish attempt {i+1} failed")
        time.sleep(5)
    return False


def global_stop():
    global stop
    stop = True


def git(*a, check=True):
    return subprocess.run(["git", "-C", STATE, *a], check=check, capture_output=True, text=True)


def publish(reason):
    with _pub_lock:
        return _publish(reason)


def _publish(reason):
    """Consistent snapshot of desk.db -> force-pushed single commit on `data`."""
    if not (REPO and TOKEN):
        say("no GITHUB_REPOSITORY/TOKEN; skip publish")
        return False
    try:
        shutil.rmtree(STATE, ignore_errors=True)
        os.makedirs(STATE)
        src = sqlite3.connect(DB_PATH, timeout=60)
        dst = sqlite3.connect(os.path.join(STATE, "desk.db"))
        src.backup(dst); dst.close(); src.close()
        meta = {"published_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()), "reason": reason,
                "run": os.environ.get("GITHUB_RUN_ID"), "paper_trading_only": True}
        open(os.path.join(STATE, "status.json"), "w").write(json.dumps(meta) + "\n")
        git("init", "-q", "-b", "data")
        git("config", "user.name", "practice-desk-bot")
        git("config", "user.email", "practice-desk-bot@users.noreply.github.com")
        git("add", "desk.db", "status.json")
        git("commit", "-q", "-m", f"desk state ({reason}) {meta['published_at']}")
        url = f"https://x-access-token:{TOKEN}@github.com/{REPO}.git"
        r = git("push", "-q", "--force", url, "data:data", check=False)
        if r.returncode != 0:
            say("push failed: " + (r.stderr or "").replace(TOKEN, "***")[:300])
            return False
        say(f"published state ({reason})")
        return True
    except Exception as e:
        say(f"publish error: {str(e).replace(TOKEN, '***')[:300]}")
        return False
    finally:
        shutil.rmtree(STATE, ignore_errors=True)


_last_control = [0.0]


def control_poll(force=False):
    """Reset command: a request file control/reset_request.json on main ({"request_id": "..."}), or a
    workflow_dispatch with reset=true. Each request_id is processed exactly once (control_requests table)."""
    if not force and time.time() - _last_control[0] < CONTROL_EVERY:
        return
    _last_control[0] = time.time()
    reqs = []
    if os.environ.get("DESK_RESET_INPUT", "").lower() == "true" and os.environ.get("GITHUB_RUN_ID"):
        reqs.append("dispatch-" + os.environ["GITHUB_RUN_ID"])
    if REPO and TOKEN:
        try:
            import base64, requests
            r = requests.get(f"https://api.github.com/repos/{REPO}/contents/control/reset_request.json", params={"ref": "main"},
                             headers={"Authorization": "Bearer " + TOKEN, "Accept": "application/vnd.github+json"}, timeout=15)
            if r.status_code == 200:
                body = json.loads(base64.b64decode(r.json()["content"]).decode())
                rid = str(body.get("request_id") or "").strip()
                if rid:
                    reqs.append(rid)
            elif r.status_code != 404:
                say(f"control poll HTTP {r.status_code}")
        except Exception as e:
            say(f"control poll error: {type(e).__name__}")
    if not reqs:
        return
    from common import connect
    import account
    db = connect()
    try:
        did = False
        for rid in reqs:
            if db.execute("SELECT 1 FROM control_requests WHERE request_id=? AND processed_at IS NOT NULL", (rid,)).fetchone():
                continue
            res = account.reset(db, rid, say)
            if res:
                did = True
                b = account.book(db)
                say(f"ACCOUNT RESET done: archived {res['archived']}; account #{b['account_id']} active, equity ${b['equity']:,.2f}, cash ${b['cash']:,.2f}, review armed={b['armed']}")
        if did:
            import alerts
            alerts.notify_if_needed(db, quiet=True)
            publish("account reset")
    finally:
        db.close()


def fast_loop():
    """Every FAST_S seconds: batch-reprice open positions and apply exits (independent of the discovery scan)."""
    import fast_exit
    while not stop:
        t0 = time.time()
        try:
            n, closed, bought = fast_exit.check_once(lambda m: say(m.strip()))
            now_t = time.time()
            if FAST_TIMES and now_t - FAST_TIMES[-1] > 20:
                say(f"FAST GAP: {now_t - FAST_TIMES[-1]:.1f}s since previous check")
            FAST_TIMES.append(now_t)
            if len(FAST_TIMES) % 30 == 0:
                import fast_exit as fx
                d = [b - a for a, b in zip(FAST_TIMES, FAST_TIMES[1:])]
                say(f"FAST STATS: {len(FAST_TIMES)} checks, interval mean {sum(d)/len(d):.2f}s min {min(d):.2f}s max {max(d):.2f}s, gaps>20s: {sum(1 for x in d if x > 20)}, open={n}, {fx.STATS}")
            if closed or bought:
                publish("fast exit" if closed and not bought else ("confirm buy" if bought and not closed else "fast exit"))
        except Exception as e:
            say(f"fast check error: {type(e).__name__}: {str(e)[:200]}")
        while not stop and time.time() - t0 < FAST_S:
            time.sleep(0.5)


def main():
    signal.signal(signal.SIGTERM, _sig); signal.signal(signal.SIGINT, _sig)
    t_end = time.time() + MAX_MIN * 60
    from common import connect
    _db = connect(); _db.close()                 # schema migration (accounts) before anything trades
    control_poll(force=True)                     # pending reset request is applied before the first scan
    ft = threading.Thread(target=fast_loop, daemon=True); ft.start()
    n = 0
    timed_out = False
    say("secrets present: helius=%s webhook_secret=%s webhook_url=%s review_secret=%s" % (bool(os.environ.get("HELIUS_API_KEY")), bool(os.environ.get("ROUTINE_WEBHOOK_SECRET_F22EAA26F0AE")), bool(os.environ.get("DESK_WEBHOOK_URL")), bool(os.environ.get("REVIEW_WEBHOOK_SECRET"))))
    say(f"start: interval {INTERVAL:.0f}s, max {MAX_MIN:.0f} min, scan timeout {CONFIG['SCAN_TIMEOUT_SEC']}s")
    try:
        while not stop and time.time() < t_end:
            n += 1
            t0 = time.time()
            say(f"=== scan iteration {n} ===")
            run_loop.run_scan(sys.stdout, float(CONFIG["SCAN_TIMEOUT_SEC"]))
            if n % PUSH_EVERY == 0:
                publish(f"iter {n}")
            wait = INTERVAL - (time.time() - t0)
            while wait > 0 and not stop and time.time() < t_end:
                control_poll()
                time.sleep(min(5, wait)); wait = INTERVAL - (time.time() - t0)
        timed_out = (not stop) and time.time() >= t_end        # normal end of run (not a cancel/SIGTERM)
    finally:
        global_stop()
        ft.join(timeout=25)                                    # let an in-flight fast tick finish so its trades are in the final snapshot
        import fast_exit
        if len(FAST_TIMES) > 1:
            d = [b - a for a, b in zip(FAST_TIMES, FAST_TIMES[1:])]
            say(f"FAST CHECK STATS: {len(FAST_TIMES)} checks, interval mean {sum(d)/len(d):.1f}s min {min(d):.1f}s max {max(d):.1f}s (target {FAST_S:.0f}s), gaps>20s: {sum(1 for x in d if x > 20)}, max gap {max(d):.1f}s, {fast_exit.STATS}")
        publish_final(f"final after {n} scans")
    if timed_out:
        say("time limit reached: state published; handing off to a fresh run")
        dispatch_next_run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
