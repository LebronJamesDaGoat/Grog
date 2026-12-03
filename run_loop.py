#!/usr/bin/env python3
"""Run paper-trading scans on a fixed interval until a stop time.

One instance only (lockfile). Does not create a new agent each cycle.
This is PRACTICE ONLY: no wallets, no real trades.

Examples:
  python3 /workspace/practice-desk/run_loop.py --once
  python3 /workspace/practice-desk/run_loop.py --interval 4 --until-hour 7
  python3 /workspace/practice-desk/run_loop.py --interval 4 --all-day
"""
import argparse, fcntl, json, os, signal, subprocess, sys, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import BASE
from scan import CONFIG

LA = ZoneInfo("America/Los_Angeles")
LOCK_PATH = os.path.join(BASE, ".loop.lock")
LOG_DIR = os.path.join(BASE, "logs")
SCAN = os.path.join(BASE, "scan.py")
HEARTBEAT_PATH = os.path.join(LOG_DIR, "loop.heartbeat")
DEFAULT_SCAN_TIMEOUT = float(CONFIG.get("SCAN_TIMEOUT_SEC", 180))


def now_la():
    return datetime.now(LA)


def log(msg, fh=None):
    line = f"{now_la().strftime('%Y-%m-%d %I:%M:%S %p %Z')}  {msg}"
    print(line, flush=True)
    if fh:
        fh.write(line + "\n")
        fh.flush()


def write_heartbeat(status, extra=None):
    """Atomic heartbeat used by watchdog.py. No secrets."""
    os.makedirs(LOG_DIR, exist_ok=True)
    rec = {
        "wall_iso": now_la().isoformat(),
        "time": time.time(),
        "monotonic": time.monotonic(),
        "pid": os.getpid(),
        "status": status,
    }
    if extra:
        rec.update(extra)
    tmp = HEARTBEAT_PATH + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(rec, f)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, HEARTBEAT_PATH)
    except OSError:
        pass


def stop_at_from_args(args):
    if args.all_day:
        return None
    if args.stop_at:
        raw = args.stop_at.strip()
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%H:%M"):
            try:
                dt = datetime.strptime(raw, fmt)
                if fmt == "%H:%M":
                    dt = now_la().replace(hour=dt.hour, minute=dt.minute, second=0, microsecond=0)
                    if dt <= now_la():
                        dt += timedelta(days=1)
                    return dt.replace(tzinfo=LA)
                return dt.replace(tzinfo=LA)
            except ValueError:
                continue
        raise SystemExit(f"could not parse --stop-at {raw!r}")
    # --until-hour 7 means 7:00 AM Pacific; if that time has already passed, tomorrow morning.
    hour = int(args.until_hour)
    dt = now_la().replace(hour=hour, minute=0, second=0, microsecond=0)
    if dt <= now_la():
        dt += timedelta(days=1)
    return dt


def acquire_lock():
    os.makedirs(BASE, exist_ok=True)
    fh = open(LOCK_PATH, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.seek(0)
        existing = (fh.read() or "").strip()
        fh.close()
        print(f"run_loop already running (lock {LOCK_PATH}, pid {existing or '?'}); exiting", flush=True)
        sys.exit(0)
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def open_log():
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, now_la().strftime("%Y-%m-%d") + ".log")
    return path, open(path, "a")


def _kill_group(proc, log_fh, grace=10):
    """SIGTERM the scan process group, then SIGKILL if it is still alive."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError) as e:
        log(f"SIGTERM process group {proc.pid}: {e}", log_fh)
    deadline = time.time() + grace
    while proc.poll() is None and time.time() < deadline:
        write_heartbeat("killing_scan", {"scan_pid": proc.pid})
        time.sleep(0.2)
    if proc.poll() is None:
        log(f"scan.py still alive after {grace:.0f}s grace; sending SIGKILL", log_fh)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError) as e:
            log(f"SIGKILL process group {proc.pid}: {e}", log_fh)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            log("scan.py did not exit after SIGKILL", log_fh)
    return proc.poll()


def run_scan(fh, timeout_sec):
    """Run one scan.py with a wall-clock timeout.

    Wall clock is intentional: after a VM pause the guest monotonic clock
    does not include the frozen time, so a monotonic timeout would let a
    stale scan keep going. When wall time jumps past the limit we kill the
    process group and let the next iteration start fresh.
    """
    log(f"starting scan.py (timeout {timeout_sec:.0f}s wall)", fh)
    t0 = time.time()
    m0 = time.monotonic()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", SCAN],
            cwd=BASE,
            start_new_session=True,
        )
    except OSError as e:
        log(f"failed to start scan.py: {e}", fh)
        return 1
    write_heartbeat("scan", {"scan_pid": proc.pid, "scan_timeout_sec": timeout_sec})
    while True:
        rc = proc.poll()
        wall = time.time() - t0
        mono = time.monotonic() - m0
        if rc is not None:
            gap = wall - mono
            if gap > 30:
                log(f"scan.py exit {rc} after {wall:.0f}s wall / {mono:.0f}s monotonic (gap {gap:.0f}s)", fh)
            else:
                log(f"scan.py exit {rc} after {wall:.0f}s", fh)
            return rc
        if wall >= timeout_sec:
            log(
                f"scan.py exceeded {timeout_sec:.0f}s wall "
                f"(monotonic {mono:.0f}s); killing process group {proc.pid}",
                fh,
            )
            rc = _kill_group(proc, fh)
            wall = time.time() - t0
            mono = time.monotonic() - m0
            log(f"scan.py killed rc={rc} after {wall:.0f}s wall / {mono:.0f}s monotonic", fh)
            return rc if rc is not None else 124
        write_heartbeat("scan", {"scan_pid": proc.pid, "scan_elapsed_wall": round(wall, 1)})
        time.sleep(1)


def wait_for_interval(fh, interval_s, iter_started_wall, stop):
    """Sleep until the interval elapses; skip the wait after a long wall-clock gap."""
    deadline = iter_started_wall + interval_s
    remaining = deadline - time.time()
    if remaining <= 0:
        gap = time.time() - iter_started_wall
        log(f"interval already elapsed ({gap:.0f}s wall since iteration start); next scan immediately", fh)
        return "gap"
    while time.time() < deadline:
        if stop and now_la() >= stop:
            log("stop time reached during wait; exiting", fh)
            return "stop"
        write_heartbeat("wait", {"seconds_to_next": round(max(0, deadline - time.time()), 1)})
        time.sleep(min(15, max(0.1, deadline - time.time())))
    return "slept"


def main():
    ap = argparse.ArgumentParser(description="Paper-desk scan loop")
    ap.add_argument("--interval", type=float, default=float(CONFIG.get("LOOP_INTERVAL_MIN", 4)),
                    help="minutes between scans (default 4)")
    ap.add_argument("--until-hour", type=int, default=7,
                    help="stop at this hour in America/Los_Angeles (default 7 = 7am PT)")
    ap.add_argument("--stop-at", type=str, default=None, help="absolute stop time, e.g. '2026-12-03 07:00'")
    ap.add_argument("--all-day", action="store_true", help="run until killed, no stop time")
    ap.add_argument("--once", action="store_true", help="run a single scan and exit (still takes the lock)")
    ap.add_argument("--scan-timeout", type=float, default=DEFAULT_SCAN_TIMEOUT,
                    help="kill scan.py after this many wall-clock seconds (default 180)")
    args = ap.parse_args()

    if os.path.exists(os.path.join(BASE, "DISABLED")) and os.environ.get("GITHUB_ACTIONS") != "true":
        print("practice desk DISABLED on this box (runs in GitHub Actions); exiting", flush=True)
        return 0
    lock = acquire_lock()
    try:
        log_path, fh = open_log()
        stop = None if args.once else stop_at_from_args(args)
        timeout_sec = max(30.0, float(args.scan_timeout))
        if args.once:
            log(f"loop start (once), log={log_path}, lock={LOCK_PATH} pid={os.getpid()} timeout={timeout_sec:.0f}s", fh)
        elif stop is None:
            log(f"loop start (all-day) every {args.interval:g} min, scan timeout {timeout_sec:.0f}s wall, "
                f"log={log_path}, lock={LOCK_PATH} pid={os.getpid()}", fh)
        else:
            log(f"loop start every {args.interval:g} min until {stop.strftime('%Y-%m-%d %I:%M %p %Z')}, "
                f"scan timeout {timeout_sec:.0f}s wall, log={log_path}, lock={LOCK_PATH} pid={os.getpid()}", fh)
        write_heartbeat("start")
        n = 0
        interval_s = max(args.interval, 0.5) * 60
        while True:
            if stop and now_la() >= stop:
                log("stop time reached; exiting", fh)
                break
            n += 1
            iter_started_wall = time.time()
            log(f"iteration {n}", fh)
            write_heartbeat("iteration", {"n": n})
            run_scan(fh, timeout_sec)
            if args.once:
                log("once mode; done", fh)
                break
            reason = wait_for_interval(fh, interval_s, iter_started_wall, stop)
            if reason == "stop":
                return 0
        return 0
    finally:
        write_heartbeat("exit")
        try:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
            if os.path.exists(LOCK_PATH):
                # only remove if we still own it
                try:
                    if open(LOCK_PATH).read().strip() == str(os.getpid()):
                        os.remove(LOCK_PATH)
                except OSError:
                    pass
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main() or 0)
