import json
import os
import re
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from app import escalate, firewalla, starlink_collector

TOKEN = 'test-token-0000000000000000'
CLASSES = ('selector', 'parse', 'schema', 'logic', 'auth', 'captcha', 'money', 'account', 'policy', 'rate-limit')


class Fake:
    """A local HTTP server standing in for the queue. `statuses` is consumed one per request (then 200)."""

    def __init__(self):
        self.requests = []
        self.statuses = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get('Content-Length') or 0)
                outer.requests.append({'path': self.path, 'auth': self.headers.get('Authorization'),
                                       'body': json.loads(self.rfile.read(n))})
                code = outer.statuses.pop(0) if outer.statuses else 200
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b'{}')

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(('127.0.0.1', 0), H)
        self.url = 'http://127.0.0.1:%d' % self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {
            'ESCALATION_QUEUE_URL': self.fake.url, 'ESCALATION_QUEUE_TOKEN': TOKEN,
            'ESCALATION_REPO': 'example/repo', 'ESCALATION_STATE_FILE': os.path.join(self.tmp.name, 's.json')})
        self.env.start()
        escalate.reset_for_tests()
        # run the send inline and skip the retry pause
        self.patches = [mock.patch.object(escalate, '_spawn', lambda fn, *a: fn(*a)),
                        mock.patch.object(escalate.time, 'sleep', lambda s: None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.fake.close()
        self.tmp.cleanup()
        escalate.reset_for_tests()

    def state(self):
        with open(os.environ['ESCALATION_STATE_FILE']) as f:
            return json.load(f)


class Payload(Base):
    def test_shape_and_limits(self):
        self.assertTrue(escalate.report('starlink-collector', 'logic', 'OperationalError _sample!',
                                        fields={'exception': 'OperationalError', 'message': 'x' * 500},
                                        fixture=('traceback.txt', 'line one\nline two'),
                                        pointer={'files': ['app/starlink_collector.py'], 'fn': '_sample'}))
        req = self.fake.requests[0]
        self.assertEqual(req['path'], '/api/escalations')
        self.assertEqual(req['auth'], 'Bearer ' + TOKEN)
        b = req['body']
        self.assertEqual(b['repo'], 'example/repo')
        self.assertEqual(b['component'], 'starlink-collector')
        self.assertIn(b['error_class'], CLASSES)
        self.assertRegex(b['signal'], r'\A[a-z0-9][a-z0-9-]{0,47}\Z')
        self.assertEqual(b['signal'], 'operationalerror-sample')
        self.assertRegex(b['fingerprint'], r'\A[0-9a-f]{64}\Z')
        self.assertEqual(b['count'], 1)
        self.assertRegex(b['first_day'], r'\A\d{4}-\d{2}-\d{2}\Z')
        self.assertNotIn('last_day', b)
        self.assertLessEqual(len(b['fields']), 8)
        self.assertTrue(all(len(v) <= 160 for v in b['fields'].values()))
        self.assertEqual(b['fixture'], {'name': 'traceback.txt', 'text': 'line one\nline two'})
        self.assertEqual(b['pointer'], {'files': ['app/starlink_collector.py'], 'fn': '_sample'})

    def test_fingerprint_is_sha256_of_component_signal_shape(self):
        import hashlib
        escalate.report('c-one', 'parse', 'sig', fields={'b': '1', 'a': '2'})
        want = hashlib.sha256(b'c-one|sig|a,b').hexdigest()
        self.assertEqual(self.fake.requests[0]['body']['fingerprint'], want)

    def test_fixture_over_limit_is_cut_and_bad_name_dropped(self):
        escalate.report('c-one', 'parse', 'sig', fixture=('notice.txt', 'a' * 40000))
        self.assertLessEqual(len(self.fake.requests[0]['body']['fixture']['text']), 16 * 1024)
        escalate.report('c-one', 'parse', 'sig2', fixture=('../x.txt', 'abc'))
        self.assertNotIn('fixture', self.fake.requests[1]['body'])

    def test_days_pass_a_queue_whose_today_is_the_previous_utc_day(self):
        import datetime as dt
        now = dt.datetime(2026, 12, 3, 1, 0, tzinfo=dt.timezone.utc).timestamp()
        queue_today = dt.date(2026, 12, 2)         # the queue runs in a zone behind UTC
        with mock.patch.object(escalate.time, 'time', return_value=now):
            escalate.report('c-one', 'parse', 'sig')
        b = self.fake.requests[0]['body']
        self.assertNotIn('last_day', b)
        last = queue_today
        first = dt.date.fromisoformat(b['first_day'])
        self.assertTrue(queue_today - dt.timedelta(days=60) <= first <= last <= queue_today)

    def test_exception_values_are_not_sent(self):
        try:
            int('Living-Room-TV.tv')
        except ValueError as e:
            escalate.report_exception('c-one', 'app/x.py', 'f', e)
        try:
            {}['kitchen-pi.ru']
        except KeyError as e:
            escalate.report_exception('c-one', 'app/x.py', 'g', e)
        text = json.dumps([r['body'] for r in self.fake.requests])
        self.assertEqual(len(self.fake.requests), 2)
        for bad in ('Living', 'Room', 'kitchen', '.ru', '.tv'):
            self.assertNotIn(bad, text)

    def test_fixture_is_cut_by_bytes(self):
        # many short lines, so the per-line cut does not keep it small: two-byte characters past 16 KB
        escalate.report('c-one', 'parse', 'sig', fixture=('notice.txt', '\n'.join(['\u00e9' * 100] * 300)))
        sent = self.fake.requests[0]['body']['fixture']['text'].encode()
        self.assertLessEqual(len(sent), 16 * 1024)
        self.assertGreater(len(sent), 15 * 1024)
        sent.decode('utf-8')           # never cut inside a character

    def test_a_record_without_first_day_still_sends(self):
        escalate.report('c-one', 'parse', 'sig')
        st = escalate._load()
        fp = next(iter(st))
        del st[fp]['first_day']
        st[fp]['last_sent'] = 0
        st[fp]['last_try'] = 0
        self.assertTrue(escalate.report('c-one', 'parse', 'sig'))
        self.assertEqual(len(self.fake.requests), 2)
        self.assertIn('first_day', self.fake.requests[1]['body'])

    def test_a_redirect_is_not_followed_or_counted_as_sent(self):
        self.fake.statuses = [302, 302]
        escalate.report('c-one', 'parse', 'sig')
        rec = next(iter(escalate._load().values()))
        self.assertNotIn('last_sent', rec)
        self.assertEqual(len(self.fake.requests), 2)    # the POST and its one retry; no GET to a new location

    def test_bad_class_or_name_is_not_sent(self):
        self.assertFalse(escalate.report('c-one', 'boom', 'sig'))
        self.assertFalse(escalate.report('Bad Name', 'parse', 'sig'))
        self.assertEqual(self.fake.requests, [])

    def test_at_most_eight_fields(self):
        escalate.report('c-one', 'parse', 'sig', fields={'k%s' % chr(97 + i): 'v' for i in range(12)})
        self.assertEqual(len(self.fake.requests[0]['body']['fields']), 8)


class Sanitizing(Base):
    def test_nothing_identifying_survives(self):
        dirty = ('pi@192.0.2.7 failed for aa:bb:cc:dd:ee:ff at fe80::1 via https://example.com/x?t=1 '
                 'open /home/someone/data/netmon.db host nas.local mail a.b@example.org '
                 'C:\\Users\\someone\\x tok ' + 'A1b2C3d4' * 5 + ' after 42 tries 1234567')
        out = escalate.sanitize(dirty, 500)
        for bad in ('pi@', '192', 'aa:bb', 'fe80', 'example.com', 'someone', 'nas.local', 'a.b@', 'A1b2C3d4'):
            self.assertNotIn(bad, out)
        self.assertFalse(re.search(r'[1-9]', out), out)
        self.assertIn('after 00 tries', out)

    def test_other_tlds_and_colon_paths(self):
        out = escalate.sanitize('x.tv y.ru z.ai w.me file:/home/someone/a see app.py', 200)
        for bad in ('.tv', '.ru', '.ai', '.me', 'someone'):
            self.assertNotIn(bad, out)
        self.assertIn('app.py', out)

    def test_long_input_is_fast(self):
        import time
        t = time.time()
        escalate.sanitize_block('a1' * 20000 + '@' * 20000)
        self.assertLess(time.time() - t, 2)

    def test_report_goes_out_sanitized(self):
        escalate.report('c-one', 'parse', 'failed 404 on 192.0.2.7',
                        fields={'message': 'cannot open /data/netmon.db for 192.0.2.7 after 12s'},
                        fixture=('t.txt', 'ssh pi@192.0.2.7\nmac aa:bb:cc:dd:ee:ff'))
        text = json.dumps(self.fake.requests[0]['body'])
        for bad in ('192.0.2', 'aa:bb', '/data/', 'pi@'):
            self.assertNotIn(bad, text)
        self.assertEqual(self.fake.requests[0]['body']['signal'], 'failed-404-on-ip')

    def test_token_never_logged(self):
        with mock.patch('sys.stderr') as err, mock.patch('sys.stdout') as out:
            escalate.report('c-one', 'parse', 'sig')
            self.fake.statuses.append(500)
            escalate.report('c-one', 'parse', 'sig2')
        printed = ''.join(str(c) for c in err.write.call_args_list + out.write.call_args_list)
        self.assertNotIn(TOKEN, printed)


class Rules(Base):
    def test_disabled_without_all_three_variables(self):
        for name in ('ESCALATION_QUEUE_URL', 'ESCALATION_QUEUE_TOKEN', 'ESCALATION_REPO'):
            with mock.patch.dict(os.environ):
                del os.environ[name]
                self.assertFalse(escalate.enabled())
                self.assertFalse(escalate.report('c-one', 'parse', 'sig'))
        self.assertEqual(self.fake.requests, [])

    def test_one_post_per_fingerprint_per_hour_count_keeps_growing(self):
        for _ in range(5):
            escalate.report('c-one', 'parse', 'sig')
        self.assertEqual(len(self.fake.requests), 1)
        self.assertEqual(self.state()[self.fake.requests[0]['body']['fingerprint']]['count'], 5)
        later = escalate.time.time() + 3601
        with mock.patch.object(escalate.time, 'time', return_value=later):
            escalate.report('c-one', 'parse', 'sig')
        self.assertEqual(len(self.fake.requests), 2)
        self.assertEqual(self.fake.requests[1]['body']['count'], 6)
        escalate.report('c-one', 'parse', 'other')   # a different fingerprint is its own slot
        self.assertEqual(len(self.fake.requests), 3)

    def test_422_is_never_resent(self):
        self.fake.statuses.append(422)
        escalate.report('c-one', 'parse', 'sig')
        later = escalate.time.time() + 10 * 3600
        with mock.patch.object(escalate.time, 'time', return_value=later):
            escalate.report('c-one', 'parse', 'sig')
        self.assertEqual(len(self.fake.requests), 1)
        escalate.reset_for_tests()                   # even after a restart
        with mock.patch.object(escalate.time, 'time', return_value=later + 10 * 3600):
            escalate.report('c-one', 'parse', 'sig')
        self.assertEqual(len(self.fake.requests), 1)

    def test_5xx_is_retried_once_then_tried_again_later(self):
        self.fake.statuses[:] = [503, 503]
        escalate.report('c-one', 'parse', 'sig')
        self.assertEqual(len(self.fake.requests), 2)
        escalate.report('c-one', 'parse', 'sig')     # too soon after the failure
        self.assertEqual(len(self.fake.requests), 2)
        later = escalate.time.time() + 301
        with mock.patch.object(escalate.time, 'time', return_value=later):
            escalate.report('c-one', 'parse', 'sig')
        self.assertEqual(len(self.fake.requests), 3)

    def test_5xx_then_ok_on_the_retry(self):
        self.fake.statuses[:] = [500]
        escalate.report('c-one', 'parse', 'sig')
        self.assertEqual(len(self.fake.requests), 2)
        escalate.report('c-one', 'parse', 'sig')
        self.assertEqual(len(self.fake.requests), 2)  # sent: now an hour apart

    def test_other_4xx_is_not_retried(self):
        self.fake.statuses[:] = [400]
        escalate.report('c-one', 'parse', 'sig')
        self.assertEqual(len(self.fake.requests), 1)

    def test_timeout_is_five_seconds(self):
        seen = {}

        def fake_open(req, timeout=None):
            seen['t'] = timeout
            raise OSError('down')

        with mock.patch.object(escalate._OPENER, 'open', fake_open):
            escalate.report('c-one', 'parse', 'sig')
        self.assertEqual(seen['t'], 5)

    def test_network_error_is_retried_then_swallowed(self):
        calls = []

        def boom(req, timeout=None):
            calls.append(1)
            raise OSError('refused')

        with mock.patch.object(escalate._OPENER, 'open', boom):
            self.assertTrue(escalate.report('c-one', 'parse', 'sig'))
        self.assertEqual(len(calls), 2)

    def test_never_raises(self):
        with mock.patch.object(escalate, '_post', side_effect=RuntimeError('x')):
            self.assertTrue(escalate.report('c-one', 'parse', 'sig') in (True, False))
        with mock.patch.object(escalate, '_cfg', side_effect=RuntimeError('x')):
            self.assertFalse(escalate.report('c-one', 'parse', 'sig'))
        with mock.patch.dict(os.environ, {'ESCALATION_STATE_FILE': '/nonexistent-dir/x/s.json'}):
            escalate.reset_for_tests()
            escalate.report('c-one', 'parse', 'sig')
        self.assertFalse(escalate.report('c-one', 'parse', object()) is None)
        self.assertFalse(escalate.report_exception('c-one', 'app/x.py', 'f', None) is None)

    def test_does_not_block_the_caller(self):
        # without the inline patch the send runs on its own thread
        for p in self.patches:
            p.stop()
        started = threading.Event()
        release = threading.Event()

        def slow(url, token, body):
            started.set()
            release.wait(5)
            return 200

        with mock.patch.object(escalate, '_post', slow):
            t0 = escalate.time.monotonic()
            self.assertTrue(escalate.report('c-one', 'parse', 'sig'))
            self.assertLess(escalate.time.monotonic() - t0, 1)
            self.assertTrue(started.wait(5))
            release.set()
        for p in self.patches:
            p.start()

    def test_state_survives_a_restart(self):
        escalate.report('c-one', 'parse', 'sig')
        escalate.report('c-one', 'parse', 'sig')
        fp = self.fake.requests[0]['body']['fingerprint']
        escalate.reset_for_tests()
        escalate.report('c-one', 'parse', 'sig')
        self.assertEqual(len(self.fake.requests), 1)     # still inside the hour
        st = self.state()[fp]
        self.assertEqual(st['count'], 3)
        self.assertRegex(st['first_day'], r'\A\d{4}-\d{2}-\d{2}\Z')
        self.assertLess(self.fake.requests[0]['body']['first_day'], st['first_day'] + 'z')
        self.assertEqual(oct(os.stat(os.environ['ESCALATION_STATE_FILE']).st_mode & 0o777), '0o600')


class Loops(Base):
    def run_loop(self, step, rounds):
        state = {'n': 0}
        pauses = []

        def sleep(s):
            pauses.append(s)
            state['n'] += 1

        escalate.guarded_loop('starlink-collector', 'app/starlink_collector.py', '_sample', step, interval=30,
                              running=lambda: state['n'] < rounds, sleep=sleep)
        return pauses

    def test_crashing_loop_survives_and_reports_once(self):
        import sqlite3

        def step():
            raise sqlite3.OperationalError('database is locked')

        pauses = self.run_loop(step, 6)
        self.assertEqual(pauses, [30, 60, 120, 240, 300, 300])
        self.assertEqual(len(self.fake.requests), 1)
        b = self.fake.requests[0]['body']
        self.assertEqual((b['component'], b['error_class'], b['signal']),
                         ('starlink-collector', 'logic', 'operationalerror-sample'))
        self.assertEqual(b['pointer'], {'files': ['app/starlink_collector.py'], 'fn': '_sample'})
        self.assertIn('database is locked', b['fixture']['text'])
        self.assertEqual(self.state()[b['fingerprint']]['count'], 6)

    def test_backoff_is_capped_and_resets_after_a_good_pass(self):
        calls = {'n': 0}

        def step():
            calls['n'] += 1
            if calls['n'] != 3:
                raise ValueError('x')

        pauses = self.run_loop(step, 5)
        self.assertEqual(pauses, [30, 60, 30, 30, 60])

    def test_healthy_loop_never_reports(self):
        self.assertEqual(self.run_loop(lambda: None, 3), [30, 30, 30])
        self.assertEqual(self.fake.requests, [])

    def test_starlink_loop_is_guarded(self):
        starlink_collector._running = True
        n = {'i': 0}

        def sample():
            n['i'] += 1
            if n['i'] >= 3:
                starlink_collector._running = False
            raise RuntimeError('boom')

        with mock.patch.object(starlink_collector, '_sample', sample):
            starlink_collector._loop()
        self.assertEqual(n['i'], 3)
        self.assertEqual(len(self.fake.requests), 1)


    def test_flows_loop_is_guarded_and_waits_a_full_interval(self):
        from app import fw_flows_collector as ffc
        ffc._running = True
        pauses = []

        def sleep(s):
            pauses.append(s)
            if len(pauses) >= 2:
                ffc._running = False

        with mock.patch.object(ffc, '_collect', side_effect=RuntimeError('boom')), \
                mock.patch.object(escalate.time, 'sleep', sleep), mock.patch('traceback.print_exc'):
            ffc._loop()
        self.assertEqual(pauses, [300, 300])
        self.assertEqual(self.fake.requests[0]['body']['component'], 'fw-flows-collector')

    def test_fw_collector_poll_once_reports_without_the_key(self):
        from app import fw_collector
        with mock.patch.object(fw_collector.fw, 'available', return_value=True), \
                mock.patch.object(fw_collector, '_sync_devices', side_effect=KeyError('some-device')):
            fw_collector.poll_once()
        b = self.fake.requests[0]['body']
        self.assertEqual((b['component'], b['signal']), ('fw-collector', 'keyerror-sync-devices'))
        self.assertNotIn('some-device', json.dumps(b))

    def test_collector_safe_jobs_report(self):
        from app import collector
        with mock.patch.object(collector.cloudflare_api, 'poll_once', side_effect=ValueError('x')), \
                mock.patch.object(collector.db, 'aggregate_hourly', side_effect=ValueError('x')), \
                mock.patch('traceback.print_exc'):
            collector._safe_cf_edge_poll()
            collector._safe_aggregate()
        got = sorted((r['body']['component'], r['body']['pointer']['fn']) for r in self.fake.requests)
        self.assertEqual(got, [('cf-edge', '_safe_cf_edge_poll'), ('collector', '_safe_aggregate')])


class FirewallaHooks(Base):
    def setUp(self):
        super().setUp()
        firewalla._flow_problem_logged_at = 0.0
        firewalla._no_flow_api = False

    def flows(self, data):
        with mock.patch.object(firewalla, '_ssh_curl', return_value=data), mock.patch('builtins.print'):
            return firewalla.get_flows(0, 1)

    def test_flow_http_error_is_schema(self):
        self.flows({'message': 'server error', 'error': {'status': 500}})
        b = self.fake.requests[0]['body']
        self.assertEqual((b['component'], b['error_class'], b['signal']), ('firewalla-flow', 'schema', 'flow-http-500'))

    def test_no_flow_api_is_asked_once_and_not_reported(self):
        with mock.patch.object(firewalla, '_ssh_curl', return_value={'message': 'Not Found', 'error': {'status': 404}}) as curl, mock.patch('builtins.print'):
            self.assertEqual((firewalla.get_flows(0, 1), firewalla.get_flows(0, 1)), ([], []))
        self.assertEqual(curl.call_count, 1)
        self.assertEqual(self.fake.requests, [])

    def test_changed_shape_is_schema(self):
        self.flows({'rows': []})
        self.assertEqual(self.fake.requests[0]['body']['signal'], 'flow-no-flows-key')

    def test_good_flows_and_empty_list_report_nothing(self):
        self.flows({'flows': []})
        self.flows({'flows': [{'a': 1}]})
        self.assertEqual(self.fake.requests, [])

    def run_curl(self, **kw):
        res = mock.Mock(returncode=kw.get('rc', 0), stdout=kw.get('out', ''), stderr=kw.get('err', ''))
        with mock.patch.object(firewalla, '_ip', return_value='192.0.2.1'), \
                mock.patch.object(firewalla.subprocess, 'run', return_value=res), \
                mock.patch.object(firewalla, '_log_poll'):
            try:
                return firewalla._ssh_curl('/v1/flow?begin=1')
            except RuntimeError:
                return None

    def test_json_decode_failure_is_parse(self):
        self.run_curl(out='<html>')
        b = self.fake.requests[0]['body']
        self.assertEqual((b['component'], b['error_class'], b['signal']), ('firewalla-api', 'parse', 'json-decode-v1-flow'))

    def test_ssh_auth_failure_is_auth(self):
        self.run_curl(rc=255, err='pi@192.0.2.1: Permission denied (publickey).')
        b = self.fake.requests[0]['body']
        self.assertEqual((b['component'], b['error_class'], b['signal']), ('firewalla-ssh', 'auth', 'ssh-auth-failed'))
        self.assertNotIn('192', json.dumps(b))

    def test_other_ssh_errors_are_not_reported(self):
        self.run_curl(rc=255, err='ssh: connect to host: Connection refused')
        self.run_curl(rc=255, err='Connection timed out')
        self.assertEqual(self.fake.requests, [])


if __name__ == '__main__':
    unittest.main()
