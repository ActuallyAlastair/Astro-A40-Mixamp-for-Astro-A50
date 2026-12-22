"""The part of MixAmp Control that touches hardware: live control, measuring, the USB dial.
It runs in its own process, so drawing in the window can never delay the volume control.
Talks to the window in JSON lines: events out on stdout, commands in on stdin.
It stops when the window goes away.
"""
import sys, os, json, time, re, threading, subprocess, zipfile, shutil, types
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
OUT = sys.stdout                       # the pipe to the window; nothing else may print to it
sys.stdout = open(os.devnull, 'w', encoding='utf-8')
import mixamp_engine as m

LOGFILE = m.ROOT / 'status.log'
_out = threading.Lock()


def emit(kind, **data):
    data['t'] = kind
    try:
        with _out:
            OUT.write(json.dumps(data, default=float) + '\n'); OUT.flush()
    except (OSError, ValueError):
        pass                           # the window has gone; the main loop sees the closed pipe


def log(msg):
    msg = str(msg)
    emit('log', text=msg)
    try:
        if LOGFILE.exists() and LOGFILE.stat().st_size > 1_000_000: LOGFILE.replace(LOGFILE.with_name('status-old.log'))
        with LOGFILE.open('a', encoding='utf-8') as f:
            f.write(time.strftime('%d %b %H:%M:%S ') + msg + '\n')
    except OSError:
        pass


def com_init():
    try:
        import comtypes
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
    except Exception:
        pass


# ---------------------------------------------------------------- nobody here
class Away:
    """An open sound stream stops Windows going to sleep, and the test tones are one. So once the PC has been
    locked and silent for 20 seconds the tones rest, and Windows can sleep the way it is set to. Unlocking, or
    any sound, brings them back. If Windows gives no clear answer, that counts as somebody being here."""
    WAIT = 20.
    def __init__(self):
        self.since = None; self.seen = False; self.on = False; self.at = 0.; self.meters = None; self.wts = None; self.told = False

    def locked(self):
        """True, False, or None when Windows does not say."""
        if os.name != 'nt': return None
        import ctypes
        from ctypes import wintypes
        if self.wts is None:
            w = ctypes.WinDLL('wtsapi32'); w.WTSFreeMemory.argtypes = [ctypes.c_void_p]
            w.WTSQuerySessionInformationW.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
            self.wts = w
        w = self.wts; buf = ctypes.POINTER(ctypes.c_int32)(); n = wintypes.DWORD()
        if not w.WTSQuerySessionInformationW(None, 0xFFFFFFFF, 25, ctypes.byref(buf), ctypes.byref(n)): return None
        try: return self.flag(buf[0], buf[4]) if n.value >= 20 else None
        finally: w.WTSFreeMemory(buf)

    @staticmethod
    def flag(level, state):                      # WTSINFOEXW: level, padding, session, connection, lock state
        return {0: True, 1: False}.get(state) if level == 1 else None

    def silent(self):
        if self.meters is None:
            from pycaw.pycaw import IAudioMeterInformation
            w = m.win_api(); got = []
            for _, name, dev in m.render_devices(w):
                if 'mixamp' in name.casefold(): continue             # those carry the tones
                raw = dev.Activate(IAudioMeterInformation._iid_, w['CLSCTX_ALL'], None); m._COM.append(raw)
                got.append(w['cast'](raw, w['POINTER'](IAudioMeterInformation))); m._COM.append(got[-1])
            self.meters = got
        return bool(self.meters) and all(x.GetPeakValue() < 1e-4 for x in self.meters)

    def check(self, now):
        quiet = False
        try:
            lock = self.locked()
            if lock is False: self.seen = True; self.meters = None
            quiet = lock is True and self.seen and self.silent()
        except Exception as e:
            if not self.told: self.told = True; log(f'Could not tell whether the PC is locked ({e}). The tones stay on.')
        if not quiet: self.since = None
        elif self.since is None: self.since = now
        self.on = quiet and now - self.since >= self.WAIT; self.at = now

    def run(self):                               # its own thread, so a slow answer never holds up the dial
        com_init()
        while True: self.check(time.monotonic()); time.sleep(.5 if self.on else 1.)

    def __call__(self): return self.on and time.monotonic() - self.at < 5.


# ---------------------------------------------------------------- the speaker plug
class Plug:
    """PS5 mode by itself. The speakers leave the front jack: on. They come back: off. Only the moment of
    moving counts, so the USB dial and the switch in the window always have the last word.
    The plug has to stay out (or in) for a moment, and Windows' sound has to be running, so that waking up
    or a driver restart is not taken for a plug."""
    OUT, IN, CALM = .5, .6, 3.
    def __init__(self, engine): self.engine = engine; self.was = None; self.new = None; self.t = 0.; self.steady = 0.; self.last = None; self.id = None; self.stamp = None

    def speakers(self):
        try: t = m.MODES.stat().st_mtime
        except OSError: return None
        if t != self.stamp:
            self.stamp = t; new = json.loads(m.MODES.read_text())['speakers']
            self.id = new['id'] if 'realtek' in new['name'].casefold() else None   # only a jack can say this
            self.was = None
        return self.id

    @staticmethod
    def moved():
        try: return m.PS5.read_text().strip() == 'auto'
        except OSError: return False

    def look(self, now, state, sound):
        """state: 1 plugged in, 8 or 4 not. sound: Line In, on the same chip, is running. Returns 'on', 'off' or None."""
        gap = self.last is not None and now - self.last > 3.; self.last = now
        side = {1: 'in', 8: 'out', 4: 'out'}.get(state); ps5 = m.PS5.exists()
        if gap or side is None: self.was = None; return None          # the PC was asleep, or no answer: start afresh
        if self.was is None:                                          # 'auto' in the file: the plug was out, so its being in is news
            self.was = 'out' if ps5 and side == 'in' and self.moved() else side; self.new = side; self.t = self.steady = now
            return None
        if ps5 and side == self.was == 'out' and now - self.t > 1. and not self.moved(): m.PS5.write_text('auto')
        if side != self.new: self.new = side; self.t = now
        if side == self.was: return None
        if side == 'out' and not ps5 and not sound: self.t = now; return None   # the whole chip is away, not the plug
        if now - self.t < (self.OUT if side == 'out' else self.IN): return None
        calm = self.t - self.steady >= self.CALM; self.was = side; self.steady = now
        if side == 'out' and not ps5 and calm: return 'on'
        if side == 'in' and ps5: return 'off'
        return None

    def run(self):
        com_init()
        while True:
            time.sleep(.2)
            try:
                i = self.speakers()
                if i is None or self.engine.state != 'running': self.was = None; self.last = None; continue
                a = m.CURRENT.get('audio'); now = time.monotonic(); sound = a is not None and a.latest is not None and m.monotonic() - a.latest[0] < .3
                do = self.look(now, m.output_state(i), sound)
                if do == 'on': m.PS5.write_text('auto'); log('Speakers unplugged from the PC: PS5 mode on.')
                elif do == 'off': m.PS5.unlink(missing_ok=True); self.engine.auto_off = now; log('Speakers back in the PC: PS5 mode off.')
            except Exception as e:
                log(f'Speaker plug check: {e}'); time.sleep(5)


# ---------------------------------------------------------------- what is wrong
class Trouble:
    """One plain word for what stops the dial, once it has lasted long enough to matter."""
    HOLD = dict(mixamp=6., linein=5., voice=12., format=2., cable=1., tones=.5, a50=0., level=2.)
    def __init__(self): self.code = None; self.since = 0.; self.level = None; self.want = 50; self.next = 0.; self.t0 = time.monotonic(); self.last = self.t0; self.vol = None

    @staticmethod
    def of(text):
        """The engine's reason for pausing, in one word."""
        f = re.search(r'Found (\d+) and (\d+)', text)
        if f: return 'mixamp' if f[1] == '0' else 'linein' if f[2] == '0' else None
        if 'Recalibrate' in text or 'measure again' in text or '--measure' in text: return 'format'
        return 'voice' if 'still starting' in text else None

    def pick(self, now, st, state, ps5):
        if now - self.last > 5.: self.t0 = now                        # just woke up: give everything time to come back
        self.last = now; mode = st.get('mode'); code = None
        if state == 'running' and not ps5:
            if mode == 'paused': code = self.of(str(st.get('msg') or ''))
            elif mode in ('headset', 'speakers'):
                code = st.get('trouble')
                if self.level is not None and abs(self.level - self.want) > 1: code = 'level'
        if code != self.code: self.code = code; self.since = now
        if code is None or now - self.since < self.HOLD[code] or now - self.t0 < 15.: return None
        return code


# ---------------------------------------------------------------- engine threads
class Engine:
    """Runs live control (or PS5 mode) in a worker thread; measurement in another."""
    def __init__(self):
        self.stop = threading.Event()
        self.thread = None
        self.state = 'stopped'          # stopped | running | measuring
        self.answer = threading.Event()
        self.cancel = False
        m.HALT = types.SimpleNamespace(exists=lambda: self.stop.is_set() or self.cancel)
        self.away = Away(); m.REST = self.away; self.auto_off = -99.

    # live control ------------------------------------------------------------
    def start(self):
        if self.thread and self.thread.is_alive(): return
        self.stop.clear(); self.cancel = False
        self.state = 'running'
        self.thread = threading.Thread(target=self._live, daemon=True); self.thread.start()

    def halt(self, wait=4.):
        self.stop.set(); self.answer.set()
        if self.thread: self.thread.join(wait)
        self.state = 'stopped'
        m.STATUS.update(mode='stopped', msg='Stopped', level=None)

    def _live(self):
        com_init()
        journal = m.Journal(); tries = 0; opened = 0.
        while not self.stop.is_set():
            if m.PS5.exists():
                m.ps5_wait(self.stop.is_set, m.STATUS); m.AFTER_PS5[0] = time.monotonic()
                continue
            try:
                cal = m.load()
            except Exception as e:
                m.STATUS.update(mode='setup', msg='The dials have not been measured yet.', level=None)
                log(f'Not started: {e}')
                self.state = 'stopped'; return
            dual = bool(cal.get('dual') and m.MODES.exists())
            if cal.get('dual') and not m.MODES.exists():
                log('Headset only until the outputs are picked ("Pick outputs").')
            a = m.Audio(journal); end = None
            try:
                a.open(cal, dual=dual); opened = time.monotonic()
                end = m.live(a, cal)
                if end not in ('ps5', 'rest'): break
            except Exception as e:
                m.STATUS.update(mode='paused', msg=f'Paused: {e}', level=None, gap=False, trouble=None)
                tries = 1 if opened and time.monotonic() - opened > 30 else tries + 1; opened = 0.
                wait = min(4, tries)                 # after a hiccup come straight back; if it stays away, ask less often
                log(f'Paused: {e}. Trying again in {wait} s.')
                self.stop.wait(wait)
            finally:
                a.close(); m.CURRENT.clear()
                if hasattr(m.sd, '_terminate') and hasattr(m.sd, '_initialize'):
                    try: m.sd._terminate(); m.sd._initialize()
                    except Exception: pass
            if end == 'rest':
                log('PC locked and silent: tones resting, so it can sleep.')
                m.STATUS.update(mode='rest', msg='Resting while the PC is locked.', level=None)
                while self.away() and not self.stop.is_set() and not m.PS5.exists(): self.stop.wait(.3)
                log('Tones back on.')
        try: journal.save()
        except Exception: pass
        self.state = 'stopped'

    # measurement ---------------------------------------------------------------
    def measure(self):
        self.halt()
        self.cancel = False; self.stop.clear()
        self.state = 'measuring'
        def prompt(text, theta=None):
            self.answer.clear()
            emit('prompt', text=text, theta=theta)
            while not self.answer.wait(.1):
                if self.cancel: break
            if self.cancel: raise KeyboardInterrupt()
            return ''
        m.prompt = prompt
        def run():
            com_init()
            ok = False
            try:
                try: old = m.load_auto()
                except Exception: old = None
                a = m.Audio(m.Journal())
                try: ok = m.measure(a, old) is not None
                finally: a.close()
            except KeyboardInterrupt:
                log('Measurement cancelled. Your saved profile is unchanged.')
            except Exception as e:
                log(f'Measurement stopped: {e}')
            self.state = 'stopped'
            emit('measured', ok=ok)
        self.thread = threading.Thread(target=run, daemon=True); self.thread.start()


# ---------------------------------------------------------------- USB dial helper
class Knob:
    """Starts knob.ps1 (the USB dial's proven gesture code) and restarts it if it stops."""
    def __init__(self):
        self.proc = None; self.last = 0.; self.note = 'USB dial: starting'
        self.ready = m.ROOT / 'knob-ready.txt'; self.err = m.ROOT / 'knob-error.txt'

    def tick(self):
        if os.name != 'nt': self.note = 'USB dial: Windows only'; return
        if self.proc and self.proc.poll() is None:
            if self.ready.exists(): self.note = 'USB dial: ready (turn right = PS5 on, left = off)'
            return
        if self.proc is not None:
            msg = self.err.read_text(errors='ignore').strip() if self.err.exists() else 'stopped'
            self.note = 'USB dial: ' + ('old dial controller still running. Run Install.cmd again.' if 'previous' in msg else msg)
            self.proc = None
        if time.time() - self.last < 10: return
        self.last = time.time()
        for f in (self.ready, self.err): f.unlink(missing_ok=True)
        exe = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'
        args = [str(exe), '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass',
                '-File', str(HERE / 'knob.ps1'), '-Flag', str(m.PS5), '-Ready', str(self.ready), '-ErrFile', str(self.err)]
        try:
            self.proc = subprocess.Popen(args, creationflags=0x08000000)   # no console window
            self.note = 'USB dial: starting'
        except OSError as e:
            self.note = f'USB dial: could not start ({e})'

    def close(self):
        if self.proc and self.proc.poll() is None:
            try: self.proc.terminate()
            except OSError: pass


# ---------------------------------------------------------------- the host
def interp(x, pts):
    if x <= pts[0][0]: return pts[0][1]
    for (a, u), (b, w) in zip(pts, pts[1:]):
        if x <= b: return u + (w - u) * (x - a) / max(b - a, 1e-9)
    return pts[-1][1]


class Host:
    def __init__(self):
        self.engine = Engine(); self.knob = Knob(); self.cal = None; self.done = False; self.trouble = Trouble(); self.plug = Plug(self.engine)

    # -- what the window draws
    def reading(self):
        """(side, big dial position in hours after 9 o'clock). None where there is no clear reading."""
        a = m.CURRENT.get('audio'); cal = m.CURRENT.get('cal')
        if a is None or cal is None: return None, None
        det = a.detector; side = getattr(det, 'mode', 'headset')
        d = det.g if side == 'headset' and hasattr(det, 'g') else det.v if hasattr(det, 'v') else det
        att = getattr(d, 'att', None)
        if att is None: return side, None
        k = cal['dual']['voice'] if side == 'speakers' else cal
        return side, interp(float(att), sorted(zip(k['knot_att'], k['knot_theta'])))

    def telemetry(self):
        last = object(); shown = None; slow = 0.; wait = held = False; side_was = None
        while not self.done:
            time.sleep(.01)
            try:
                side, th = self.reading()
                if (side, th is None) != (last if isinstance(last, tuple) else None) or (th is not None and abs(th - shown) >= .004):
                    last = (side, th is None); shown = th
                    emit('dial', side=side, th=None if th is None else round(th, 4))
                now = time.monotonic()
                st = dict(m.STATUS); msg = str(st.get('msg') or '')
                if st.get('mode') != side_was: wait = held = False; side_was = st.get('mode')
                if 'olding' not in msg:          # "holding": a short gap in the readings, nothing has changed hands
                    held = bool(re.fullmatch(r'(A50|Speakers) \d+%', msg)); wait = 'take over' in msg or 'match' in msg
                level = st.get('level'); pct = re.search(r'(\d+)%', msg)
                if level is None and pct and st.get('mode') in ('headset', 'speakers'): level = 21 * int(pct[1]) / 100
                key = dict(mode=st.get('mode'), msg=msg, level=level, state=self.engine.state, ps5=m.PS5.exists() if now >= slow else self.ps5,
                           held=held, wait=wait, gap=bool(st.get('gap')) and held, trouble=self.trouble.pick(now, st, self.engine.state, self.ps5),
                           line=[self.trouble.level, self.trouble.want], auto=now - self.engine.auto_off < 3., knob=self.knob.note)
                if now >= slow: slow = now + .05
                self.ps5 = key['ps5']
                if key != getattr(self, 'sent', None):
                    self.sent = key; emit('state', **key)
            except Exception:
                time.sleep(.1)         # the engine is opening or closing

    def ticker(self):
        while not self.done:
            try: self.knob.tick()
            except Exception as e: self.knob.note = f'USB dial: {e}'
            time.sleep(.5)

    def levels(self):
        """Has something moved the Line In level since the dials were measured? Looked at, never changed."""
        com_init(); vol = None
        while not self.done:
            try:
                if vol is None: vol = m.capture_volume()
                self.trouble.want = (self.cal or {}).get('line_in_level') or 50
                self.trouble.level = None if vol is None else round(100 * float(vol.GetMasterVolumeLevelScalar()))
            except Exception: vol = None; self.trouble.level = None
            time.sleep(5. if vol is not None else 30.)

    # -- set-up
    def refresh(self):
        try: self.cal = m.load_angle()
        except Exception as e:
            self.cal = None; log(str(e)); m.STATUS.update(mode='setup', msg=str(e), level=None)

    def check(self):
        items = []; prof = None; cal = self.cal
        if cal:
            th = sorted(zip(cal['knot_theta'], cal['knot_level']))
            prof = dict(headset=[[a, b] for a, b in th])
            t = f"Headset: 0 at {m.clock(th[0][0])}, full at {m.clock(th[-1][0])}."
            if cal.get('dual'):
                v = cal['dual']['voice']
                prof['speakers'] = [[a, b] for a, b in sorted(zip(v['knot_theta'], v['knot_level']))]
                t += f" Speakers: 0 at {m.clock(v['theta_lo'])}, full at {m.clock(v['theta_hi'])}."
            items.append(['ok', f"Dials measured {cal.get('created', '')}".strip(), t])
        else:
            items.append(['bad', 'Dials not measured', 'Press Measure the dials. It takes about 3 minutes.'])
        outs = None
        if m.MODES.exists():
            c = json.loads(m.MODES.read_text()); outs = dict(headset=c['headset']['name'], speakers=c['speakers']['name'])
            items.append(['ok', 'Outputs picked', f"{outs['headset']} and {outs['speakers']}."])
        else:
            items.append(['bad', 'Outputs not picked', 'Speaker mode needs them. Pick both below.'])
        lvl = m.line_in_level(); want = (cal or {}).get('line_in_level') or 50
        if lvl is None: items.append(['warn', 'Line In level unknown', 'Windows did not report it.'])
        elif abs(lvl - want) <= 1: items.append(['ok', f'Line In level {lvl}', 'Same as when the dials were measured.'])
        else: items.append(['warn', f'Line In level is {lvl}, not {want}', f'Set it back to {want}, or measure again.'])
        emit('setup', items=items, profile=prof, outputs=outs)

    def devices(self):
        devs = m.render_devices(m.win_api())
        return [(i, n) for i, n, _ in devs if 'mixamp' not in n.casefold()]

    # -- commands
    def do(self, c):
        k = c['c']; e = self.engine
        if k == 'start':
            if e.state == 'stopped': self.refresh(); e.start()
        elif k == 'stop':
            if e.state == 'running': e.halt()
        elif k == 'ps5':
            if c['on']: m.PS5.write_text('on')
            else: m.PS5.unlink(missing_ok=True)
            if e.state == 'stopped' and self.cal: e.start()
        elif k == 'measure':
            if e.state != 'measuring': m.PS5.unlink(missing_ok=True); e.measure()
        elif k == 'answer': e.answer.set()
        elif k == 'cancel': e.cancel = True; e.answer.set()
        elif k == 'after':                       # a measurement ended
            self.refresh(); self.check()
            if self.cal: e.start()
        elif k == 'check': self.check()
        elif k == 'devices': emit('devices', names=[n for _, n in self.devices()])
        elif k == 'outputs':
            ids = {n: i for i, n in self.devices()}
            m.MODES.write_text(json.dumps({s: dict(id=ids[c[s]], name=c[s]) for s in ('headset', 'speakers')}, indent=1))
            log(f"Outputs saved: headset = {c['headset']}; speakers = {c['speakers']}."); self.check()
            if e.state == 'running': e.halt(); e.start()
        elif k == 'backup':
            with zipfile.ZipFile(c['path'], 'w', zipfile.ZIP_DEFLATED) as z:
                for f in sorted(m.ROOT.glob('*.json')) + sorted(HERE.glob('MixAmp-Measure-*.json')): z.write(f, f.name)
            emit('note', text='Backup saved. The measurements only fit this PC and MixAmp.')
        elif k == 'restore':
            with zipfile.ZipFile(c['path']) as z:
                names = [n for n in z.namelist() if n.endswith('.json') and '/' not in n and '\\' not in n]
                if not names: raise ValueError('that zip has no MixAmp data in it')
                keep = m.ROOT / ('before-restore-' + time.strftime('%Y%m%d-%H%M%S')); keep.mkdir(parents=True, exist_ok=True)
                for f in m.ROOT.glob('*.json'): shutil.copy2(f, keep / f.name)
                e.halt()
                for n in names: (HERE if n.startswith('MixAmp-Measure-') else m.ROOT).joinpath(n).write_bytes(z.read(n))
            log(f"Restored from {c['path']}. Previous files kept in {keep.name}.")
            self.refresh(); self.check(); emit('note', text='Data restored.')
            if self.cal: e.start()

    def alone(self):
        """Only one thing may set the volume. True once nothing else holds the lock."""
        if os.name != 'nt': return True
        import ctypes
        k = ctypes.WinDLL('kernel32', use_last_error=True); k.CreateMutexW.restype = ctypes.c_void_p
        k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]; k.CloseHandle.argtypes = [ctypes.c_void_p]
        for _ in range(16):                      # a copy that is closing gets 8 seconds
            h = k.CreateMutexW(None, 0, r'Local\MixAmpKnobController'); taken = ctypes.get_last_error() == 183
            if h and not taken: self.lock = h; return True
            if h: k.CloseHandle(h)
            time.sleep(.5)
        return False

    def run(self):
        m.ROOT.mkdir(parents=True, exist_ok=True)
        m.log = log
        if not self.alone(): emit('fatal', text='The old MixAmp script is still open. Close it, then open this app again.'); return
        try: m.deps(True)
        except Exception as e:
            emit('fatal', text=f'A part is missing ({e}). Run Install.cmd again.'); return
        com_init(); self.ps5 = m.PS5.exists(); log('App started.')
        self.refresh(); self.check()
        if self.cal: self.engine.start()
        for f in (self.telemetry, self.ticker, self.engine.away.run, self.plug.run, self.levels): threading.Thread(target=f, daemon=True).start()
        for line in sys.stdin:                   # ends when the window closes the pipe or dies
            try:
                c = json.loads(line)
                if c.get('c') == 'quit': break
                self.do(c)
            except Exception as e:
                log(f'Problem: {e}'); emit('note', text=f'That did not work: {e}', bad=True)
        self.done = True
        self.engine.cancel = True; self.engine.halt(); self.knob.close()


if __name__ == '__main__':
    Host().run()
    os._exit(0)
