"""Whitelist watch for both WANs (lte-whitelist-v1, v1.2: band-flip reconnect).

During a mobile whitelist period the operator lets only approved (mostly Russian) services
through: Russian sites open, foreign TLS is reset right after the TCP connect. A data session
opened in that period can stay filtered after the period ends.
Ethernet can meet the same thing upstream: a router or an external modem on a mobile link.

Every few minutes the router-wan monitor checks several Russian and several foreign sites over
each WAN separately (that WAN's own DNS, sockets bound to its interface and address). A sample
looks like a whitelist when at least 3 of 4 Russian sites answer and at most 1 of 5 foreign ones
does; it looks normal when 3 or more foreign sites answer; anything else (outage, partial) counts
for neither. Three whitelist-like samples raise the warning, two normal ones clear it.

While the 4G warning stands the modem re-registers at most once per hour with a band flip (v1.2):
the bands of the cells in use (primary and secondary) go off, the modem registers and connects on
another band, then the saved band set comes back and the modem connects again. v1.0/v1.1 did a
disconnect plus detach (mmcli --disable) instead; on these modems and this network that never
replaced a filtered session (every recorded attempt 10-20 .. 11-09 "did not help"), while a band
change did each time (10-20 PC2/PC3, 11-09 PC3). The saved set goes to whitelist.json before the
change, so a crash, a monitor restart or a reboot halfway still gets it back on the next rounds,
unless someone set other bands meanwhile. Ethernet only warns: its mobile session, if any, lives
in another device.
"""
import concurrent.futures
import re
import socket
import ssl
import threading
import time
from time import gmtime, strftime

from wan_common import ROOT, active, atomic, event, locks, read, run
import wan_bands as bands
import wan_control as control
import wan_modem as modem
import wan_network as net

MARK = 'lte-whitelist-v1'
STATE = ROOT/'whitelist.json'
SPEEDTEST = ROOT/'speedtest.json'
WANS = ('ethernet', 'lte')
RU_TARGETS = (('ya.ru', '/robots.txt'), ('vk.com', '/robots.txt'), ('mail.ru', '/robots.txt'),
              ('www.gosuslugi.ru', '/robots.txt'))
FOREIGN_TARGETS = (('www.gstatic.com', '/generate_204'), ('github.com', '/robots.txt'),
                   ('www.wikipedia.org', '/robots.txt'), ('www.apple.com', '/robots.txt'),
                   ('www.cloudflare.com', '/cdn-cgi/trace'))
RU_NEEDED = 3            # Russian sites that must answer before blocked foreign ones mean anything
FOREIGN_WHITELIST = 1    # at most this many foreign sites answer in a whitelist-like sample
FOREIGN_NORMAL = 3       # at least this many foreign sites answer in a normal sample
RAISE_AFTER = 3          # whitelist-like samples in a row that raise the warning
CLEAR_AFTER = 2          # normal samples in a row that clear it
INTERVAL = 300           # seconds between samples
CONFIRM = 60             # sooner while a verdict is building up
AFTER_RECONNECT = 90     # first sample after a reconnect
FIRST = 60               # first sample after the monitor starts
RECONNECT_GAP = 3600     # at most one automatic 4G reconnect per hour
FLIP_REGISTER = 45       # registration wait on the other band and after the restore
TIMEOUT = 5
HISTORY = 10


def site(wan, cfg, host, urlpath):
    """One HTTPS request with a verified certificate over this WAN only. Returns (reachable, stage)."""
    try:
        address = net.resolve(wan, cfg, host, set())[0]
    except (OSError, ValueError, IndexError):
        return False, 'dns'
    try:
        raw = net.bound_socket(wan, cfg, timeout=TIMEOUT)
    except OSError:
        return False, 'socket'
    with raw:
        try:
            raw.connect((address, 443))
        except socket.timeout:
            return False, 'tcp timeout'
        except OSError:
            return False, 'tcp refused'
        try:
            with ssl.create_default_context().wrap_socket(raw, server_hostname=host) as sock:
                sock.sendall(('GET ' + urlpath + ' HTTP/1.1\r\nHost: ' + host +
                              '\r\nUser-Agent: Mozilla/5.0\r\nConnection: close\r\n\r\n').encode())
                header = sock.recv(1024).split(b'\r\n', 1)[0].split()
        except socket.timeout:
            return False, 'tls timeout'
        except ssl.SSLCertVerificationError:
            return False, 'tls certificate'
        except ConnectionResetError:
            return False, 'tls reset'
        except (OSError, ssl.SSLError):
            return False, 'tls failed'
    try:
        code = int(header[1])
    except (IndexError, ValueError):
        return False, 'http garbled'
    # Any answer inside a verified TLS session means the site is reachable; a 403 is still an answer.
    return True, 'ok' if 200 <= code < 400 else 'http %d' % code


def sample(wan, cfg):
    """All sites at once; about 2*TIMEOUT seconds at worst plus DNS."""
    targets = [('ru',) + t for t in RU_TARGETS] + [('foreign',) + t for t in FOREIGN_TARGETS]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets)) as pool:
        futures = [(group, host, pool.submit(site, wan, cfg, host, urlpath)) for group, host, urlpath in targets]
        results = []
        for group, host, future in futures:
            try:
                ok, stage = future.result(timeout=40)
            except Exception as exc:
                ok, stage = False, type(exc).__name__
            results.append({'group': group, 'host': host, 'ok': ok, 'stage': stage})
    ru = sum(r['ok'] for r in results if r['group'] == 'ru')
    foreign = sum(r['ok'] for r in results if r['group'] == 'foreign')
    return {'at': int(time.time()), 'ru_ok': ru, 'ru_total': len(RU_TARGETS), 'foreign_ok': foreign,
            'foreign_total': len(FOREIGN_TARGETS), 'verdict': verdict(ru, foreign), 'sites': results}


def verdict(ru_ok, foreign_ok):
    if ru_ok >= RU_NEEDED and foreign_ok <= FOREIGN_WHITELIST:
        return 'whitelist'
    if foreign_ok >= FOREIGN_NORMAL:
        return 'normal'
    return 'unclear'


class Tracker:
    """Pure state machine for one WAN; the clock and the samples come from outside (unit tests)."""

    def __init__(self, saved, now):
        self.state = 'unknown'
        self.bad = self.good = 0
        self.since = None
        self.last = None
        self.next_check = now + FIRST
        self.pending_result = False
        self.last_reconnect = saved.get('last_reconnect')
        self.history = list(saved.get('history') or [])[-HISTORY:]
        self.restore = saved.get('restore')  # v1.2: saved bands of a flip that has not finished

    def due(self, now):
        return now >= self.next_check

    def record(self, now, wall, result):
        self.last = result
        kind = result['verdict']
        if kind == 'whitelist':
            self.bad, self.good = self.bad + 1, 0
            if self.state != 'suspected' and self.bad >= RAISE_AFTER:
                self.state, self.since = 'suspected', int(wall)
        elif kind == 'normal':
            self.good, self.bad = self.good + 1, 0
            if self.state != 'suspected' or self.good >= CLEAR_AFTER:
                self.state, self.since = 'normal', None
        if self.pending_result and kind != 'unclear':
            self.pending_result = False
            if self.history:
                self.history[-1]['result'] = 'helped' if kind == 'normal' else 'did not help'
        building = (self.state != 'suspected' and self.bad) or (self.state == 'suspected' and self.good)
        self.next_check = now + (CONFIRM if building else INTERVAL)

    def reconnect_due(self, wall):
        if self.state != 'suspected' or self.restore:
            return False
        if self.last_reconnect is None:
            return True
        elapsed = wall - self.last_reconnect
        return elapsed >= RECONNECT_GAP or elapsed < -RECONNECT_GAP  # a clock set far back allows it

    def reconnected(self, now, wall, active_wan):
        self.last_reconnect = int(wall)
        self.history = (self.history + [{'at': int(wall), 'active_wan': active_wan,
                                         'ru': self.ratio('ru'), 'foreign': self.ratio('foreign')}])[-HISTORY:]
        self.pending_result = True
        self.bad = 0
        self.next_check = now + AFTER_RECONNECT

    def ratio(self, group):
        if not self.last:
            return ''
        return '%d/%d' % (self.last[group + '_ok'], self.last[group + '_total'])

    def status(self, reconnects):
        last = self.history[-1] if self.history else {}
        result = {'state': self.state, 'since': self.since, 'ru': self.ratio('ru'), 'foreign': self.ratio('foreign'),
                  'checked_at': (self.last or {}).get('at'), 'samples': {'whitelist': self.bad, 'normal': self.good},
                  'sites': [r['host'] + ' ' + r['stage'] for r in (self.last or {}).get('sites', [])],
                  'auto_reconnect': reconnects}
        if reconnects:
            result.update(last_reconnect=self.last_reconnect, last_result=last.get('result'))
            if last.get('method'):
                result['last_method'] = last['method']
            if self.restore:
                result['restore_pending'] = True
            if self.state == 'suspected':
                result['next_reconnect'] = (None if self.last_reconnect is None
                                            else int(self.last_reconnect + RECONNECT_GAP))
        return result


_trackers = {}
_workers = {}
_done = {}
_lock = threading.Lock()
_restore_error = {'text': None}


def _run(wan, cfg):
    try:
        result = sample(wan, cfg)
    except Exception as exc:
        result = {'error': str(exc)[:200]}
    with _lock:
        _done[wan] = result


def busy_elsewhere():
    """A 4G speed test or a WAN transaction must not lose its bearer under it."""
    test = read(SPEEDTEST, {})
    if test.get('status') == 'running' and time.time() - test.get('started_at', 0) < 900:
        return True
    return control.busy()


def save():
    tracker = _trackers['lte']
    state = {'last_reconnect': tracker.last_reconnect, 'history': tracker.history}
    if tracker.restore:
        state['restore'] = tracker.restore
    atomic(STATE, {'lte': state})


def serving_bands(cells):
    """LTE bands of the cells in use, primary first: ['eutran-3', 'eutran-7']."""
    names = []
    for cell in [cells.get('primary') or {}, *(cells.get('scells') or [])]:
        match = re.fullmatch(r'B([0-9]+)', str(cell.get('band', '')))
        if match and 'eutran-' + match[1] not in names:
            names.append('eutran-' + match[1])
    return names


def cells_text(cells):
    """'B3/122 + B7/403' (band/PCI) for the journal and the history."""
    parts = [str(c['band']) + ('/' + str(c['pci']) if c.get('pci') else '')
             for c in [cells.get('primary') or {}, *(cells.get('scells') or [])] if c.get('band')]
    return ' + '.join(parts) or '?'


def flip_plan(before, serving):
    """(off, keep): the serving bands go off, or only the primary one when that would leave no LTE
    band. None when no LTE band would remain (a one-band set) or the serving band is unknown."""
    for off in (serving, serving[:1]):
        off = [b for b in off if b in before]
        keep = [b for b in before if b not in off]
        if off and any(b.startswith('eutran-') for b in keep):
            return off, keep
    return None


def restore_bands(tracker, wait=True):
    """Put the saved bands back unless the modem or its bands changed meanwhile, then forget them.
    Raises while ModemManager cannot do it (the record stays for the next round)."""
    saved = tracker.restore
    if not saved:
        return 'nothing to restore'
    obj, data, supported, current = bands.modem_bands(bands.wait_modem(FLIP_REGISTER) if wait else None)
    if bands.modem_key(data) != saved.get('key'):
        result = 'not restored: another modem'
    elif set(current) == set(saved['bands']):
        result = 'already back'
    elif set(current) != set(saved['keep']):
        result = 'not restored: bands were changed meanwhile'
    else:
        try:
            modem.disconnect()
        except Exception:
            pass  # not connected
        bands.set_current(obj, saved['bands'])
        result = 'restored'
    tracker.restore = None
    save()
    return result


def flip(tracker):
    """The 4G re-register (v1.2), under the router locks: the serving bands off, register and connect
    on another band, the saved set back, connect again. Returns the details for the history; raises
    only when the saved bands are not back (tracker.restore stays set, step() retries)."""
    started = time.monotonic()
    obj, data, supported, before = bands.modem_bands()
    cells = bands.serving()
    plan = flip_plan(before, serving_bands(cells))
    if not plan:
        try:
            modem.disconnect()
        except Exception:
            pass
        run(['mmcli', '-m', obj, '--disable'], timeout=60)  # nothing to flip: the v1.1 detach
        return {'method': 'detach', 'cells_before': cells_text(cells)}
    off, keep = plan
    tracker.restore = {'bands': before, 'keep': keep, 'key': bands.modem_key(data), 'at': int(time.time())}
    save()
    details = {'method': 'band flip', 'off': '+'.join(bands.short(b) for b in off), 'cells_before': cells_text(cells),
               'changed': False}
    try:
        try:
            modem.disconnect()
        except Exception:
            pass  # not connected; the band change re-registers the modem anyway
        bands.set_current(obj, keep)
        details['changed'] = True
        time.sleep(bands.SETTLE_SECONDS)
        bands.wait_registered(FLIP_REGISTER)
        details['via_ip'] = modem.ensure()[1]['address']  # a data session on the other band
        details['via'] = cells_text(bands.serving())
    except Exception as exc:
        details['via'] = 'failed: ' + str(exc)[:100]
    details['restore'] = restore_bands(tracker)
    try:
        time.sleep(bands.SETTLE_SECONDS)
        bands.wait_registered(FLIP_REGISTER)
        details['ip'] = modem.ensure()[1]['address']
        details['cells_after'] = cells_text(bands.serving())
    except Exception as exc:
        details['cells_after'] = 'reconnect pending: ' + str(exc)[:80]  # the monitor reconnects it
    details['took'] = round(time.monotonic() - started)
    return details


def describe(details):
    if details.get('error'):
        return 'band flip failed: ' + details['error']
    if details.get('method') != 'band flip':
        return '%s (cells %s)' % (details.get('method'), details.get('cells_before'))
    return 'band flip, %s off: %s -> %s -> %s (bands %s), %s s' % (
        details.get('off'), details.get('cells_before'), details.get('via'), details.get('cells_after'),
        details.get('restore'), details.get('took'))


def reconnect(tracker, now, wall):
    wan = active().get('wan')
    with locks():
        if busy_elsewhere():
            return
        tracker.last_reconnect = int(wall)  # saved with the restore record: no reconnect storm after a crash
        try:
            details = flip(tracker)
        except Exception as exc:
            details = {'method': 'band flip', 'error': str(exc)[:150]}
    tracker.reconnected(time.monotonic(), time.time(), wan)
    tracker.history[-1].update(details)
    save()
    found = 'possible mobile whitelist (Russian sites %s, foreign %s)' % (tracker.ratio('ru'), tracker.ratio('foreign'))
    if details.get('error'):
        message = '4G modem re-register failed (%s): %s%s' % (
            found, details['error'][:120], '; restoring the saved bands' if tracker.restore else '')
    elif details.get('off') and not details.get('changed'):
        message = '4G modem re-register did not run (%s): %s' % (found, details.get('via', '')[:120])
    elif details.get('off'):
        message = '4G modem re-registered (%s off for a moment): %s; new data session' % (details['off'], found)
    else:
        message = '4G modem re-registered: %s; new data session' % found
    event(message, ok=not details.get('error') and details.get('changed', True))
    print('whitelist: ' + message + ' · ' + describe(details) + (' · 4G was the active WAN' if wan == 'lte' else ''),
          flush=True)


def finish_restore(tracker):
    """A flip that did not finish (crash, restart, reboot, ModemManager error): retry every round."""
    if busy_elsewhere():
        return
    try:
        with locks():
            result = restore_bands(tracker, wait=False)
    except BlockingIOError:
        return
    except Exception as exc:
        text = str(exc)[:150]
        if text != _restore_error['text']:
            _restore_error['text'] = text
            print('whitelist: saved 4G bands not back yet (' + text + '); retrying', flush=True)
        return
    _restore_error['text'] = None
    print('whitelist: saved 4G bands after an unfinished band flip: ' + result, flush=True)
    if result == 'restored':
        event('4G bands restored after an unfinished whitelist reconnect', ok=True)


def step(wan, cfg, now, wall):
    if wan not in _trackers:
        _trackers[wan] = Tracker(read(STATE, {}).get(wan, {}) if wan == 'lte' else {}, now)
    tracker = _trackers[wan]
    if wan == 'lte' and tracker.restore:
        finish_restore(tracker)
    with _lock:
        result = _done.pop(wan, None)
    if result and 'verdict' in result:
        before = tracker.state
        tracker.record(now, wall, result)
        if tracker.state != before and 'unknown' not in (before, tracker.state):
            print('whitelist: %s %s -> %s (Russian %s, foreign %s) %s' % (
                wan, before, tracker.state, tracker.ratio('ru'), tracker.ratio('foreign'),
                ', '.join(r['host'] + ' ' + r['stage'] for r in result['sites'] if not r['ok'])), flush=True)
            if before == 'suspected' and tracker.state == 'normal':
                # v1.1: the panel's WAN card shows this until the next action; PCs run UTC, the user reads MSK
                event('%s: whitelist lifted %s MSK (Russian sites %s, foreign %s)' % (
                    '4G' if wan == 'lte' else 'Ethernet', strftime('%d.%m %H:%M', gmtime(int(wall) + 3 * 3600)),
                    tracker.ratio('ru'), tracker.ratio('foreign')), ok=True)
    elif result:
        tracker.next_check = now + INTERVAL
    running = wan in _workers and _workers[wan].is_alive()
    usable = bool(cfg and cfg.get('interface') and cfg.get('address'))
    if wan == 'lte' and tracker.reconnect_due(wall) and not running and usable and not busy_elsewhere():
        try:
            reconnect(tracker, now, wall)
        except BlockingIOError:
            pass  # an operation owns the router; next round
        except Exception as exc:
            tracker.next_check = now + INTERVAL
            tracker.last_reconnect = int(wall)  # do not retry a failing reconnect every round
            save()
            print('whitelist: 4G reconnect failed: ' + str(exc)[:200], flush=True)
    elif usable and not running and tracker.due(now) and not control.busy():
        tracker.next_check = now + INTERVAL  # replaced once the sample arrives
        _workers[wan] = threading.Thread(target=_run, args=(wan, dict(cfg)), name='whitelist-' + wan, daemon=True)
        _workers[wan].start()
    return tracker.status(wan == 'lte')


def tick(configs):
    """Called by the monitor once per round with {'ethernet': cfg, 'lte': cfg} (None when down).
    Never raises; a failure shows as that WAN's state 'error'."""
    now, wall = time.monotonic(), time.time()
    result = {}
    for wan in WANS:
        try:
            result[wan] = step(wan, configs.get(wan), now, wall)
        except Exception as exc:
            result[wan] = {'state': 'error', 'error': str(exc)[:200]}
    return result
