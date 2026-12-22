"""WAN reachability probe: one ICMP echo per target every WAN_INTERVAL_S seconds (system ping).

An outage starts when every target fails OUTAGE_FAILS probes in a row and ends on the first probe where any
target answers. Targets/interval come from settings 'wan_targets' / 'wan_interval_s' or env WAN_TARGETS /
WAN_INTERVAL_S. No notification is sent: app/escalate.py only reports code-fixable errors, it is not an alert path.
"""
import ipaddress
import os
import re
import subprocess
import threading
import time

from apscheduler.schedulers.background import BackgroundScheduler

import app.database as db

DEFAULT_TARGETS = '1.1.1.1,9.9.9.9'
DEFAULT_INTERVAL_S = 15
OUTAGE_FAILS = 3
KEEP_DAYS = 30

_lock = threading.Lock()
_fails = 0
_first_fail_ts = None
_last_prune = 0
_scheduler = None


def _conf(key, default):
    return db.get_setting(key) or os.environ.get(key.upper(), '') or default


def targets():
    out = []
    for t in str(_conf('wan_targets', DEFAULT_TARGETS)).split(','):
        try:
            out.append(str(ipaddress.ip_address(t.strip())))   # only literal IPs reach the ping binary
        except ValueError:
            pass
    return out or DEFAULT_TARGETS.split(',')


def interval_s():
    try:
        return max(5, int(_conf('wan_interval_s', DEFAULT_INTERVAL_S)))
    except ValueError:
        return DEFAULT_INTERVAL_S


def ping(host, timeout_s=2):
    """RTT in ms, or None on loss. Needs iputils-ping (see Dockerfile)."""
    try:
        r = subprocess.run(['ping', '-n', '-c', '1', '-W', str(timeout_s), host],
                           capture_output=True, text=True, timeout=timeout_s + 2)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r'time[=<]([\d.]+)', r.stdout) if r.returncode == 0 else None
    return float(m.group(1)) if m else None


def probe_once(pinger=ping, now=None):
    """Probe every target once, record rows, advance the outage state. Returns True if any target answered."""
    global _fails, _first_fail_ts
    ts = int(now if now is not None else time.time())
    results = {t: pinger(t) for t in targets()}
    up = any(r is not None for r in results.values())
    with _lock, db._db() as conn:
        conn.executemany("INSERT INTO wan_probe (ts,target,rtt_ms) VALUES (?,?,?)",
                         [(ts, t, r) for t, r in results.items()])
        if up:
            _fails, _first_fail_ts = 0, None
            conn.execute("UPDATE wan_outage SET end_ts=?, duration_s=?-start_ts WHERE end_ts IS NULL", (ts, ts))
        else:
            _fails += 1
            _first_fail_ts = _first_fail_ts or ts
            if _fails >= OUTAGE_FAILS and not conn.execute("SELECT 1 FROM wan_outage WHERE end_ts IS NULL").fetchone():
                conn.execute("INSERT INTO wan_outage (start_ts) VALUES (?)", (_first_fail_ts,))
    return up


def _safe_probe():
    global _last_prune
    try:
        probe_once()
        if time.time() - _last_prune > 3600:
            _last_prune = time.time()
            cut = int(time.time()) - KEEP_DAYS * 86400
            with db._db() as conn:
                conn.execute("DELETE FROM wan_probe WHERE ts<?", (cut,))
                conn.execute("DELETE FROM wan_outage WHERE start_ts<? AND end_ts IS NOT NULL", (cut,))
    except Exception:
        import traceback
        traceback.print_exc()


def summary(now=None):
    now = int(now if now is not None else time.time())
    since = now - 86400
    with db._db() as conn:
        rows = conn.execute("SELECT target,rtt_ms FROM wan_probe WHERE ts>=? ORDER BY ts", (since,)).fetchall()
        outages = [dict(r) for r in conn.execute(
            "SELECT start_ts,end_ts,duration_s FROM wan_outage WHERE start_ts>=? ORDER BY start_ts DESC LIMIT 50",
            (since,)).fetchall()]
        ongoing = conn.execute("SELECT 1 FROM wan_outage WHERE end_ts IS NULL").fetchone()
    last, diffs, ok = {}, [], 0
    for r in rows:
        if r['rtt_ms'] is None:
            continue
        ok += 1
        if r['target'] in last:
            diffs.append(abs(r['rtt_ms'] - last[r['target']]))
        last[r['target']] = r['rtt_ms']
    rtts = [r['rtt_ms'] for r in rows if r['rtt_ms'] is not None]
    return {
        'state': 'down' if ongoing else ('up' if rows else 'unknown'),
        'probes_24h': len(rows),
        'loss_pct_24h': round(100.0 * (len(rows) - ok) / len(rows), 2) if rows else 0.0,
        'avg_rtt_ms': round(sum(rtts) / len(rtts), 2) if rtts else 0.0,
        'jitter_ms': round(sum(diffs) / len(diffs), 2) if diffs else 0.0,
        'outages': outages,
    }


def start():
    global _scheduler
    if _scheduler:
        return
    # An outage still open from before a restart ends at the last probe we saw (container downtime isn't WAN downtime).
    with db._db() as conn:
        conn.execute(
            "UPDATE wan_outage SET end_ts=MAX(start_ts, COALESCE((SELECT MAX(ts) FROM wan_probe),start_ts)), "
            "duration_s=MAX(start_ts, COALESCE((SELECT MAX(ts) FROM wan_probe),start_ts))-start_ts "
            "WHERE end_ts IS NULL")
    _scheduler = BackgroundScheduler(daemon=True)
    _scheduler.add_job(_safe_probe, 'interval', seconds=interval_s(), id='wan_probe', max_instances=1)
    _scheduler.start()


def stop():
    if _scheduler:
        _scheduler.shutdown(wait=False)
