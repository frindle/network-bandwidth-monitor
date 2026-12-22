import pytest

import app.database as db
import app.wan_probe as wp


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'n.db'))
    monkeypatch.delenv('WAN_TARGETS', raising=False)
    monkeypatch.delenv('WAN_INTERVAL_S', raising=False)
    monkeypatch.setattr(wp, '_fails', 0)
    monkeypatch.setattr(wp, '_first_fail_ts', None)
    db.init_db()


def run(seq, t0=1_000_000, step=15):
    """seq: list of per-probe results; each is an RTT (both targets answer) or None (both fail)."""
    for i, r in enumerate(seq):
        wp.probe_once(lambda host, r=r: r, now=t0 + i * step)


def test_outage_after_three_failures_and_recovery():
    run([10.0, None, None])
    assert wp.summary(now=1_000_100)['state'] == 'up'          # only 2 failures so far
    run([None], t0=1_000_030)
    s = wp.summary(now=1_000_100)
    assert s['state'] == 'down'
    assert s['outages'][0]['start_ts'] == 1_000_015            # first failing probe
    wp.probe_once(lambda h: 12.0, now=1_000_075)
    s = wp.summary(now=1_000_100)
    assert s['state'] == 'up'
    assert s['outages'][0]['end_ts'] == 1_000_075 and s['outages'][0]['duration_s'] == 60


def test_one_target_up_is_not_an_outage():
    for i in range(5):
        wp.probe_once(lambda h: None if h == '1.1.1.1' else 9.0, now=1_000_000 + i * 15)
    s = wp.summary(now=1_000_100)
    assert s['state'] == 'up' and s['outages'] == []
    assert s['loss_pct_24h'] == 50.0


def test_jitter_and_loss():
    seq = iter([10.0, 14.0, None, 10.0])
    for i in range(4):
        r = next(seq)
        wp.probe_once(lambda h, r=r: r, now=1_000_000 + i * 15)
    s = wp.summary(now=1_000_100)
    assert s['loss_pct_24h'] == 25.0
    assert s['jitter_ms'] == 4.0


def test_targets_validated_and_configurable(monkeypatch):
    assert wp.targets() == ['1.1.1.1', '9.9.9.9']
    monkeypatch.setenv('WAN_TARGETS', '192.0.2.1, bad;host,198.51.100.2')
    assert wp.targets() == ['192.0.2.1', '198.51.100.2']
    monkeypatch.setenv('WAN_INTERVAL_S', '1')
    assert wp.interval_s() == 5


def test_metrics_line():
    from app.metrics import render_line_protocol
    run([10.0])
    out = render_line_protocol({}, {}, {}, wp.summary(now=1_000_100))
    assert out == 'netmon_wan_probe,window=24h up=1i,loss_pct=0.0,jitter_ms=0.0,avg_rtt_ms=10.0,outages=0i'
