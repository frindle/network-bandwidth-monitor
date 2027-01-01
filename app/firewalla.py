import json
import os
import subprocess
import time

import app.escalate as escalate

# SSH into Firewalla and curl the local API (app-local.js on 127.0.0.1:8834).
# Each call is a fresh SSH connection — no persistent tunnel to maintain.

_SSH_KEY  = os.environ.get('FIREWALLA_SSH_KEY',
                           os.environ.get('STARLINK_SSH_KEY', '/root/.ssh/id_firewalla'))
_SSH_OPTS = [
    '-i', _SSH_KEY,
    '-o', 'StrictHostKeyChecking=no',
    '-o', 'UserKnownHostsFile=/dev/null',
    '-o', 'ConnectTimeout=5',
    '-o', 'BatchMode=yes',
]


def _setting(key: str) -> str:
    try:
        import app.database as db
        return db.get_setting(key) or os.environ.get(key.upper(), '')
    except Exception:
        return os.environ.get(key.upper(), '')


def _ip() -> str:
    return _setting('firewalla_ssh_ip') or _setting('firewalla_ip')


def available() -> bool:
    return bool(_ip()) and os.path.exists(_SSH_KEY)


def _log_poll(success: bool, latency_ms: int, error_type: str = '', error: str = ''):
    # Never let poll-health logging break the actual poll.
    try:
        import app.database as db
        db.insert_fw_poll(int(time.time()), success, latency_ms, error_type, error[:300])
    except Exception:
        pass


def _classify_ssh_error(returncode: int, stderr: str) -> str:
    s = stderr.lower()
    if 'connection refused' in s:
        return 'connection_refused'
    if 'timed out' in s or 'timeout' in s:
        return 'timeout'
    if 'permission denied' in s or 'authentication' in s:
        return 'auth_failed'
    if 'no route to host' in s or 'network is unreachable' in s:
        return 'unreachable'
    if 'could not resolve' in s or 'name or service not known' in s:
        return 'dns_error'
    return f'ssh_error_{returncode}'


def _ssh_curl(path: str, timeout: int = 10) -> dict | list:
    ip = _ip()
    if not ip:
        raise RuntimeError('Firewalla IP not configured')
    start = time.monotonic()
    try:
        result = subprocess.run(
            ['ssh'] + _SSH_OPTS + [f'pi@{ip}', f'curl -s http://127.0.0.1:8834{path}'],
            capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        latency_ms = int((time.monotonic() - start) * 1000)
        _log_poll(False, latency_ms, 'timeout', f'SSH timed out after {timeout}s')
        raise RuntimeError(f'SSH timeout after {timeout}s')
    latency_ms = int((time.monotonic() - start) * 1000)
    if result.returncode != 0:
        stderr    = result.stderr.strip()[:300]
        err_type  = _classify_ssh_error(result.returncode, stderr)
        _log_poll(False, latency_ms, err_type, stderr)
        if err_type == 'auth_failed':
            escalate.report('firewalla-ssh', 'auth', 'ssh-auth-failed',
                            pointer={'files': ['app/firewalla.py'], 'fn': '_ssh_curl'})
        raise RuntimeError(f'SSH exit {result.returncode}: {stderr[:200]}')
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        _log_poll(False, latency_ms, 'bad_response', f'JSON decode failed: {e}')
        escalate.report('firewalla-api', 'parse', 'json-decode-' + path.split('?')[0].strip('/').replace('/', '-'),
                        pointer={'files': ['app/firewalla.py'], 'fn': '_ssh_curl'})
        raise RuntimeError(f'Bad response from Firewalla: {e}')
    _log_poll(True, latency_ms)
    return data


def test_connection() -> tuple[bool, str]:
    if not _ip():
        return False, 'Firewalla IP not configured'
    if not os.path.exists(_SSH_KEY):
        return False, f'SSH key not found: {_SSH_KEY}'
    try:
        data = _ssh_curl('/v1/host/all')
        hosts = data.get('hosts', []) if isinstance(data, dict) else data
        return True, f'Connected via SSH — {len(hosts)} devices visible'
    except Exception as e:
        return False, str(e)


def get_devices() -> list:
    try:
        data = _ssh_curl('/v1/host/all')
        if isinstance(data, dict):
            return data.get('hosts', [])
        return data or []
    except Exception:
        return []


# The box's own error text is logged so the cause is visible, but only once an hour instead of every poll.
_FLOW_PROBLEM_EVERY_S = 3600
_flow_problem_logged_at = 0.0
# The Firewalla's local API has no flow list: /v1/flow answers 404. One 404 ends the polling until the next restart.
_no_flow_api = False


def _report_flow_shape(data: dict):
    """/v1/flow answered, but not with flows: an HTTP error body (class schema, signal flow-http-<status>) or a
    dict with neither a flows nor a result key (flow-no-flows-key)."""
    err = data.get('error')
    status = err.get('status') if isinstance(err, dict) else data.get('status')
    if isinstance(status, int) and not isinstance(status, bool):
        signal = f'flow-http-{status}'
    elif 'message' in data or 'error' in data:
        signal = 'flow-error-body'
    else:
        signal = 'flow-no-flows-key'
    escalate.report('firewalla-flow', 'schema', signal,
                    fields={'keys': ','.join(sorted(str(k) for k in data)[:8])},
                    pointer={'files': ['app/firewalla.py'], 'fn': 'get_flows'})


def _log_flow_problem(data: dict, now: float = None) -> bool:
    """Print why /v1/flow gave no flows, at most once per _FLOW_PROBLEM_EVERY_S. True when a line was printed."""
    global _flow_problem_logged_at
    now = time.time() if now is None else now
    if now - _flow_problem_logged_at < _FLOW_PROBLEM_EVERY_S:
        return False
    _flow_problem_logged_at = now
    if 'message' in data or 'error' in data:
        text = ' | '.join(f'{k}={str(data.get(k))[:200]}' for k in ('message', 'error') if k in data)
        print(f'[fw_flows] /v1/flow returned an error (logged once an hour): {text}')
    else:
        print(f'[fw_flows] /v1/flow returned a dict with no flows/result key (logged once an hour). '
              f'Keys present: {list(data.keys())}')
    return True


def get_flows(begin: int, end: int, count: int = 500) -> list:
    global _no_flow_api
    if _no_flow_api:
        return []
    try:
        data = _ssh_curl(f'/v1/flow?begin={begin}&end={end}&count={count}', timeout=15)
        if isinstance(data, dict):
            flows = data.get('flows', data.get('result', []))
            if not flows and 'flows' not in data and 'result' not in data:
                _log_flow_problem(data)
                err = data.get('error')
                if isinstance(err, dict) and err.get('status') == 404:
                    _no_flow_api = True
                else:
                    _report_flow_shape(data)
            return flows
        if not data:
            print(f'[fw_flows] /v1/flow returned falsy non-dict: {data!r}')
        return data or []
    except Exception as e:
        print(f'[fw_flows] get_flows failed: {type(e).__name__}: {e}')
        return []


def get_stats(begin: int, end: int) -> dict:
    try:
        return _ssh_curl(f'/v1/stats?begin={begin}&end={end}') or {}
    except Exception:
        return {}


# ── quarantine / DAP policy ──────────────────────────────────────────────────
# Firewalla's local API has no endpoint for this — it lives only in the
# box's own redis. Originally (2026-07-18) this used
# policy:mac:<MAC>.dap.localAclState == "learning" as the quarantine signal.
# That was wrong and is why the dashboard showed ~57 "quarantined" devices
# that weren't actually isolated: "dap" is Firewalla's Dynamic ACL /
# traffic-learning feature (see firewalla/firewalla test/test_dap_analyze_
# device.js upstream) — localAclState cycles learning -> optimizing ->
# not_applicable as part of normal per-device traffic profiling for MOST
# devices on the network, unrelated to whether a device is actually blocked.
# Every device mid-profiling read as "quarantined".
#
# The real signal is tag membership: Firewalla's built-in "Quarantine" group.
# approve_device() below already works by reassigning a device's "tags"
# field away from that group (confirmed by diffing policy:mac:<MAC> before/
# after an in-app approval), and list_tags() already special-cases excluding
# the group named "Quarantine" from the picker — so a device is quarantined
# iff its tags include that group's ID. No dap parsing needed.

def _ssh_run(remote_cmd: str, timeout: int = 15) -> str:
    ip = _ip()
    if not ip:
        raise RuntimeError('Firewalla IP not configured')
    result = subprocess.run(
        ['ssh'] + _SSH_OPTS + [f'pi@{ip}', remote_cmd],
        capture_output=True, text=True, timeout=timeout
    )
    if result.returncode != 0:
        raise RuntimeError(f'SSH exit {result.returncode}: {result.stderr.strip()[:300]}')
    return result.stdout


_DEVICE_TAGS_SCAN = (
    "for k in $(redis-cli --scan --pattern 'policy:mac:*'); do "
    "mac=${k#policy:mac:}; "
    "tags=$(redis-cli hget \"$k\" tags); "
    "echo \"${mac}|${tags}\"; "
    "done"
)


def _find_quarantine_tag_id() -> str | None:
    """Resolve the built-in 'Quarantine' group's tag ID (unlike list_tags(),
    this does NOT exclude it — it's looking for exactly that one)."""
    try:
        out = _ssh_run(_TAG_SCAN)
    except Exception:
        return None
    for line in out.splitlines():
        if '|' not in line:
            continue
        tid, name = line.split('|', 1)
        if _redis_unescape(name).strip().lower() == 'quarantine':
            return tid.strip()
    return None


def list_quarantined_devices() -> list[dict]:
    """Devices currently in Firewalla's built-in 'Quarantine' tag group."""
    qid = _find_quarantine_tag_id()
    if not qid:
        return []
    try:
        out = _ssh_run(_DEVICE_TAGS_SCAN)
    except Exception:
        return []
    result = []
    for line in out.splitlines():
        parts = line.split('|', 1)
        if len(parts) != 2:
            continue
        mac, tags_raw = parts
        try:
            tags = json.loads(tags_raw) if tags_raw else []
        except json.JSONDecodeError:
            tags = []
        if qid not in tags:
            continue
        result.append({'mac': mac, 'tags': tags})
    return result


_TAG_SCAN = (
    "for k in $(redis-cli --scan --pattern 'tag:uid:*'); do "
    "id=${k#tag:uid:}; "
    "name=$(redis-cli hget \"$k\" name); "
    "echo \"${id}|${name}\"; "
    "done"
)


def _redis_unescape(s: str) -> str:
    # redis-cli quotes + \xNN-escapes any reply containing non-ASCII bytes
    # (e.g. a curly apostrophe in "Penn's Devices" comes back as \xe2\x80\x99).
    s = s.strip()
    if s.startswith('"') and s.endswith('"'):
        s = s[1:-1]
    out = bytearray()
    i = 0
    while i < len(s):
        if s[i] == '\\' and s[i:i + 2] == '\\x' and i + 4 <= len(s):
            try:
                out.append(int(s[i + 2:i + 4], 16))
                i += 4
                continue
            except ValueError:
                pass
        out.extend(s[i].encode('utf-8'))
        i += 1
    try:
        return out.decode('utf-8')
    except UnicodeDecodeError:
        return s


def list_tags() -> list[dict]:
    """All Firewalla device groups (tags), for the approve-device group picker."""
    try:
        out = _ssh_run(_TAG_SCAN)
    except Exception:
        return []
    result = []
    for line in out.splitlines():
        if '|' not in line:
            continue
        tid, name = line.split('|', 1)
        name = _redis_unescape(name)
        if name.strip().lower() == 'quarantine':
            continue  # never offer the quarantine group itself as a target
        result.append({'id': tid.strip(), 'name': name})
    return result


def approve_device(mac: str, tag_id: str) -> tuple[bool, str]:
    """Move a device out of the default 'new device' group by reassigning
    its tag — this is what the Firewalla app's own approve action does,
    confirmed by diffing policy:mac:<MAC> before/after in-app."""
    mac = mac.strip().upper()
    if not mac:
        return False, 'MAC required'
    tag_id = (tag_id or '').strip()
    if not tag_id:
        return False, 'No trusted tag ID configured (Settings)'
    tags_json = json.dumps([tag_id])
    try:
        _ssh_run(f"redis-cli hset policy:mac:{mac} tags '{tags_json}'")
        return True, f'{mac} moved to tag {tag_id}'
    except Exception as e:
        return False, str(e)
