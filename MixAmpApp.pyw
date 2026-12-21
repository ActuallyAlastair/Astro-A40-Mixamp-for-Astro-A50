"""MixAmp Control: the MixAmp's big dial as the volume knob for the A50 and the AIWA speakers.
One window by the clock. Holds the live control, the guided measurement, the output choice,
PS5 mode and the USB dial. Data stays in %LOCALAPPDATA%\\KnobController\\MixAmpA50.
"""
import sys, os, json, time, math, queue, threading, subprocess, zipfile, shutil, types, ctypes
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mixamp_engine as m

APP = 'MixAmp Control'
BG = '#f3f3f3'; INK = '#202020'; MUTED = '#6b6b6b'; GREEN = '#2e9e4f'; BLUE = '#2f6fb5'
RED = '#d62828'; DEAD = '#cfcfcf'; FACE = '#9b9b9b'; AMBER = '#c77700'
UI = queue.Queue()
LOGFILE = m.ROOT / 'status.log'


def log(msg):
    msg = str(msg)
    UI.put(('log', msg))
    try:
        with LOGFILE.open('a', encoding='utf-8') as f:
            f.write(time.strftime('%H:%M:%S ') + msg + '\n')
    except OSError:
        pass


def com_init():
    try:
        import comtypes
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
    except Exception:
        pass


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
        journal = m.Journal()
        while not self.stop.is_set():
            if m.PS5.exists():
                m.ps5_wait(self.stop.is_set, m.STATUS)
                continue
            try:
                cal = m.load()
            except Exception as e:
                m.STATUS.update(mode='setup', msg='No measured profile yet. Press "Measure the dials".', level=None)
                log(f'Not started: {e}')
                self.state = 'stopped'; return
            dual = bool(cal.get('dual') and m.MODES.exists())
            if cal.get('dual') and not m.MODES.exists():
                log('Headset only until the outputs are picked ("Pick outputs").')
            a = m.Audio(journal)
            try:
                a.open(cal, dual=dual)
                if m.live(a, cal) != 'ps5': break
            except Exception as e:
                m.STATUS.update(mode='paused', msg=f'Paused: {e}', level=None)
                log(f'Paused: {e}. Retrying in 4 seconds.')
                self.stop.wait(4)
            finally:
                a.close(); m.CURRENT.clear()
                if hasattr(m.sd, '_terminate') and hasattr(m.sd, '_initialize'):
                    try: m.sd._terminate(); m.sd._initialize()
                    except Exception: pass
        try: journal.save()
        except Exception: pass
        self.state = 'stopped'

    # measurement ---------------------------------------------------------------
    def measure(self, done):
        self.halt()
        self.cancel = False; self.stop.clear()
        self.state = 'measuring'
        def prompt(text, theta=None):
            self.answer.clear()
            UI.put(('prompt', text, theta))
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
            UI.put(('measured', ok))
            done(ok)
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


# ---------------------------------------------------------------- on-screen popup
class Overlay:
    """A Caps-Lock-style popup over everything: shows a line for a moment, then fades.
    Never takes focus (games keep the keyboard) and lets clicks pass through."""
    def __init__(self, root):
        self.root = root; self.top = tk.Toplevel(root); self.job = None
        t = self.top
        t.overrideredirect(True); t.configure(bg='#1e1e1e')
        try: t.attributes('-topmost', True); t.attributes('-alpha', 0.0)
        except tk.TclError: pass
        self.lbl = tk.Label(t, text='', font=('Segoe UI Semibold', 20), fg='white', bg='#1e1e1e', padx=28, pady=14)
        self.lbl.pack()
        t.update_idletasks()
        self.hwnd = None
        if os.name == 'nt':
            try:
                u = ctypes.windll.user32
                self.hwnd = u.GetParent(t.winfo_id()) or t.winfo_id()
                GWL_EXSTYLE = -20
                ex = u.GetWindowLongW(self.hwnd, GWL_EXSTYLE)
                u.SetWindowLongW(self.hwnd, GWL_EXSTYLE, ex | 0x80000 | 0x20 | 0x80 | 0x8000000)  # layered, click-through, tool, no-activate
            except Exception:
                self.hwnd = None

    def show(self, text, colour='#2f6fb5', secs=1.6):
        t = self.top
        self.lbl.config(text=text, bg=colour); t.configure(bg=colour)
        t.update_idletasks()
        w, h = t.winfo_reqwidth(), t.winfo_reqheight()
        x = (t.winfo_screenwidth() - w) // 2; y = t.winfo_screenheight() - h - 140
        t.geometry(f'{w}x{h}+{x}+{y}')
        if self.hwnd:
            try: ctypes.windll.user32.SetWindowPos(self.hwnd, -1, x, y, w, h, 0x10 | 0x40)   # topmost, no activate, show
            except Exception: pass
        try: t.attributes('-alpha', 0.92)
        except tk.TclError: pass
        if self.job: self.root.after_cancel(self.job)
        self.job = self.root.after(int(secs * 1000), lambda: self.fade(0.92))

    def fade(self, a):
        a -= 0.08
        try: self.top.attributes('-alpha', max(a, 0.0))
        except tk.TclError: return
        self.job = self.root.after(30, lambda: self.fade(a)) if a > 0 else None


# ---------------------------------------------------------------- the window
def hours_to_deg(h):            # dial position in hours clockwise from 9 o'clock -> Tk degrees
    return 180. - 30. * h


class AppWindow:
    def __init__(self, root, background=False):
        self.root = root; self.engine = Engine(); self.knob = Knob()
        self.target = None; self.small_target = None; self.prompting = False
        root.title(APP); root.configure(bg=BG); root.geometry('1060x640'); root.minsize(980, 620)
        root.protocol('WM_DELETE_WINDOW', self.hide)
        self.font = ('Segoe UI', 10); self.big = ('Segoe UI Semibold', 22); self.mid = ('Segoe UI Semibold', 13)
        style = ttk.Style(root)
        try: style.theme_use('vista' if os.name == 'nt' else 'clam')
        except tk.TclError: pass

        left = tk.Frame(root, bg=BG); left.pack(side='left', fill='y', padx=(14, 6), pady=12)
        self.cv = tk.Canvas(left, width=380, height=600, bg=BG, highlightthickness=0); self.cv.pack()
        right = tk.Frame(root, bg=BG); right.pack(side='left', fill='both', expand=True, padx=(6, 14), pady=12)

        self.mode_lbl = tk.Label(right, text='', font=self.big, bg=BG, fg=INK, anchor='w'); self.mode_lbl.pack(fill='x')
        self.msg_lbl = tk.Label(right, text='', font=self.mid, bg=BG, fg=MUTED, anchor='w', justify='left', wraplength=540)
        self.msg_lbl.pack(fill='x', pady=(2, 8))

        # prompt area (measurement)
        self.prompt_box = tk.Frame(right, bg='#fff7e6', highlightbackground=AMBER, highlightthickness=1)
        self.prompt_lbl = tk.Label(self.prompt_box, text='', font=self.mid, bg='#fff7e6', fg=INK, justify='left', wraplength=520, anchor='w')
        self.prompt_lbl.pack(fill='x', padx=12, pady=(10, 6))
        pb = tk.Frame(self.prompt_box, bg='#fff7e6'); pb.pack(fill='x', padx=12, pady=(0, 10))
        ttk.Button(pb, text='Done  (Enter)', command=self.answer).pack(side='left')
        ttk.Button(pb, text='Cancel measurement', command=self.cancel_measure).pack(side='left', padx=8)
        root.bind('<Return>', lambda e: self.answer())

        bar = tk.Frame(right, bg=BG); bar.pack(fill='x', pady=(0, 8))
        self.run_btn = ttk.Button(bar, text='Stop', command=self.toggle_run); self.run_btn.pack(side='left')
        self.ps5_btn = ttk.Button(bar, text='PS5 mode: off', command=self.toggle_ps5); self.ps5_btn.pack(side='left', padx=6)
        ttk.Button(bar, text='Measure the dials', command=self.measure).pack(side='left')
        ttk.Button(bar, text='Pick outputs', command=self.pick_outputs).pack(side='left', padx=6)
        ttk.Button(bar, text='Set-up guide', command=self.guide).pack(side='left')
        bar2 = tk.Frame(right, bg=BG); bar2.pack(fill='x', pady=(0, 8))
        ttk.Button(bar2, text='Check set-up', command=self.check).pack(side='left')
        ttk.Button(bar2, text='Back up my data', command=self.backup).pack(side='left', padx=6)
        ttk.Button(bar2, text='Restore data', command=self.restore).pack(side='left')
        ttk.Button(bar2, text='Quit', command=self.quit).pack(side='right')

        self.checks = tk.Label(right, text='', font=self.font, bg=BG, fg=INK, justify='left', anchor='nw', wraplength=600)
        self.checks.pack(fill='x', pady=(0, 6))
        tk.Label(right, text='Log', font=('Segoe UI Semibold', 10), bg=BG, fg=MUTED, anchor='w').pack(fill='x')
        self.logbox = tk.Text(right, height=10, font=('Consolas', 9), bg='white', fg=INK, relief='flat', wrap='word')
        self.logbox.pack(fill='both', expand=True)

        self.tray = None; self.make_tray()
        self.osd = Overlay(root); self.seen_ps5 = m.PS5.exists(); self.seen_mode = None
        self.cal = None; self.refresh_profile()
        self.check()
        if self.cal: self.engine.start()
        else: self.guide()
        if background and self.tray: root.withdraw()
        root.after(50, self.pump); root.after(120, self.draw_loop); root.after(500, self.slow_loop)

    # ------------------------------------------------------------ tray
    def make_tray(self):
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception:
            return
        try:
            img = Image.open(HERE / 'mixamp.png')
        except OSError:
            img = Image.new('RGBA', (64, 64), (0, 0, 0, 0)); d = ImageDraw.Draw(img)
            d.ellipse((4, 4, 60, 60), fill=(155, 155, 155, 255), outline=(40, 40, 40, 255), width=4)
            d.line((32, 32, 46, 14), fill=(20, 20, 20, 255), width=6)
        menu = pystray.Menu(pystray.MenuItem('Open', lambda *_: UI.put(('show',)), default=True),
                            pystray.MenuItem('PS5 mode', lambda *_: UI.put(('ps5',)), checked=lambda *_: m.PS5.exists()),
                            pystray.MenuItem('Quit', lambda *_: UI.put(('quit',))))
        self.tray = pystray.Icon('mixamp', img, APP, menu)
        try: self.tray.run_detached()
        except Exception: self.tray = None

    def hide(self):
        if self.tray: self.root.withdraw()
        else: self.root.iconify()

    def show(self):
        self.root.deiconify(); self.root.lift(); self.root.focus_force()

    def quit(self):
        self.engine.cancel = True; self.engine.halt(); self.knob.close()
        if self.tray:
            try: self.tray.stop()
            except Exception: pass
        self.root.destroy()
        os._exit(0)

    # ------------------------------------------------------------ loops
    def pump(self):
        try:
            while True:
                ev = UI.get_nowait()
                if ev[0] == 'log':
                    self.logbox.insert('end', ev[1] + '\n'); self.logbox.see('end')
                    if int(self.logbox.index('end-1c').split('.')[0]) > 800: self.logbox.delete('1.0', '200.0')
                elif ev[0] == 'prompt': self.show_prompt(ev[1], ev[2])
                elif ev[0] == 'measured': self.after_measure(ev[1])
                elif ev[0] == 'show': self.show()
                elif ev[0] == 'ps5': self.toggle_ps5()
                elif ev[0] == 'quit': self.quit(); return
        except queue.Empty:
            pass
        self.root.after(50, self.pump)

    def slow_loop(self):
        self.knob.tick()
        self.update_labels()
        self.root.after(500, self.slow_loop)

    def popups(self):
        ps5 = m.PS5.exists()
        if ps5 != self.seen_ps5:
            self.seen_ps5 = ps5
            self.osd.show('PS5 mode ON  ·  tones off' if ps5 else 'PS5 mode OFF  ·  tones on', BLUE if ps5 else '#444444')
        mode = m.STATUS.get('mode') if self.engine.state == 'running' and not ps5 else None
        if mode in ('headset', 'speakers') and mode != self.seen_mode:
            if self.seen_mode in ('headset', 'speakers'):
                self.osd.show('Headset (A50)' if mode == 'headset' else 'Speakers', GREEN if mode == 'headset' else BLUE)
            self.seen_mode = mode

    def draw_loop(self):
        try: self.popups()
        except Exception: pass
        try: self.draw()
        except Exception as e: self.cv.delete('all'); self.cv.create_text(190, 300, text=f'drawing error: {e}')
        self.root.after(120, self.draw_loop)

    # ------------------------------------------------------------ status
    def refresh_profile(self):
        try: self.cal = m.load_angle()
        except Exception as e:
            self.cal = None; log(f'{e}')
            m.STATUS.update(mode='setup', msg=str(e), level=None)

    def update_labels(self):
        st = m.STATUS; mode = st.get('mode')
        if self.engine.state == 'measuring':
            self.mode_lbl.config(text='Measuring the dials', fg=AMBER)
        elif m.PS5.exists():
            self.mode_lbl.config(text='PS5 mode', fg=BLUE)
            self.msg_lbl.config(text='Tones off. Speakers on the MixAmp headphone jack: the big dial is their volume.\n'
                                     'To go back: put the PC cable back in the MixAmp jack, then turn the USB dial left.')
        elif self.engine.state == 'stopped':
            self.mode_lbl.config(text='Stopped' if self.cal else 'Set-up needed', fg=MUTED)
            self.msg_lbl.config(text=st.get('msg', '') if mode == 'setup' else
                                ('Press Start.' if self.cal else 'Follow the set-up guide, then press "Measure the dials".'))
        else:
            lvl = st.get('level'); pct = '' if lvl is None else f'  {round(100 * lvl / 21)}%'
            name = {'headset': 'Headset (A50)', 'speakers': 'Speakers (AIWA)', 'paused': 'Paused',
                    'ps5': 'PS5 mode'}.get(mode, 'Starting')
            self.mode_lbl.config(text=name + pct, fg=GREEN if mode == 'headset' else BLUE if mode == 'speakers' else MUTED)
            import re
            msg = st.get('msg', '')
            self.msg_lbl.config(text='' if re.fullmatch(r'(A50|Speakers) \d+%', msg or '') else msg)
        self.run_btn.config(text='Stop' if self.engine.state == 'running' else 'Start')
        self.ps5_btn.config(text='PS5 mode: on' if m.PS5.exists() else 'PS5 mode: off')
        lines = self.check_lines + [self.knob.note]
        self.checks.config(text='\n'.join(lines))

    def check(self):
        lines = []
        if self.cal:
            th = sorted(zip(self.cal['knot_theta'], self.cal['knot_level']))
            t = f"Profile from {self.cal.get('created', '?')}: headset 0 at {m.clock(th[0][0])}, full at {m.clock(th[-1][0])}"
            if self.cal.get('dual'):
                v = self.cal['dual']['voice']; t += f"; speakers 0 at {m.clock(v['theta_lo'])}, full at {m.clock(v['theta_hi'])}"
            lines.append('✓ ' + t)
        else:
            lines.append('✗ No measured profile yet')
        if m.MODES.exists():
            c = json.loads(m.MODES.read_text()); lines.append(f"✓ Outputs: headset = {c['headset']['name']}, speakers = {c['speakers']['name']}")
        else:
            lines.append('✗ Outputs not picked (needed for speaker mode)')
        lvl = m.line_in_level(); want = (self.cal or {}).get('line_in_level') or 50
        if lvl is None: lines.append('? Line In level: could not read it')
        elif abs(lvl - want) <= 1: lines.append(f'✓ Line In level {lvl} (measured at {want})')
        else: lines.append(f'⚠ Line In level is {lvl}; it was {want} when measured. Set it back, or measure again.')
        self.check_lines = lines
        self.update_labels() if hasattr(self, 'knob') else None

    # ------------------------------------------------------------ actions
    def toggle_run(self):
        if self.engine.state == 'running': self.engine.halt()
        elif self.engine.state == 'stopped':
            self.refresh_profile(); self.engine.start()

    def toggle_ps5(self):
        try:
            if m.PS5.exists(): m.PS5.unlink()
            else: m.PS5.write_text('on')
        except OSError as e:
            messagebox.showerror(APP, str(e))
        if self.engine.state == 'stopped' and self.cal: self.engine.start()

    def measure(self):
        if self.engine.state == 'measuring': return
        if m.PS5.exists(): m.PS5.unlink()
        if not messagebox.askokcancel(APP, 'Measure both dials now? About 3 minutes.\n\n'
                                           'Check first: Line In level as before, EQ and Dolby untouched, nothing in AUX.\n'
                                           'The app tells you where to put each dial. Press Done (or Enter) after each step.'):
            return
        self.logbox.insert('end', '\n'); self.engine.measure(lambda ok: None)

    def show_prompt(self, text, theta):
        self.prompting = True
        self.target = None; self.small_target = None
        if isinstance(theta, tuple): self.target, self.small_target = theta
        elif isinstance(theta, str): self.small_target = theta
        elif theta is not None: self.target = float(theta)
        import re
        clean = re.sub(r',?\s*(then )?[Pp]ress Enter\.?', '', text).strip().rstrip(',.').strip() + '.'
        self.prompt_lbl.config(text=clean + '\nThen press Done (or Enter).')
        self.prompt_box.pack(fill='x', pady=(0, 10), after=self.msg_lbl)
        self.show()

    def answer(self):
        if not self.prompting: return
        self.prompting = False; self.prompt_box.pack_forget()
        self.target = None; self.small_target = None
        self.engine.answer.set()

    def cancel_measure(self):
        self.engine.cancel = True; self.engine.answer.set()
        self.prompting = False; self.prompt_box.pack_forget(); self.target = self.small_target = None

    def after_measure(self, ok):
        self.prompting = False; self.prompt_box.pack_forget(); self.target = self.small_target = None
        self.refresh_profile(); self.check()
        if ok and self.cal and self.cal.get('dual') and not m.MODES.exists(): self.pick_outputs()
        if self.cal: self.engine.start()

    def pick_outputs(self):
        try:
            devs = m.render_devices(m.win_api())
        except Exception as e:
            messagebox.showerror(APP, f'Could not list the playback devices: {e}'); return
        names = [n for _, n, _ in devs]
        bad = [n for n in names if 'mixamp' in n.casefold()]
        good = [n for n in names if n not in bad]
        w = tk.Toplevel(self.root); w.title('Pick outputs'); w.configure(bg=BG); w.transient(self.root); w.grab_set()
        tk.Label(w, text='Headset mode plays on:', bg=BG, font=self.font).grid(row=0, column=0, sticky='w', padx=12, pady=(12, 2))
        h = ttk.Combobox(w, values=good, width=52, state='readonly'); h.grid(row=1, column=0, padx=12)
        tk.Label(w, text='Speaker mode plays on (front headphone jack):', bg=BG, font=self.font).grid(row=2, column=0, sticky='w', padx=12, pady=(10, 2))
        s = ttk.Combobox(w, values=good, width=52, state='readonly'); s.grid(row=3, column=0, padx=12)
        cur = json.loads(m.MODES.read_text()) if m.MODES.exists() else {}
        def pre(box, key, guess):
            name = cur.get(key, {}).get('name')
            if name in good: box.set(name); return
            for g in guess:
                hit = [n for n in good if g in n]
                if hit: box.set(hit[0]); return
        pre(h, 'headset', ['A50 Game', 'A50']); pre(s, 'speakers', ['Speakers (Realtek'])
        tk.Label(w, text='MixAmp devices are hidden on purpose: the MixAmp only carries the measuring tones.',
                 bg=BG, fg=MUTED, font=('Segoe UI', 9)).grid(row=4, column=0, sticky='w', padx=12, pady=(8, 0))
        def save():
            if not h.get() or not s.get() or h.get() == s.get():
                messagebox.showerror(APP, 'Pick two different outputs.', parent=w); return
            ids = {n: i for i, n, _ in devs}
            cfg = dict(headset=dict(id=ids[h.get()], name=h.get()), speakers=dict(id=ids[s.get()], name=s.get()))
            m.MODES.write_text(json.dumps(cfg, indent=1)); log(f"Outputs saved: headset = {h.get()}; speakers = {s.get()}.")
            w.destroy(); self.check()
            if self.engine.state == 'running': self.engine.halt(); self.engine.start()
        ttk.Button(w, text='Save', command=save).grid(row=5, column=0, sticky='e', padx=12, pady=12)

    def backup(self):
        path = filedialog.asksaveasfilename(title='Save backup', defaultextension='.zip',
                                            initialfile=f"MixAmp-Backup-{time.strftime('%Y%m%d')}.zip", filetypes=[('Zip', '*.zip')])
        if not path: return
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
            for f in sorted(m.ROOT.glob('*.json')) + sorted(HERE.glob('MixAmp-Measure-*.json')):
                z.write(f, f.name)
        messagebox.showinfo(APP, f'Saved {path}.\nThe profile only fits this PC and MixAmp. On a new PC, measure again.')

    def restore(self):
        path = filedialog.askopenfilename(title='Restore backup', filetypes=[('Zip', '*.zip')])
        if not path: return
        keep = m.ROOT / ('before-restore-' + time.strftime('%Y%m%d-%H%M%S')); keep.mkdir(parents=True, exist_ok=True)
        for f in m.ROOT.glob('*.json'): shutil.copy2(f, keep / f.name)
        self.engine.halt()
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.endswith('.json') and '/' not in n and '\\' not in n:
                    (HERE if n.startswith('MixAmp-Measure-') else m.ROOT).joinpath(n).write_bytes(z.read(n))
        log(f'Restored from {path}. Previous files kept in {keep.name}.')
        self.refresh_profile(); self.check()
        if self.cal: self.engine.start()

    def guide(self):
        w = tk.Toplevel(self.root); w.title('Set-up guide'); w.configure(bg='white'); w.geometry('720x700')
        t = tk.Text(w, wrap='word', font=('Segoe UI', 10), bg='white', relief='flat', padx=16, pady=12)
        sb = ttk.Scrollbar(w, command=t.yview); t.configure(yscrollcommand=sb.set)
        sb.pack(side='right', fill='y'); t.pack(fill='both', expand=True)
        t.tag_configure('h', font=('Segoe UI Semibold', 13), spacing1=10, spacing3=4)
        t.tag_configure('warn', foreground=RED)
        for kind, line in GUIDE:
            t.insert('end', line + '\n', kind)
        t.config(state='disabled')

    # ------------------------------------------------------------ drawing
    def reading(self):
        """(mode, theta) of the big dial now, from the live reading; theta None if unreadable."""
        a = m.CURRENT.get('audio'); cal = m.CURRENT.get('cal')
        if a is None or cal is None: return None, None
        det = a.detector; mode = getattr(det, 'mode', 'headset')
        d = det.g if mode == 'headset' and hasattr(det, 'g') else det.v if hasattr(det, 'v') else det
        att = getattr(d, 'att', None)
        if att is None: return mode, None
        k = cal['dual']['voice'] if mode == 'speakers' else cal
        pairs = sorted(zip(k['knot_att'], k['knot_theta']))
        import numpy as np
        return mode, float(np.interp(att, [p for p, _ in pairs], [t for _, t in pairs]))

    def draw(self):
        c = self.cv; c.delete('all')
        cx, cy, R = 190, 245, 100
        c.create_rectangle(20, 10, 360, 590, fill='white', outline='#d9d9d9', width=2)
        c.create_rectangle(152, 18, 228, 62, fill='#e30613', outline='')
        c.create_text(190, 41, text='astro', fill='white', font=('Segoe UI Semibold', 16, 'italic'))
        # power: white ring = PC mode
        c.create_oval(32, 62, 72, 102, fill='#f7f7f7', outline='#bdbdbd', width=1)
        c.create_oval(37, 67, 67, 97, outline='#ffffff', width=3)
        c.create_oval(37, 67, 67, 97, outline='#cfcfcf', width=1)
        c.create_text(52, 82, text='⏻', fill='#555', font=('Segoe UI Symbol', 12))
        c.create_text(52, 116, text='ring white\n= PC mode', fill=MUTED, font=('Segoe UI', 7), justify='center')

        mode, th = self.reading()
        if m.PS5.exists(): mode = 'ps5'
        cal = self.cal
        ranges = []
        if cal:
            ranges.append(('headset', cal['theta_lo'], cal['theta_hi'], GREEN))
            if cal.get('dual'):
                v = cal['dual']['voice']; ranges.append(('speakers', v['theta_lo'], v['theta_hi'], BLUE))
        # printed scale: 00 (9 o'clock) .. 50 (12) .. 100 (3 o'clock)
        r1 = R + 30
        c.create_arc(cx - r1, cy - r1, cx + r1, cy + r1, start=0, extent=180, style='arc', outline=DEAD, width=12)
        for i, (name, lo, hi, col) in enumerate(ranges):
            rr = r1 - 1 + (0 if i == 0 else 15)
            active = (mode == name) or (mode is None and name == 'headset')
            c.create_arc(cx - rr, cy - rr, cx + rr, cy + rr, start=hours_to_deg(hi), extent=30 * (hi - lo),
                         style='arc', outline=col if active else '#a9c9b3' if name == 'headset' else '#a9bfdc',
                         width=12 if i == 0 else 6)
        for h, lab in ((0, '00'), (3, '50'), (6, '100')):
            a_ = math.radians(hours_to_deg(h)); rr = r1 + 26
            c.create_text(cx + rr * math.cos(a_), cy - rr * math.sin(a_), text=lab, fill=MUTED, font=('Segoe UI', 9))
        for h, lab in ((.45, 'silent'), (5.6, 'no change')):
            a_ = math.radians(hours_to_deg(h)); rr = r1 + 16
            c.create_text(cx + rr * math.cos(a_), cy - rr * math.sin(a_), text=lab, fill='#9a9a9a', font=('Segoe UI', 7))
        if ranges:
            lo, hi = ranges[0][1], ranges[0][2]
            for h, lab in ((lo, '0'), (hi, 'full')):
                a_ = math.radians(hours_to_deg(h)); rr = r1 + 14
                c.create_text(cx + rr * math.cos(a_), cy - rr * math.sin(a_), text=lab, fill=GREEN, font=('Segoe UI Semibold', 8))
        c.create_oval(cx - R - 8, cy - R - 8, cx + R + 8, cy + R + 8, fill='#e9e9e9', outline='#c8c8c8')
        c.create_oval(cx - R, cy - R, cx + R, cy + R, fill=FACE, outline='#7d7d7d')
        if th is not None:
            a_ = math.radians(hours_to_deg(th))
            c.create_line(cx + .55 * R * math.cos(a_), cy - .55 * R * math.sin(a_), cx + .9 * R * math.cos(a_), cy - .9 * R * math.sin(a_),
                          fill='#111', width=5, capstyle='round')
        elif mode in ('headset', 'speakers'):
            c.create_text(cx, cy, text='below 0 or\nno reading', fill='white', font=('Segoe UI', 9), justify='center')
        if self.target is not None:
            a_ = math.radians(hours_to_deg(self.target))
            c.create_line(cx, cy, cx + (R + 40) * math.cos(a_), cy - (R + 40) * math.sin(a_), fill=AMBER, width=3, dash=(6, 4), arrow='last')
            c.create_text(cx, cy + 30, text='set here: ' + m.clock(self.target), fill='white', font=('Segoe UI Semibold', 10))

        # EQ and Dolby: leave alone
        for x, icon in ((112, '▥'), (268, '🎧')):
            c.create_oval(x - 20, 385, x + 20, 425, fill='#fafafa', outline='#888', width=2)
            c.create_text(x, 405, text=icon, fill='#555', font=('Segoe UI Symbol', 12))
            c.create_text(x, 437, text="don't press", fill=RED, font=('Segoe UI', 8))
        c.create_text(190, 405, text='TR★', fill='#666', font=('Segoe UI Black', 13, 'italic'))

        # small dial: Game side = headset, Voice side = speakers
        sx, sy, sr = 190, 500, 34
        c.create_arc(sx - sr - 10, sy - sr - 10, sx + sr + 10, sy + sr + 10, start=90, extent=135, style='arc', outline=GREEN, width=5)
        c.create_arc(sx - sr - 10, sy - sr - 10, sx + sr + 10, sy + sr + 10, start=-45, extent=135, style='arc', outline=BLUE, width=5)
        c.create_oval(sx - sr, sy - sr, sx + sr, sy + sr, fill=FACE, outline='#7d7d7d')
        side = self.small_target or {'headset': 'game', 'speakers': 'voice'}.get(mode)
        # Measuring: point at the real end stops (fully round), not just into each half.
        ang = ({'game': 225, 'voice': -45, 'centre': 90} if self.small_target else {'game': 135, 'voice': 45, 'centre': 90}).get(side)
        if ang is not None:
            a_ = math.radians(ang)
            c.create_line(sx + .3 * sr * math.cos(a_), sy - .3 * sr * math.sin(a_), sx + .85 * sr * math.cos(a_), sy - .85 * sr * math.sin(a_),
                          fill=AMBER if self.small_target else '#111', width=4, capstyle='round')
        if self.small_target in ('game', 'voice'):
            c.create_text(sx, sy + 52, text='turn it FULLY to ' + self.small_target.upper() + ' (end stop)', fill=AMBER, font=('Segoe UI Semibold', 9))
        c.create_text(sx - 78, sy, text='GAME\nheadset', fill=GREEN, font=('Segoe UI Semibold', 9), justify='center')
        c.create_text(sx + 78, sy, text='VOICE\nspeakers', fill=BLUE, font=('Segoe UI Semibold', 9), justify='center')
        c.create_text(190, 568, text='MIXAMP', fill='#777', font=('Segoe UI Semibold', 11))
        if mode == 'ps5':
            c.create_rectangle(30, 150, 350, 175, fill=BLUE, outline='')
            c.create_text(190, 162, text='PS5 mode: tones off, speakers on the MixAmp jack', fill='white', font=('Segoe UI Semibold', 9))


GUIDE = [
    ('h', 'How it works'),
    ('', 'The app plays test tones into the MixAmp over USB, pitched at 19-21 kHz: too high to hear. The MixAmp '
         'headphone output comes back into the PC. How loud the tones come back tells the app where the big dial is.'),
    ('', 'Why so high: the Realtek chip lets a little of its MIC input bleed into the speaker output. Up here the bleed '
         'is inaudible, so the speakers stay silent.'),
    ('', 'Small dial on GAME: the big dial sets the A50 headset. Small dial on VOICE: Windows switches to the speakers '
         'and the big dial sets their volume.'),
    ('', 'After each switch, turn the big dial down to 0 once (or through the current volume). Then it takes over. '
         'It never jumps up.'),
    ('', 'Dead zones: below about 10 o\'clock the MixAmp is silent, so it reads as 0. Above about 2 o\'clock it stops '
         'getting louder, so it reads as full. The picture shows the usable arc.'),
    ('h', 'Wiring'),
    ('', '1. MixAmp USB to the PC. The ring around the power button must be white (PC mode).'),
    ('', '2. MixAmp headphone jack to the PC\'s rear MIC jack (the middle one). Use a plain 3.5 mm stereo cable, '
         'no inline volume or mic.'),
    ('', '3. AIWA speakers to the headphone jack on the FRONT of the PC case. Not the rear LINE OUT: the Realtek chip '
         'bleeds the MIC input into the rear output, and you would hear it. In Realtek Audio Console > Device advanced '
         'settings, keep "Make internal and external output devices playback two different streams" selected. '
         'In Pick outputs, speakers = Realtek HD Audio 2nd output.'),
    ('', '4. A50 base station on USB, in PC mode.'),
    ('', 'Both rear jacks on this board are black. Realtek Audio Console draws them pink and green.'),
    ('h', 'Realtek settings (once)'),
    ('', '1. Open Realtek Audio Console (Start menu).'),
    ('', '2. Set the MIC jack to Line In: on the main page, click the rear MIC jack in the picture and choose Line In.'),
    ('', '3. Under Recording Devices, click Line In. Set Main Volume to 50. The app shows the current level under '
         '"Check set-up". It must stay where it was when you measured.'),
    ('', '4. Keep the format at 48000 Hz.'),
    ('h', 'Windows sound settings'),
    ('', 'Win + R, type mmsys.cpl. Default device: Headphones (A50 Game). Default communications device: '
         'Headset Earphone (A50 Voice). Never make the MixAmp the default device.'),
    ('h', 'First time on a PC'),
    ('', '1. Press "Measure the dials" and follow the picture. About 3 minutes.'),
    ('', '2. Press "Pick outputs": headset = Headphones (A50 Game), speakers = Realtek HD Audio 2nd output.'),
    ('', '3. That is all. The app starts with Windows and sits by the clock.'),
    ('h', 'Do not'),
    ('warn', '• Do not press the EQ or Dolby buttons. They change the test tones and the dial reads wrong. '
             'If you press one by accident, press it back.'),
    ('warn', '• Do not plug anything into AUX, except in PS5 mode.'),
    ('warn', '• Do not change the Line In level after measuring. If you do, measure again.'),
    ('h', 'USB dial'),
    ('', 'Tap: play/pause. Hold: next track. Double tap: lock the PC.'),
    ('', 'Turn right: PS5 mode on. Turn left: PS5 mode off. (The PS5 mode button does the same.)'),
    ('h', 'PS5 mode'),
    ('', 'To use the speakers with the PS5: 1. Turn the USB dial right (PS5 mode: the tones stop). 2. Unplug the cable '
         'from the MixAmp headphone jack and plug the speakers in there instead. 3. Plug the PS5 controller into MixAmp '
         'AUX. The MixAmp is now a normal amp: its big dial is the speakers\' volume, with no PC in the way.'),
    ('', 'To go back: speakers back into the PC\'s front jack, the PC cable back into the MixAmp headphone jack, '
         'controller out of AUX (or switched off), then turn the USB dial left.'),
    ('warn', '• Always switch PS5 mode on BEFORE plugging the speakers into the MixAmp. Otherwise they get the test tones.'),
    ('h', 'New PC or new cable'),
    ('', 'Install with Install.cmd, restore your backup if you like, then measure again: a different PC changes the levels. '
         'A new cable of the same kind usually needs nothing. If the app warns that the background changed, measure again.'),
]


def main():
    background = '--background' in sys.argv
    LOGFILE.parent.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        k = ctypes.WinDLL('kernel32', use_last_error=True)
        k.CreateMutexW.restype = ctypes.c_void_p
        k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        if not k.CreateMutexW(None, 0, r'Local\MixAmpKnobController') or ctypes.get_last_error() == 183:
            if not background:
                r = tk.Tk(); r.withdraw(); messagebox.showinfo(APP, 'MixAmp Control is already running (icon by the clock), '
                                                               'or the old MixAmp script is still open. Close it first.')
            os._exit(0)
    m.log = log
    try:
        m.deps(True)
    except Exception as e:
        r = tk.Tk(); r.withdraw(); messagebox.showerror(APP, f'Missing parts: {e}\nRun Install.cmd again.'); os._exit(1)
    root = tk.Tk()
    try: root.iconbitmap(default=str(HERE / 'mixamp.ico'))
    except tk.TclError: pass
    AppWindow(root, background)
    root.mainloop()
    os._exit(0)


if __name__ == '__main__':
    main()
