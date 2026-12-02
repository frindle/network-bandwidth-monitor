"""
Error reporting: the app tells the local-fix queue about the code-fixable errors it keeps hitting.

report(component, error_class, signal, fields=, fixture=, pointer=) POSTs one small, sanitized report to
$ESCALATION_QUEUE_URL/api/escalations (Authorization: Bearer $ESCALATION_QUEUE_TOKEN). The queue files one fix issue
on $ESCALATION_REPO once the same fingerprint has been seen often enough. Nothing here fixes anything.

Enabled only when ESCALATION_QUEUE_URL, ESCALATION_QUEUE_TOKEN and ESCALATION_REPO are all set; otherwise every call
is a cheap no-op. report() never raises and never blocks the caller: the POST runs on a short-lived daemon thread
with a 5 s timeout.

What is sent
  repo, component, error_class (selector|parse|schema|logic|auth|captcha|money|account|policy|rate-limit),
  signal ([a-z0-9-], at most 48), fingerprint (sha256 of component|signal|shape; shape = the sorted field names),
  count (cumulative), first_day (last_day is left to the queue, whose time zone may differ from UTC), and optionally fields (at most 8, values at most 160 characters),
  fixture ({name, text}, at most 16 KB) and pointer ({files, fn}).
Everything free-form passes through sanitize() first: URLs, e-mail addresses, user names in user@host, MAC and IP
addresses, host names, paths and long tokens are replaced by a word, and every digit becomes 0. Exception messages lose their quoted
values (scrub_exception_text); device names are never passed in. The queue scans the report again and answers 422 when it still looks private.

Rules
  - count, first_day and last_day per fingerprint are kept in escalation_state.json next to the database (DB_PATH's
    folder, or ESCALATION_STATE_FILE), so they survive a restart.
  - At most one POST per fingerprint per hour. A failed send (network error or 5xx, one retry inside the same send)
    is tried again after 5 minutes, not sooner.
  - 422 = the queue thinks the report is private: that fingerprint is never sent again (persisted).
  - Other 4xx (400 unregistered component, 401 token): counted as sent for the hour, nothing else.
  - The token is never logged; log lines carry only the status and the first 8 characters of the fingerprint.

guarded_loop() is what the collector threads run: an uncaught exception is reported (class logic) and the loop
keeps going with a growing pause (the loop's interval, doubling, at most 5 min) instead of the thread dying.
"""
import datetime as dt
import hashlib
import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request

ROUTE = '/api/escalations'
TIMEOUT_S = 5
RESEND_S = 3600          # one POST per fingerprint per hour
RETRY_S = 300            # after a network error or 5xx
MAX_FIELDS = 8
MAX_FIELD = 160
MAX_FIXTURE = 16 * 1024
MAX_SIGNAL = 48
MAX_FPS = 500            # state file size cap
CLASSES = ('selector', 'parse', 'schema', 'logic', 'auth', 'captcha', 'money', 'account', 'policy', 'rate-limit')
NAME_RE = re.compile(r'\A[a-z0-9][a-z0-9-]{0,47}\Z')
KEY_RE = re.compile(r'\A[a-z][a-z_]{0,23}\Z')
FIXTURE_RE = re.compile(r'\A[a-z0-9][a-z0-9_-]{0,47}\.(?:txt|html|json|xml)\Z')
PATH_RE = re.compile(r'\A[A-Za-z0-9_][A-Za-z0-9._-]{0,59}(?:/[A-Za-z0-9_][A-Za-z0-9._-]{0,59}){0,8}\Z')
FN_RE = re.compile(r'\A[A-Za-z_][A-Za-z0-9_.]{0,59}\Z')

_lock = threading.Lock()
_state = None            # loaded lazily from the state file


def _cfg():
    url = (os.environ.get('ESCALATION_QUEUE_URL') or '').strip()
    tok = (os.environ.get('ESCALATION_QUEUE_TOKEN') or '').strip()
    repo = (os.environ.get('ESCALATION_REPO') or '').strip()
    if url and tok and repo and url.lower().startswith(('http://', 'https://')):
        return url.rstrip('/'), tok, repo
    return None


def enabled() -> bool:
    return _cfg() is not None


def _log(msg):
    try:
        print(f'[escalate] {msg}', file=sys.stderr)
    except Exception:
        pass


# ── sanitizing ─────────────────────────────────────────────────────────────────

_TLDS = 'com|net|org|io|dev|app|co|us|uk|de|local|lan|home|internal|localdomain|arpa|ts\\.net'
_SUBS = (
    (re.compile(r'\b[a-z][a-z0-9+.-]*://\S+', re.I), 'url'),
    (re.compile(r'\S+@\S+'), 'user'),
    (re.compile(r'\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b', re.I), 'mac'),
    (re.compile(r'\b\d{1,3}(?:\.\d{1,3}){3}(?:/\d{1,2})?(?::\d+)?\b'), 'ip'),
    (re.compile(r'(?<![\w:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?![\w:])', re.I), 'ip'),
    (re.compile(r'(?:(?<=\s)|\A|(?<=[\'"(=:]))(?:[A-Za-z]:\\|~?/)[^\s\'"]*'), 'path'),
    (re.compile(r'\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:%s)\b' % _TLDS, re.I), 'host'),
    # any other dotted lower-case name (x.tv, x.ru ...) unless it is a plain file name such as app.py
    (re.compile(r'\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?!(?:py|json|txt|html|xml|js|db|log|yml|yaml|md|sh|cfg|conf|ini)\b)[a-z]{2,24}\b'), 'host'),
    (re.compile(r'(?=[A-Za-z0-9+/_=-]*\d)[A-Za-z0-9+/_=-]{24,}'), 'token'),
)
_CTRL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


def sanitize(text, limit=MAX_FIELD, digits=True) -> str:
    """One line of text with nothing identifying left in it, every digit a 0 (digits=False: only runs of 4 or more,
    so a status such as 404 stays readable in a signal), cut to `limit`."""
    # cut first: the patterns below are quadratic on long runs without spaces
    s = _CTRL.sub(' ', str(text if text is not None else '')[:limit * 4 + 64])
    s = ' '.join(s.split())
    for rx, word in _SUBS:
        s = rx.sub(word, s)
    s = re.sub(r'\d' if digits else r'\d{4,}', lambda m: '0' * (1 if digits else len(m.group())), s)
    return s[:limit]


def sanitize_block(text, limit=MAX_FIXTURE) -> str:
    """Same as sanitize() but keeps the line breaks (for a fixture)."""
    lines = [sanitize(line, 400) for line in str(text or '')[:limit * 2].splitlines()]
    return '\n'.join(lines).encode()[:limit].decode('utf-8', 'ignore')   # the queue limits bytes, not characters


_QUOTED = re.compile(r'(?<!\w)(?:\'[^\']*\'|"[^"]*")')


def scrub_exception_text(msg) -> str:
    """Python puts data values in exception messages (int() of a device name, a KeyError key): every quoted
    literal becomes 'str' before the usual sanitizing."""
    return _QUOTED.sub("'str'", str(msg))


def slug(text, limit=MAX_SIGNAL) -> str:
    s = re.sub(r'[^a-z0-9]+', '-', sanitize(text, 200, digits=False).lower()).strip('-')[:limit].strip('-')
    return s or 'unknown'


# ── state ──────────────────────────────────────────────────────────────────────

def _state_path():
    p = os.environ.get('ESCALATION_STATE_FILE')
    if p:
        return p
    return os.path.join(os.path.dirname(os.environ.get('DB_PATH', '/data/netmon.db')) or '.', 'escalation_state.json')


def _load():
    global _state
    if _state is None:
        try:
            with open(_state_path()) as f:
                d = json.load(f)
            _state = d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            _state = {}
    return _state


def _save():
    path = _state_path()
    st = _load()
    if len(st) > MAX_FPS:
        for k in sorted(st, key=lambda k: st[k].get('last_day', ''))[:len(st) - MAX_FPS]:
            del st[k]
    tmp = path + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(st, f)
    os.replace(tmp, path)


def reset_for_tests():
    """Forget the in-memory state so the next call re-reads the state file."""
    global _state
    _state = None


# ── building and sending ───────────────────────────────────────────────────────

def fingerprint(component, signal, fields) -> str:
    shape = ','.join(sorted(fields))
    return hashlib.sha256(f'{component}|{signal}|{shape}'.encode()).hexdigest()


def _clean_fields(fields):
    out = {}
    for k, v in (fields or {}).items():
        k = str(k).lower().replace('-', '_')
        if len(out) >= MAX_FIELDS or not KEY_RE.match(k):
            continue
        out[k] = sanitize(v)
    return out


def _clean_fixture(fixture):
    if not fixture:
        return None
    try:
        name, text = fixture
    except (TypeError, ValueError):
        return None
    text = sanitize_block(text)
    if not isinstance(name, str) or not FIXTURE_RE.match(name) or not text.strip():
        return None
    return {'name': name, 'text': text}


def _clean_pointer(pointer):
    if not isinstance(pointer, dict):
        return None
    out = {}
    files = [f for f in (pointer.get('files') or []) if isinstance(f, str) and PATH_RE.match(f) and '..' not in f.split('/')]
    if files:
        out['files'] = files[:6]
    fn = pointer.get('fn')
    if isinstance(fn, str) and FN_RE.match(fn):
        out['fn'] = fn
    return out or None


def _day(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date()


def _payload(repo, component, error_class, signal, fp, rec, fields, fixture, pointer, now):
    today = _day(now)
    # last_day is left out (the queue then uses its own today): UTC can be a day ahead of the queue's time zone.
    # first_day stays at least a day behind UTC so it is never in the future there either.
    try:
        first = dt.date.fromisoformat(str(rec.get('first_day') or ''))
    except ValueError:
        first = today                  # a missing or bad record must not stop this fingerprint for good
    first = min(first, today - dt.timedelta(days=1))
    first = max(first, today - dt.timedelta(days=58))
    body = {'repo': repo, 'component': component, 'error_class': error_class, 'signal': signal,
            'fingerprint': fp, 'count': min(int(rec['count']), 100000),
            'first_day': first.isoformat()}
    if fields:
        body['fields'] = fields
    if fixture:
        body['fixture'] = fixture
    if pointer:
        body['pointer'] = pointer
    return body


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is a misconfigured queue URL: urllib would follow it as a GET and carry the token along."""
    def redirect_request(self, *a, **k):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _post(url, token, body):
    """-> HTTP status, or 0 for a network error or a redirect (retried later, never counted as sent)."""
    req = urllib.request.Request(url + ROUTE, data=json.dumps(body).encode(), method='POST',
                                 headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token})
    try:
        with _OPENER.open(req, timeout=TIMEOUT_S) as r:
            return r.status if r.status < 300 else 0
    except urllib.error.HTTPError as e:
        return 0 if 300 <= e.code < 400 else e.code
    except Exception:
        return 0


def _send(url, token, body, fp, now):
    status = _post(url, token, body)
    if status == 0 or status >= 500:
        time.sleep(1)
        status = _post(url, token, body)
    with _lock:
        rec = _load().setdefault(fp, {})
        if status == 0 or status >= 500:
            rec['last_try'] = now
        else:
            rec['last_sent'] = now
            if status == 422:
                rec['blocked'] = True
        try:
            _save()
        except OSError:
            pass
    _log(f'{fp[:8]} -> {status or "network error"}')


def _spawn(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True, name='escalate').start()


def report(component, error_class, signal, *, fields=None, fixture=None, pointer=None) -> bool:
    """Record one occurrence and send the report when it is due. True when a send was started. Never raises."""
    try:
        cfg = _cfg()
        if cfg is None:
            return False
        url, token, repo = cfg
        signal = slug(signal)
        if error_class not in CLASSES or not NAME_RE.match(component) or not NAME_RE.match(signal):
            return False
        fields = _clean_fields(fields)
        fp = fingerprint(component, signal, fields)
        now = time.time()
        today = _day(now).isoformat()
        with _lock:
            rec = _load().setdefault(fp, {'count': 0, 'first_day': today})
            rec.setdefault('first_day', today)
            rec['count'] = int(rec.get('count') or 0) + 1
            rec['last_day'] = today
            due = (not rec.get('blocked')
                   and now - rec.get('last_sent', 0) >= RESEND_S
                   and now - rec.get('last_try', 0) >= RETRY_S)
            if due:
                rec['last_try'] = now          # claim the slot so a second thread does not send too
            body = _payload(repo, component, error_class, signal, fp, rec, fields, _clean_fixture(fixture),
                            _clean_pointer(pointer), now) if due else None
            try:
                _save()
            except OSError:
                pass
        if not due:
            return False
        _spawn(_send, url, token, body, fp, now)
        return True
    except Exception:
        return False


def report_exception(component, file, fn, exc, error_class='logic') -> bool:
    """Report an uncaught exception from `fn` in `file` (a repo path such as app/x.py). Never raises."""
    try:
        etype = type(exc).__name__
        frames = []
        for fr in traceback.extract_tb(exc.__traceback__):
            name = os.path.basename(fr.filename)
            where = f'app/{name}' if os.path.exists(os.path.join(os.path.dirname(__file__), name)) else name
            frames.append(f'{where} in {fr.name}')
        msg = scrub_exception_text(exc)
        text = '\n'.join(frames + [f'{etype}: {msg}'])
        return report(component, error_class, f'{etype}-{fn}',
                      fields={'exception': etype, 'function': fn, 'message': msg},
                      fixture=('traceback.txt', text), pointer={'files': [file], 'fn': fn})
    except Exception:
        return False


def guarded_loop(component, file, fn, step, *, interval, running, sleep=None, backoff_max=300):
    """Run step() every `interval` seconds while running() is true. An exception is reported and the loop goes on,
    pausing `interval`, then twice as long each time in a row, at most backoff_max (never shorter than the normal
    pause, so a persistent failure is not retried faster than a healthy loop runs)."""
    delay = 0
    sleep = sleep or time.sleep          # looked up now, so a patched time.sleep applies
    while running():
        try:
            step()
            delay, wait = 0, interval
        except Exception as e:
            report_exception(component, file, fn, e)
            delay = min(backoff_max, max(interval, delay * 2))
            wait = delay
        sleep(wait)
