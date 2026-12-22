"""Telegraf metrics exporter for netmon.

Emits InfluxDB line protocol for the shared TIG stack (inputs.http). All
measurements are namespaced netmon_* so they never collide with ev_* /
ollama_* series in the shared store.
"""
import time

from flask import Blueprint, Response

bp = Blueprint('metrics', __name__)


def _esc_tag(v):
    """Escape a line-protocol tag value: space, comma and equals."""
    return str(v).replace('\\', '\\\\').replace(' ', '\\ ').replace(',', '\\,').replace('=', '\\=')


def _rate_lines(measurement, rates):
    out = []
    for iface, r in (rates or {}).items():
        rx = float(r.get('rx', 0.0))
        tx = float(r.get('tx', 0.0))
        out.append('{m},iface={i} rx_rate={rx},tx_rate={tx}'.format(
            m=measurement, i=_esc_tag(iface), rx=rx, tx=tx))
    return out


def render_line_protocol(interface_rates, wan_rates, poll, wan_probe=None):
    lines = []
    lines += _rate_lines('netmon_interface', interface_rates)
    lines += _rate_lines('netmon_wan', wan_rates)
    if poll:
        sr = float(poll.get('success_rate') or 0.0)
        al = float(poll.get('avg_latency_ms') or 0.0)
        fa = int(poll.get('failures') or 0)
        lines.append(
            'netmon_fw_poll,window=24h success_rate={sr},avg_latency_ms={al},failures={fa}i'.format(
                sr=sr, al=al, fa=fa))
    if wan_probe and wan_probe['state'] != 'unknown':   # no probe row yet: emit nothing, like fw_poll
        lines.append(
            'netmon_wan_probe,window=24h up={up}i,loss_pct={l},jitter_ms={j},avg_rtt_ms={r},outages={o}i'.format(
                up=0 if wan_probe['state'] == 'down' else 1, l=float(wan_probe['loss_pct_24h']),
                j=float(wan_probe['jitter_ms']), r=float(wan_probe['avg_rtt_ms']), o=len(wan_probe['outages'])))
    return '\n'.join(lines)


@bp.route('/api/metrics')
def metrics():
    import app.collector as collector
    import app.database as db
    interface_rates = collector.current_rates()
    wan_rates = {}
    try:
        poll = db.query_fw_poll_summary(int(time.time()) - 86400)
    except Exception:
        poll = {}
    try:
        import app.wan_probe as wan_probe
        wan = wan_probe.summary()
    except Exception:
        wan = None
    return Response(render_line_protocol(interface_rates, wan_rates, poll, wan),
                    mimetype='text/plain')
