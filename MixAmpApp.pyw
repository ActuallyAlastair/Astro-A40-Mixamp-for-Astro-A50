"""MixAmp Control: the MixAmp's big dial as the volume knob for the A50 and the speakers.
This file is the window, the tray icon and the popups. mixamp_host.py does the work, in its own
process. Data stays in %LOCALAPPDATA%\\KnobController\\MixAmpA50.
"""
import sys, os, json, time, re, threading, subprocess, ctypes, html
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from PySide6.QtCore import Qt, QObject, QTimer, Signal, QRectF, QPointF, QSettings, QSize
from PySide6.QtGui import QFontDatabase, QIcon, QPainter, QColor, QPen, QAction, QPixmap, QShortcut, QKeySequence
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QWidget, QLabel, QPushButton, QHBoxLayout, QVBoxLayout, QStackedWidget, QTextBrowser,
                               QPlainTextEdit, QComboBox, QSystemTrayIcon, QMenu, QFileDialog, QSizePolicy, QAbstractButton, QFrame, QScrollArea)
import mixamp_dial as D
import mixamp_popup
from mixamp_dial import LIGHT, TEXT, SOFT, FAINT, font, icon

APP = 'MixAmp Control'
PANEL = '#1B1F24'; LINE = '#2C323A'
DATA = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'KnobController' / 'MixAmpA50'

QSS = f"""
QWidget#panel {{ background: {PANEL}; }}
QLabel {{ color: {TEXT}; background: transparent; }}
QPushButton {{ color: {TEXT}; background: #2B313A; border: 1px solid #3A424D; border-radius: 9px; padding: 9px 16px; }}
QPushButton:hover {{ background: #353D48; }} QPushButton:pressed {{ background: #242A32; }}
QPushButton:focus {{ border: 1px solid #C9D2DD; }} QPushButton:disabled {{ color: {FAINT}; background: #22272E; }}
QPushButton#main {{ color: #14171B; background: #E9EDF2; border: 1px solid #E9EDF2; }}
QPushButton#main:hover {{ background: #FFFFFF; }} QPushButton#main:focus {{ border: 1px solid #5B8DFF; }}
QPushButton#quiet {{ background: transparent; border: 1px solid transparent; color: {SOFT}; padding: 9px 4px; }}
QPushButton#quiet:hover {{ color: {TEXT}; }} QPushButton#quiet:focus {{ border: 1px solid #55606E; }}
QComboBox {{ color: {TEXT}; background: #242A32; border: 1px solid #3A424D; border-radius: 9px; padding: 8px 12px; }}
QComboBox:hover, QComboBox:focus {{ border-color: #6C7888; }} QComboBox::drop-down {{ border: 0; width: 26px; }}
QComboBox QAbstractItemView {{ color: {TEXT}; background: #242A32; border: 1px solid #3A424D; selection-background-color: #3A4452; outline: 0; }}
QTextBrowser, QPlainTextEdit {{ color: {SOFT}; background: transparent; border: 0; selection-background-color: #3F6FD8; }}
QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: 0; }}
QScrollBar:vertical {{ background: transparent; width: 9px; }} QScrollBar::handle:vertical {{ background: #3A424D; border-radius: 4px; min-height: 40px; }}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; height: 0; }}
QMenu {{ color: {TEXT}; background: #242A32; border: 1px solid #3A424D; padding: 5px; }} QMenu::item {{ padding: 7px 26px 7px 14px; border-radius: 6px; }}
QMenu::item:selected {{ background: #3A4452; }}
"""

GUIDE = [
    ('h', 'How it works'),
    ('', 'The app plays test tones into the MixAmp over USB, pitched at 19-21 kHz: too high to hear. The MixAmp '
         'headphone output comes back into the PC. How loud the tones come back tells the app where the big dial is.'),
    ('', 'Why so high: the Realtek chip lets a little of its MIC input bleed into the speaker output. Up here the bleed '
         'is inaudible, so the speakers stay silent.'),
    ('', 'Small dial on GAME: the big dial sets the A50 headset. Small dial on VOICE: Windows switches to the speakers '
         'and the big dial sets their volume.'),
    ('', 'The dial always works, also right after a switch. If the dial and the volume disagree, the volume moves with '
         'your hand, a little slower or faster, until the two meet. It never jumps up. Turning down to 0 always means 0.'),
    ('', 'Dead zones: below about 10 o\'clock the MixAmp is silent, so it reads as 0. Above about 2 o\'clock it stops '
         'getting louder, so it reads as full. The lights only cover the part that works.'),
    ('h', 'Wiring'),
    ('', '1. MixAmp USB to the PC. The ring around the power button must be white (PC mode).'),
    ('', '2. MixAmp headphone jack to the PC\'s rear MIC jack (the middle one). Use a plain 3.5 mm stereo cable, '
         'no inline volume or mic.'),
    ('', '3. AIWA speakers to the headphone jack on the FRONT of the PC case. Not the rear LINE OUT: the Realtek chip '
         'bleeds the MIC input into the rear output, and you would hear it. In Realtek Audio Console > Device advanced '
         'settings, keep "Make internal and external output devices playback two different streams" selected. '
         'On the Set-up page, speakers = Realtek HD Audio 2nd output.'),
    ('', '4. A50 base station on USB, in PC mode.'),
    ('', 'Both rear jacks on this board are black. Realtek Audio Console draws them pink and green.'),
    ('h', 'Realtek settings (once)'),
    ('', '1. Open Realtek Audio Console (Start menu).'),
    ('', '2. Set the MIC jack to Line In: on the main page, click the rear MIC jack in the picture and choose Line In.'),
    ('', '3. Under Recording Devices, click Line In. Set Main Volume to 50. The Set-up page shows the current '
         'level. It must stay where it was when you measured.'),
    ('', '4. Keep the format at 48000 Hz.'),
    ('h', 'Windows sound settings'),
    ('', 'Win + R, type mmsys.cpl. Default device: Headphones (A50 Game). Default communications device: '
         'Headset Earphone (A50 Voice). Never make the MixAmp the default device.'),
    ('h', 'First time on a PC'),
    ('', '1. Press "Measure the dials" and follow the picture. About 3 minutes.'),
    ('', '2. On the Set-up page, pick the outputs: headset = Headphones (A50 Game), speakers = Realtek HD Audio 2nd output.'),
    ('', '3. That is all. The app starts with Windows and sits by the clock. When the PC is locked and silent, the test '
         'tones stop, so the PC can go to sleep.'),
    ('h', 'Do not'),
    ('warn', '• Do not press the EQ or Dolby buttons. They change the test tones and the dial reads wrong. '
             'If you press one by accident, press it back.'),
    ('warn', '• Do not plug anything into AUX, except in PS5 mode.'),
    ('warn', '• Do not change the Line In level after measuring. If you do, measure again.'),
    ('h', 'USB dial'),
    ('', 'Tap: play/pause. Hold: next track. Double tap: lock the PC.'),
    ('', 'Turn right: PS5 mode on. Turn left: PS5 mode off. (The PS5 mode switch in the app does the same.)'),
    ('h', 'PS5 mode'),
    ('', 'To use the speakers with the PS5: 1. Unplug the speakers from the front of the PC. PS5 mode comes on by itself and '
         'the tones stop. 2. Swap the PC cable in the MixAmp headphone jack for the speakers. 3. Plug the PS5 controller into MixAmp '
         'AUX. The MixAmp is now a normal amp: its big dial is the speakers\' volume, with no PC in the way.'),
    ('', 'To go back: speakers back into the PC\'s front jack (PS5 mode goes off by itself), the PC cable back into the '
         'MixAmp headphone jack, controller out of AUX or switched off.'),
    ('', 'Backups: turn the USB dial right for on, left for off, or use the switch in the app. They always win.'),
    ('warn', '• Wait for "PS5 mode on" before plugging the speakers into the MixAmp. Otherwise they get the test tones.'),
    ('h', 'New PC or new cable'),
    ('', 'Install with Install.cmd, restore your backup if you like, then measure again: a different PC changes the levels. '
         'A new cable of the same kind usually needs nothing. If the app warns that the background changed, measure again.'),
]


def label(text='', style='Regular', px=15, col=TEXT, wrap=True):
    w = QLabel(text); w.setFont(font(style, px)); w.setWordWrap(wrap); w.setStyleSheet(f'color: {col}'); w.setTextFormat(Qt.PlainText)
    return w


def button(text, call, name=''):
    b = QPushButton(text); b.setObjectName(name); b.setFont(font('SemiBold' if name == 'main' else 'Medium', 14.5)); b.setCursor(Qt.PointingHandCursor)
    b.clicked.connect(lambda *_: call()); return b


def rule():
    f = QFrame(); f.setFixedHeight(1); f.setStyleSheet(f'background: {LINE}'); return f


class Ticker(QObject):
    """One clock for everything that moves. It only runs while something does."""
    def __init__(self):
        super().__init__(); self.jobs = []; self.last = 0.
        self.t = QTimer(self); self.t.setTimerType(Qt.PreciseTimer); self.t.timeout.connect(self.frame)

    def wake(self):
        if not self.t.isActive():
            hz = QApplication.primaryScreen().refreshRate() or 60.
            self.t.setInterval(max(6, int(1000 / max(60., hz)))); self.last = time.perf_counter(); self.t.start()

    def frame(self):
        now = time.perf_counter(); dt = min(.05, now - self.last); self.last = now
        if not any([j(dt, now) for j in self.jobs]): self.t.stop()


class KeyFocus:
    """Shows the focus ring only when the keyboard put it there."""
    ring = False
    def focusInEvent(self, e): self.ring = e.reason() in (Qt.TabFocusReason, Qt.BacktabFocusReason); super().focusInEvent(e); self.update()
    def focusOutEvent(self, e): self.ring = False; super().focusOutEvent(e); self.update()


class Switch(KeyFocus, QAbstractButton):
    def __init__(self, tick, colour):
        super().__init__(); self.setCheckable(True); self.setFixedSize(52, 30); self.setCursor(Qt.PointingHandCursor); self.setFocusPolicy(Qt.TabFocus)
        self.x = D.Spring(0., 24.); self.colour = colour; self.tick = tick; tick.jobs.append(self.step)
    def step(self, dt, now):
        if self.x.x == self.x.to: return False
        r = self.x.step(dt); self.update(); return r
    def put(self, on):
        self.blockSignals(True); self.setChecked(bool(on)); self.blockSignals(False)
        if self.x.to != float(bool(on)): self.x.to = float(bool(on)); self.tick.wake()
    def nextCheckState(self):
        super().nextCheckState(); self.x.to = float(self.isChecked()); self.tick.wake()
    def paintEvent(self, e):
        p = QPainter(self); p.setRenderHint(QPainter.Antialiasing); t = max(0., min(1., self.x.x)); a, b = QColor('#343B45'), QColor(self.colour)
        col = QColor.fromRgbF(*[u + (v - u) * t for u, v in zip(a.getRgbF()[:3], b.getRgbF()[:3])])
        if not self.isEnabled(): p.setOpacity(.4)
        p.setPen(QPen(QColor('#C9D2DD'), 1.5) if self.ring else Qt.NoPen); p.setBrush(col); p.drawRoundedRect(QRectF(1, 1, 50, 28), 14, 14)
        p.setPen(Qt.NoPen); p.setBrush(QColor(0, 0, 0, 60)); p.drawEllipse(QPointF(15 + 22 * t, 16.2), 11, 11); p.setBrush(QColor('#F4F6F9')); p.drawEllipse(QPointF(15 + 22 * t, 15), 11, 11)


class Tabs(KeyFocus, QWidget):
    picked = Signal(int)
    def __init__(self, tick, names):
        super().__init__(); self.names = names; self.i = 0; self.setFixedHeight(46); self.setCursor(Qt.PointingHandCursor); self.setFocusPolicy(Qt.TabFocus)
        self.f = font('Medium', 15); self.x = D.Spring(0., 24.); self.w = D.Spring(0., 24.); self.tick = tick; tick.jobs.append(self.step); self.place(True)
    def boxes(self):
        from PySide6.QtGui import QFontMetricsF
        fm = QFontMetricsF(self.f); x = 0.; out = []
        for n in self.names: w = fm.horizontalAdvance(n); out.append((x, w)); x += w + 28
        return out
    def place(self, now=False):
        x, w = self.boxes()[self.i]; self.x.to, self.w.to = x, w
        if now: self.x.x, self.w.x = x, w
        self.tick.wake()
    def step(self, dt, now):
        if self.x.x == self.x.to and self.w.x == self.w.to: return False
        a = self.x.step(dt); b = self.w.step(dt); self.update(); return a or b
    def go(self, i):
        if i != self.i: self.i = i; self.place(); self.update(); self.picked.emit(i)
    def mousePressEvent(self, e):
        for i, (x, w) in enumerate(self.boxes()):
            if x - 14 <= e.position().x() <= x + w + 14: self.go(i)
    def keyPressEvent(self, e):
        d = {Qt.Key_Left: -1, Qt.Key_Right: 1}.get(e.key())
        if d: self.go(max(0, min(len(self.names) - 1, self.i + d)))
        else: super().keyPressEvent(e)
    def paintEvent(self, e):
        p = QPainter(self); p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing); p.setFont(self.f)
        for i, (x, w) in enumerate(self.boxes()): p.setPen(QColor(TEXT if i == self.i else SOFT)); p.drawText(QRectF(x, 4, w + 4, 32), Qt.AlignLeft | Qt.AlignVCenter, self.names[i])
        p.fillRect(QRectF(0, 45, self.width(), 1), QColor(LINE)); p.setPen(Qt.NoPen); p.setBrush(QColor(TEXT)); p.drawRoundedRect(QRectF(self.x.x, 43, self.w.x, 3), 1.5, 1.5)
        if self.ring: x, w = self.boxes()[self.i]; p.setBrush(Qt.NoBrush); p.setPen(QPen(QColor('#55606E'), 1)); p.drawRoundedRect(QRectF(max(.5, x - 6), 6.5, w + 11, 29), 7, 7)


class Picker(QComboBox):
    def wheelEvent(self, e): e.ignore()
    def paintEvent(self, e):
        super().paintEvent(e); p = QPainter(self); p.setRenderHint(QPainter.Antialiasing); x, y = self.width() - 19, self.height() / 2
        p.setPen(QPen(QColor(SOFT), 1.7, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)); p.drawPolyline([QPointF(x - 4.5, y - 2), QPointF(x, y + 2.5), QPointF(x + 4.5, y - 2)])


class Mark(QWidget):
    def __init__(self, kind):
        super().__init__(); self.kind = kind; self.setFixedSize(26, 26)
    def paintEvent(self, e):
        p = QPainter(self); p.setRenderHint(QPainter.Antialiasing); col = QColor({'ok': LIGHT['headset'], 'warn': LIGHT['speakers'], 'bad': LIGHT['target']}[self.kind])
        bg = QColor(col); bg.setAlphaF(.16); p.setPen(Qt.NoPen); p.setBrush(bg); p.drawEllipse(QRectF(1, 1, 24, 24)); icon(p, self.kind, QPointF(13, 13), 17, col, 2.4)


class Link(QObject):
    """The pipe to mixamp_host.py. Restarts it if it ever stops."""
    event = Signal(dict)
    def __init__(self):
        super().__init__(); self.proc = None; self.closing = False; self.dead = False
    def start(self):
        env = dict(os.environ, PYTHONUTF8='1', PYTHONUNBUFFERED='1')
        self.proc = subprocess.Popen([sys.executable, str(HERE / 'mixamp_host.py')], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     cwd=str(HERE), env=env, creationflags=0x08000000 if os.name == 'nt' else 0)
        self.err = []
        def errors(pr=self.proc):
            for raw in pr.stderr: self.err = (self.err + [raw.decode('utf-8', 'replace').rstrip()])[-6:]
        def read(pr=self.proc):
            for raw in pr.stdout:
                try: self.event.emit(json.loads(raw))
                except ValueError: pass
            pr.wait(); time.sleep(.2)
            if not self.closing: self.event.emit(dict(t='gone', text=' / '.join(self.err[-2:])))
        for f in (errors, read): threading.Thread(target=f, daemon=True).start()
    def send(self, c, **k):
        k['c'] = c
        try: self.proc.stdin.write((json.dumps(k) + '\n').encode()); self.proc.stdin.flush()
        except (OSError, ValueError, AttributeError): pass
    def close(self):
        self.closing = True; self.send('quit')
        try: self.proc.stdin.close(); self.proc.wait(6)
        except Exception:
            try: self.proc.kill()
            except Exception: pass


class Window(QWidget):
    def __init__(self, link):
        super().__init__(); self.link = link; self.setObjectName('panel'); self.setWindowTitle(APP); self.setMinimumSize(1000, 660); self.resize(1120, 850)
        self.set = QSettings(APP, APP); self.tick = Ticker(); self.model = D.Model(); self.pop = mixamp_popup.Popup(self.model)
        self.st = dict(state='starting', mode=None, msg='', ps5=False, level=None, held=False, wait=False, knob='USB dial: starting'); self.first = True; self.outs = None; self.measuring = False
        self.anchor = None; self.ask_until = 0.; self.armed = False; self.quiet = 0.; self.fails = []; self.asked_quit = False; self.told = None
        self.dial = D.Dial(self.model); self.dial.setFocusPolicy(Qt.ClickFocus); self.dial.setFocus(); self.dial.hint.connect(lambda t: self.note(t, None)); side = QWidget(); side.setObjectName('panel'); side.setFixedWidth(436)
        row = QHBoxLayout(self); row.setContentsMargins(0, 0, 0, 0); row.setSpacing(0); row.addWidget(self.dial, 1); row.addWidget(side)
        col = QVBoxLayout(side); col.setContentsMargins(34, 20, 34, 22); col.setSpacing(0)
        self.tabs = Tabs(self.tick, ['Control', 'Set-up', 'Guide', 'Activity']); col.addWidget(self.tabs); self.pages = QStackedWidget(); col.addWidget(self.pages, 1)
        self.toast = label('', 'Medium', 14); self.toast.setVisible(False); col.addWidget(self.toast); self.toast_t = QTimer(self); self.toast_t.setSingleShot(True); self.toast_t.timeout.connect(self.toast.hide)
        for f in (self.page_control, self.page_setup, self.page_guide, self.page_log, self.page_measure): self.pages.addWidget(f())
        self.tabs.picked.connect(self.go); self.tick.jobs.append(self.animate)
        link.event.connect(self.on)
        self.tray = QSystemTrayIcon(QIcon(str(HERE / 'mixamp.png')), self); self.tray.setToolTip(APP); menu = self.menu = QMenu(); menu.setFont(font('Medium', 14))
        a = QAction('Open', menu); a.triggered.connect(self.front); menu.addAction(a)
        self.ps5_act = QAction('PS5 mode', menu); self.ps5_act.setCheckable(True); self.ps5_act.triggered.connect(lambda on: link.send('ps5', on=bool(on))); menu.addAction(self.ps5_act)
        menu.addSeparator(); a = QAction('Quit', menu); a.triggered.connect(self.quit); menu.addAction(a)
        self.tray.setContextMenu(menu); self.tray.activated.connect(lambda r: self.front() if r in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick) else None); self.tray.show()
        for k in ('Return', 'Enter'): QShortcut(QKeySequence(k), self, activated=self.enter)
        self.refresh()

    # ---------------------------------------------------------------- pages
    def setting(self, title, text, colour, call):
        w = QWidget(); h = QHBoxLayout(w); h.setContentsMargins(0, 17, 0, 17); h.setSpacing(18); v = QVBoxLayout(); v.setSpacing(4)
        a = label(title, 'SemiBold', 16); b = label(text, 'Regular', 14, SOFT); v.addWidget(a); v.addWidget(b); h.addLayout(v, 1)
        s = Switch(self.tick, colour); s.setAccessibleName(title); s.clicked.connect(call); h.addWidget(s, 0, Qt.AlignVCenter); return w, s, b

    def page_control(self):
        w = QWidget(); v = QVBoxLayout(w); v.setContentsMargins(0, 30, 0, 0); v.setSpacing(0)
        self.title = label('', 'Wide', 32); self.sub = label('', 'Regular', 15.5, SOFT); self.sub.setMinimumHeight(102); self.sub.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        v.addWidget(self.title); v.addSpacing(10); v.addWidget(self.sub); v.addSpacing(14)
        a, self.sw_ps5, _ = self.setting('PS5 mode', 'Switches itself when you move the speaker plug. This switch and the USB dial still work.', LIGHT['ps5'], lambda on: self.link.send('ps5', on=bool(on)))
        b, self.sw_run, _ = self.setting('Volume control', 'Reads the big dial and sets the volume.', LIGHT['headset'], lambda on: self.link.send('start' if on else 'stop'))
        c, self.sw_pop, _ = self.setting('Popups', 'Short messages over your game when you switch, reach 0, or something stops working.', '#C4CCD6', lambda on: self.set.setValue('popups', bool(on)))
        self.sw_pop.put(self.set.value('popups', True, type=bool))
        for x in (a, b, c): v.addWidget(rule()); v.addWidget(x)
        v.addWidget(rule()); v.addStretch(1); self.knob = label('', 'Regular', 14, SOFT); v.addWidget(self.knob); return w

    def page_setup(self):
        out = QScrollArea(); out.setWidgetResizable(True); out.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff); w = QWidget(); out.setWidget(w)
        v = QVBoxLayout(w); v.setContentsMargins(0, 24, 8, 0); v.setSpacing(0)
        self.checks = QVBoxLayout(); self.checks.setSpacing(16); v.addLayout(self.checks); v.addSpacing(20)
        self.b_measure = button('Measure the dials', self.ask_measure, 'main'); v.addWidget(self.b_measure); v.addSpacing(24); v.addWidget(rule()); v.addSpacing(18)
        self.boxes = {}
        for side, text in (('headset', 'Headset plays on'), ('speakers', 'Speakers play on (front headphone jack)')):
            v.addWidget(label(text, 'Medium', 14, SOFT)); v.addSpacing(6); b = Picker(); b.setFont(font('Regular', 14)); b.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon); b.setAccessibleName(text)
            b.setFocusPolicy(Qt.StrongFocus); b.activated.connect(self.outs_changed); self.boxes[side] = b; v.addWidget(b); v.addSpacing(12)
        self.b_outs = button('Save outputs', self.save_outputs); self.b_outs.setEnabled(False); h = QHBoxLayout(); h.addWidget(self.b_outs); h.addStretch(1); v.addLayout(h); v.addSpacing(20); v.addWidget(rule()); v.addSpacing(14)
        h = QHBoxLayout(); h.setSpacing(10); h.addWidget(button('Back up my data', self.backup)); h.addWidget(button('Restore data', self.restore)); h.addStretch(1); h.addWidget(button('Quit', self.quit, 'quiet')); v.addLayout(h); v.addStretch(1)
        return out

    def page_guide(self):
        t = QTextBrowser(); t.setFont(font('Regular', 14.5)); t.document().setDocumentMargin(0); t.setViewportMargins(0, 22, 10, 0)
        s = ''
        for k, line in GUIDE:
            line = html.escape(line)
            if k == 'h': s += f'<p style="margin:20px 0 6px 0; font-family:\'MixAmp Wide\'; font-size:19px; color:{TEXT}">{line}</p>'
            else: s += f'<p style="margin:0 0 9px 0; line-height:118%; color:{"#FF9DB2" if k == "warn" else "#B4BCC7"}">{line}</p>'
        t.setHtml(s); return t

    def page_log(self):
        self.logbox = QPlainTextEdit(); self.logbox.setReadOnly(True); self.logbox.setFont(font('Regular', 13.5)); self.logbox.setMaximumBlockCount(800); self.logbox.setViewportMargins(0, 20, 0, 0); return self.logbox

    def page_measure(self):
        w = QWidget(); v = QVBoxLayout(w); v.setContentsMargins(0, 34, 0, 0); v.setSpacing(0)
        self.m_title = label('', 'Wide', 27); self.m_text = label('', 'Regular', 17, '#C9D0D9'); self.m_note = label('', 'Regular', 14, SOFT)
        self.b_done = button('Done', self.answer, 'main'); self.b_cancel = button('Cancel', self.cancel); self.b_done.setMinimumWidth(130)
        v.addWidget(self.m_title); v.addSpacing(14); v.addWidget(self.m_text); v.addSpacing(26); h = QHBoxLayout(); h.setSpacing(10); h.addWidget(self.b_done); h.addWidget(self.b_cancel); h.addStretch(1); v.addLayout(h); v.addSpacing(26); v.addWidget(self.m_note); v.addStretch(1); return w

    def go(self, i):
        if self.measuring and i == 0: i = 4
        self.pages.setCurrentIndex(i)
        if i == 1: self.link.send('check'); self.link.send('devices')

    # ---------------------------------------------------------------- measuring
    def ask_measure(self):
        self.measuring = 'ask'; self.tabs.go(0); self.pages.setCurrentIndex(4)
        self.m_title.setText('Measure both dials'); self.m_text.setText('This takes about 3 minutes. The picture shows where to put each dial. Press Done after each step.')
        self.m_note.setText('Before you start: leave the Line In level as it is, do not touch EQ or Dolby, and unplug anything in AUX.'); self.b_done.setText('Start'); self.b_done.setEnabled(True); self.b_done.setFocus()

    def enter(self):
        if self.pages.currentIndex() == 4 and self.b_done.isEnabled() and not self.b_cancel.hasFocus(): self.answer()
        elif isinstance(self.focusWidget(), QAbstractButton): self.focusWidget().click()

    def answer(self):
        if self.measuring == 'ask': self.measuring = 'on'; self.link.send('measure'); self.m_note.setText(''); self.m_title.setText('Getting ready'); self.m_text.setText('')
        else: self.link.send('answer'); self.m_title.setText('Listening'); self.m_text.setText('Keep your hands off the dials.')
        self.b_done.setText('Done'); self.b_done.setEnabled(False)

    def cancel(self):
        if self.measuring == 'on': self.link.send('cancel'); self.m_title.setText('Stopping'); self.m_text.setText(''); self.b_done.setEnabled(False)
        else: self.end_measure()

    def end_measure(self):
        self.measuring = False; self.model.set_target(None, None); self.pages.setCurrentIndex(self.tabs.i); self.tick.wake()

    # ---------------------------------------------------------------- actions
    def outs_changed(self, *_):
        a, b = (self.boxes[s].currentText() for s in ('headset', 'speakers')); self.b_outs.setEnabled(bool(a and b and a != b))
        if a and a == b: self.note('Pick two different outputs.', True)
    def save_outputs(self): self.b_outs.setEnabled(False); self.link.send('outputs', **{s: self.boxes[s].currentText() for s in self.boxes}); self.note('Outputs saved.')
    def backup(self):
        p, _ = QFileDialog.getSaveFileName(self, 'Save backup', str(Path.home() / f"MixAmp-Backup-{time.strftime('%Y%m%d')}.zip"), 'Zip (*.zip)')
        if p: self.link.send('backup', path=p)
    def restore(self):
        p, _ = QFileDialog.getOpenFileName(self, 'Restore backup', str(Path.home()), 'Zip (*.zip)')
        if p: self.link.send('restore', path=p)
    def note(self, text, bad=False):
        self.toast.setText(text); self.toast.setStyleSheet(f"color: {SOFT if bad is None else LIGHT['target'] if bad else LIGHT['headset']}; padding-top: 12px"); self.toast.show(); self.toast_t.start(7000 if bad else 4000)
    def front(self):
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized); self.show(); self.raise_(); self.activateWindow(); self.tick.wake()
    def quit(self):
        self.asked_quit = True; self.hide(); self.pop.hide(); self.tray.hide(); self.link.close(); QApplication.quit()
    def closeEvent(self, e):
        if self.asked_quit: return e.accept()
        e.ignore()
        if QSystemTrayIcon.isSystemTrayAvailable(): self.hide()
        else: self.showMinimized()
    def showEvent(self, e):
        if os.name == 'nt':                              # dark title bar, same colour as the panel
            try:
                h = ctypes.c_void_p(int(self.winId())); dwm = ctypes.windll.dwmapi
                for a, v in ((20, 1), (35, 0x241F1B), (36, 0xF4F0ED)): x = ctypes.c_int(v); dwm.DwmSetWindowAttribute(h, a, ctypes.byref(x), 4)
            except Exception: pass
        self.tick.wake()

    # ---------------------------------------------------------------- events from the host
    def on(self, e):
        k = e['t']; now = time.perf_counter(); m = self.model
        if k == 'dial':
            was = (m.theta.to, m.th is None, m.bottom); m.set_theta(e['th'], now)
            if was != (m.theta.to, m.th is None, m.bottom): self.tick.wake(); was[2] == m.bottom or self.refresh()
        elif k == 'state': self.state(e)
        elif k == 'log':
            self.logbox.appendPlainText(e['text'])
            if self.measuring == 'on': self.m_note.setText(e['text'][:400])
        elif k == 'setup': self.setup(e)
        elif k == 'devices':
            for s, b in self.boxes.items():
                keep = (self.outs or {}).get(s) or next((n for g in (['A50 Game', 'A50'] if s == 'headset' else ['2nd output', 'Speakers (Realtek']) for n in e['names'] if g in n), None)
                b.clear(); b.addItems(e['names']); b.setCurrentIndex(b.findText(keep) if keep else -1)
            if not self.outs: self.outs_changed()
        elif k == 'prompt':
            t = e['theta']; big = small = None
            if isinstance(t, list): big, small = t
            elif isinstance(t, str): small = t
            elif t is not None: big = float(t)
            text = re.sub(r',?\s*(then )?[Pp]ress Enter\.?', '', e['text']).strip().rstrip(',.').strip() + '.'
            self.measuring = 'on'; m.set_target(big, small); self.m_title.setText('Set the dial'); self.m_text.setText(text); self.b_done.setText('Done'); self.b_done.setEnabled(True)
            self.tabs.go(0); self.pages.setCurrentIndex(4); self.b_done.setFocus()
            if not self.isActiveWindow(): self.front()
            self.tick.wake()
        elif k == 'measured':
            self.end_measure(); self.link.send('after'); self.note('Dials measured.' if e['ok'] else 'Not measured. Your saved measurements are unchanged.', not e['ok'])
            if e['ok'] and not self.outs: self.tabs.go(1)
        elif k == 'note': self.note(e['text'], e.get('bad', False))
        elif k == 'fatal': self.link.closing = True; self.st.update(state='broken', msg=e['text']); self.refresh(); self.front()
        elif k == 'gone':
            self.logbox.appendPlainText('The control part stopped. Restarting it. ' + e['text']); self.fails = [t for t in self.fails if now - t < 60] + [now]; m.live = False
            if self.measuring: self.end_measure()
            self.st.update(state='starting', msg='Restarting.')
            if len(self.fails) > 4: self.st.update(state='broken', msg='The control part keeps stopping. The Activity page shows why.')
            else: QTimer.singleShot(1500, self.link.start)
            self.refresh(); self.tick.wake()

    def setup(self, e):
        while self.checks.count():
            w = self.checks.takeAt(0).widget()
            if w: w.deleteLater()
        for kind, title, text in e['items']:
            w = QWidget(); h = QHBoxLayout(w); h.setContentsMargins(0, 0, 0, 0); h.setSpacing(14); h.addWidget(Mark(kind), 0, Qt.AlignTop); v = QVBoxLayout(); v.setSpacing(3)
            v.addWidget(label(title, 'SemiBold', 15.5)); v.addWidget(label(text, 'Regular', 14, SOFT)); h.addLayout(v, 1); self.checks.addWidget(w)
        self.outs = e['outputs']; self.model.set_profile(e['profile'])
        if self.first and not e['profile']: self.tabs.go(1); self.front()
        self.dial.prep = ['headset', 'speakers', 'ps5'] if self.dial.amp else []; QTimer.singleShot(300, self.dial.warm); QTimer.singleShot(900, self.pop.warm)
        self.dial.update(); self.tick.wake(); self.refresh()

    def state(self, e):
        old = self.st; self.st = e; m = self.model; ps5 = e['ps5']; mode = 'ps5' if ps5 else e['mode'] if e['mode'] in ('headset', 'speakers') else None
        was = (m.mode, m.live, m.waiting)
        if mode: m.set_mode(mode)
        m.live = e['state'] == 'running' and mode is not None; m.level = e['level']; m.held = e['held']; m.wait = bool(e.get('wait')) and mode != 'ps5'
        now = time.perf_counter(); pop = self.pop if self.sw_pop.isChecked() else None; low = m.level is not None and m.level < .3; new = was[0] != m.mode or not was[1]
        if m.live and m.held and not new and (was[2] or old.get('gap') and not e.get('gap') and not low):      # the dial and the volume met
            m.catch()
            if was[2]:
                self.armed = not low; self.quiet = now + 2.2
                if pop: pop.synced()
        if m.waiting and not was[2] and not new: self.ask_until = now + 4.      # turned right up, and it cannot go further
        bad, was_bad = e.get('trouble'), old.get('trouble')
        if bad and bad != was_bad:
            self.told = bad; self.quiet = now + 8.
            if pop: pop.trouble(bad, e.get('line'))
        elif not bad and self.told and (ps5 or m.live and m.level is not None):
            if pop and not ps5 and not (e.get('msg') or '').startswith(('No clear', 'Starting')): pop.fixed(); self.quiet = now + 2.4
            self.told = None
        if self.first and ps5 and pop: QTimer.singleShot(2500, lambda: self.model.mode == 'ps5' and self.model.live and pop.ps5(True, still=True))
        gone = lambda s: not s.get('ps5') and not s.get('auto') and str(s.get('msg') or '').startswith('Speakers not plugged in')
        if gone(e) and not gone(old) and pop: pop.mode('speakers', missing=True); self.quiet = now + 4.5
        if not self.first:
            if ps5 != old.get('ps5'):
                if pop: pop.ps5(ps5, auto=bool(e.get('auto')))
                self.quiet = now + 4.5
            elif mode in ('headset', 'speakers') and m.live and was[1] and was[0] in ('headset', 'speakers') and new:
                if pop: pop.mode(mode)
                self.ask_until = now + 4.; self.quiet = now + 1.7
            elif m.live and m.held and mode != 'ps5':
                if low and self.armed and now > self.quiet:                # turned right down
                    self.armed = False
                    if pop: pop.zero()
                elif not low:
                    self.armed = self.armed or m.level > 1.5
                    if isinstance(self.pop.scene, mixamp_popup.Zero): self.pop.leave(.12)
        if new or not m.waiting: self.anchor = None
        self.first = False
        self.refresh(); self.tick.wake()

    def nudge(self, now):
        """Out of step: say so right after a switch, or when the dial is turned and nothing happens."""
        m = self.model; asked = now < self.ask_until
        if not m.waiting: return asked
        at = m.theta.to
        if self.anchor is None: self.anchor = at
        turned = abs(at - self.anchor) > .14
        if turned: self.anchor = at
        if self.sw_pop.isChecked() and now > self.quiet and (turned or asked): self.pop.sync(6. if asked else 4.); self.ask_until = 0.
        return now < self.ask_until

    def refresh(self):
        s = self.st; run = s['state'] == 'running'; mode = s['mode']; msg = s['msg']
        if s['state'] == 'broken': t, u = 'Not working', msg
        elif s['ps5']: t, u = 'PS5 mode', 'Speakers in the MixAmp headphone jack. The big dial is their volume.\nTo go back: plug the speakers back into the PC, and the PC cable into the MixAmp.'
        elif s['state'] == 'measuring': t, u = 'Measuring', ''
        elif s['state'] == 'starting': t, u = 'Starting', msg
        elif not run: t, u = ('Volume control off', 'Turn it on below to use the big dial.') if self.model.has_profile else ('Set-up needed', 'Follow the Guide, then measure the dials on the Set-up page.')
        elif s.get('trouble'): t, u = mixamp_popup.Trouble(self.pop, s['trouble'], s.get('line')).words(); u += '.' if not u.endswith('?') else ''
        elif mode == 'paused': t, u = 'Paused', re.sub(r'^Paused: ', '', msg) + '\nTrying again by itself.'
        elif mode == 'rest': t, u = 'Resting', msg
        elif msg.startswith('Speakers not plugged in'): t, u = 'Speakers not plugged in', msg.split('. ', 1)[1]
        elif mode in ('headset', 'speakers'):
            t = D.NAME[mode]; other = 'Turn the small dial to Voice for the speakers.' if mode == 'headset' else 'Turn the small dial to Game for the headset.'
            if s['held'] and s.get('gap'): u = f"The dial and the {'headset' if mode == 'headset' else 'speakers'} were at different volumes. They meet as you turn.\n{other}"
            elif s['held']: u = f"The big dial sets the {'A50' if mode == 'headset' else 'speakers'}.\n{other}"
            elif self.model.waiting: u = 'Now turn the big dial up. It takes over from 0.' if self.model.bottom else f"The big dial and the {'headset' if mode == 'headset' else 'speakers'} don't match yet.\nTurn the dial down to 0, then up to where you want it."
            else: u = msg
        else: t, u = 'Starting', msg
        self.title.setText(t); self.sub.setText(u); self.sw_ps5.put(s['ps5']); self.sw_run.put(run); self.sw_run.setEnabled(s['state'] in ('running', 'stopped')); self.sw_ps5.setEnabled(s['state'] in ('running', 'stopped'))
        self.ps5_act.setChecked(bool(s['ps5'])); self.knob.setText(s['knob'].replace('USB dial: ready (turn right = PS5 on, left = off)', 'USB dial ready. Turn right for PS5 mode, left to leave it.'))

    def animate(self, dt, now):
        busy = self.model.step(dt, now)
        if self.isVisible() and not self.isMinimized(): self.dial.update()
        more = self.nudge(now); shown = self.pop.tick(dt, now)
        return shown or more or (busy and self.isVisible() and not self.isMinimized())


def main():
    background = '--background' in sys.argv
    if os.name == 'nt':
        try: ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('MixAmpControl')   # own taskbar icon
        except Exception: pass
    app = QApplication(sys.argv); app.setApplicationName(APP); app.setQuitOnLastWindowClosed(False); app.setWindowIcon(QIcon(str(HERE / 'mixamp.ico')))
    sock = QLocalSocket(); sock.connectToServer('MixAmpControl')
    if sock.waitForConnected(300):                       # already running: bring that window forward
        if not background: sock.write(b'show'); sock.waitForBytesWritten(500)
        return
    QLocalServer.removeServer('MixAmpControl'); srv = QLocalServer(); srv.listen('MixAmpControl')
    for f in sorted((HERE / 'fonts').glob('*.ttf')): QFontDatabase.addApplicationFont(str(f))
    app.setStyleSheet(QSS); link = Link(); w = Window(link)
    def hello():
        c = srv.nextPendingConnection(); c.readyRead.connect(lambda: w.front())
    srv.newConnection.connect(hello)
    link.start()
    if not background: w.show()
    app.exec()


if __name__ == '__main__':
    main()
    os._exit(0)
