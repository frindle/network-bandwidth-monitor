import sqlite3
import time
from unittest import mock

import pytest

import app.database as db


@pytest.fixture
def tmpdb(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'n.db'))
    monkeypatch.delenv('RETENTION_DAYS', raising=False)
    db.init_db()
    return db.DB_PATH


def _count(path, table):
    with sqlite3.connect(path) as c:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _seed(path, old_ts, new_ts):
    with sqlite3.connect(path) as c:
        for ts, ip in ((old_ts, '192.0.2.1'), (new_ts, '192.0.2.2')):
            c.execute("INSERT INTO conn_hourly (hour_ts,source_ip,iface,protocol,remote_ip,remote_port) "
                      "VALUES (?,?,?,'tcp',?,443)", (ts, ip, 'eth0', '198.51.100.1'))
            c.execute("INSERT INTO fw_conn_hourly (hour_ts,source_ip,remote_ip) VALUES (?,?,?)", (ts, ip, '198.51.100.1'))


def test_cleanup_prunes_old_hourly_rows(tmpdb):
    now = int(time.time())
    _seed(tmpdb, now - 100 * 86400, now - 86400)
    db.aggregate_hourly()
    assert _count(tmpdb, 'conn_hourly') == 1
    assert _count(tmpdb, 'fw_conn_hourly') == 1


def test_retention_overridable_by_env(tmpdb, monkeypatch):
    monkeypatch.setenv('RETENTION_DAYS', '200')
    now = int(time.time())
    _seed(tmpdb, now - 100 * 86400, now - 86400)
    db.aggregate_hourly()
    assert _count(tmpdb, 'conn_hourly') == 2


@pytest.fixture
def client(tmpdb):
    import app.collector as c, app.fw_collector as f, app.fw_flows_collector as ff, app.starlink_collector as s
    with mock.patch.object(c, 'start'), mock.patch.object(f, 'start'), \
         mock.patch.object(ff, 'start'), mock.patch.object(s, 'start'):
        import app.api as api
    return api.app.test_client()


def test_post_without_origin_rejected(client):
    assert client.post('/api/settings', json={}).status_code == 403


def test_post_cross_site_origin_rejected(client):
    r = client.post('/api/settings', json={}, headers={'Origin': 'http://evil.example.com'})
    assert r.status_code == 403


def test_post_same_origin_and_header_allowed(client):
    assert client.post('/api/settings', json={}, headers={'Origin': 'http://localhost'}).status_code == 200
    assert client.post('/api/settings', json={}, headers={'X-Requested-With': 'netmon'}).status_code == 200


def test_get_unaffected(client):
    assert client.get('/api/settings').status_code == 200


def test_debug_routes_404_unless_enabled(client, monkeypatch):
    monkeypatch.delenv('NETMON_DEBUG', raising=False)
    for p in ('/api/fw_debug', '/api/fw_flows_debug', '/api/fw_wan_debug', '/api/debug'):
        assert client.get(p).status_code == 404
    monkeypatch.setenv('NETMON_DEBUG', '1')
    with mock.patch('app.firewalla.get_devices', return_value=[]):
        assert client.get('/api/fw_debug').status_code == 200


def test_prune_batches_clear_large_backlog(tmpdb, monkeypatch):
    monkeypatch.setattr(db, '_PRUNE_BATCH', 10)
    now = int(time.time())
    with sqlite3.connect(tmpdb) as c:
        for i in range(35):
            c.execute("INSERT INTO conn_hourly (hour_ts,source_ip,iface,protocol,remote_ip,remote_port) "
                      "VALUES (?,?,?,'tcp',?,443)", (now - 200 * 86400 - i * 3600, '192.0.2.1', 'eth0', '198.51.100.1'))
        c.execute("INSERT INTO bw_raw (ts,iface,rx_rate,tx_rate) VALUES (?,?,1,1)", (now - 3 * 3600, 'eth0'))
    db.aggregate_hourly()
    assert _count(tmpdb, 'conn_hourly') == 0
    assert _count(tmpdb, 'bw_hourly') >= 1
