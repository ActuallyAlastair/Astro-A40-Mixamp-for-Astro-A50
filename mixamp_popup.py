"""The popups over games. Each one is a small scene with its own animation:
  Sync      the live dial, showing which way to turn it, and the moment it catches
  Mode      the small dial flips across, its arc lights, the headset or speakers draw themselves
  PS5       the button's ring lights (or lets go), then the plug to move slides into the amp
  Zero      the last lights drain away and the sound waves fall silent
  Trouble   the part that stopped, and what to do about it; Fixed when it works again
They open like a drawer from a tile of the amp's own white plastic, and fold back into it.
They never take focus, and clicks pass through.
"""
import math, time, ctypes, os
import numpy as np
from PIL import Image, ImageDraw, ImageFilter
from PySide6.QtCore import Qt, QPointF, QRectF
from PySide6.QtGui import QPixmap, QPainter, QColor, QPen, QPainterPath, QLinearGradient, QRadialGradient, QCursor, QGuiApplication, QFontMetricsF
from PySide6.QtWidgets import QWidget
import mixamp_dial as D
from mixamp_dial import Amp, Model, Spring, font, icon, draw_on, STROKES, LIGHT, TEXT, SOFT, INK, to_pix, art, art_pix, MX, MY, BW

GREY = '#8A94A0'


def ease(t): t = max(0., min(1., t)); return t * t * (3 - 2 * t)
def out(t, k=3.): t = max(0., min(1., t)); return 1 - (1 - t) ** k
def back(t, s=1.5): t = max(0., min(1., t)) - 1; return 1 + t * t * ((s + 1) * t + s)      # goes a touch too far, then settles
def seg(t, a, b): return max(0., min(1., (t - a) / (b - a)))
def fade(col, a): c = QColor(col); c.setAlphaF(max(0., min(1., a)) * c.alphaF()); return c


class Bounce:
    """A spring with a little life in it: one small overshoot, no wobble."""
    def __init__(self, x=0., w=17., z=.68): self.x = self.to = float(x); self.v = 0.; self.w = w; self.z = z
    def step(self, dt):
        for _ in range(max(1, int(math.ceil(dt / .004)))):
            h = dt / max(1, int(math.ceil(dt / .004))); self.v += (self.w ** 2 * (self.to - self.x) - 2 * self.z * self.w * self.v) * h; self.x += self.v * h
        if abs(self.x - self.to) < 5e-4 and abs(self.v) < 5e-3: self.x = self.to; self.v = 0.


class Line:
    """A line of text. When the words change, the old ones lift away and the new ones rise in."""
    def __init__(self, delay=0.): self.text = self.old = ''; self.t = 9.; self.delay = delay
    def put(self, text):
        if text != self.text: self.old, self.text, self.t = self.text, text, 0.
    def reset(self, text, wait): self.old = ''; self.text = text; self.t = -wait
    def step(self, dt): self.t += dt
    def draw(self, p, x, y, f, col, full):
        p.setFont(f); t = self.t - self.delay
        if self.old and self.t < .13: u = ease(self.t / .13); p.setOpacity(full * (1 - u)); p.setPen(QColor(col)); p.drawText(QPointF(x, y - 9 * u), self.old)
        u = out((t - (.13 if self.old else 0.)) / .34)
        if u > 0: p.setOpacity(full * u); p.setPen(QColor(col)); p.drawText(QPointF(x + (0 if self.old else -14 * (1 - u)), y + (11 * (1 - u) if self.old else 0)), self.text)
        p.setOpacity(full)


def waves(p, c, r, n, t, col, a, right=True, left=True, quiet=0.):
    """Sound leaving something: arcs that grow and thin out. quiet 0..1 pulls them back in."""
    for i in range(n):
        u = (t * .85 + i / n) % 1.; rad = r * (1. + .62 * u) * (1 - .30 * quiet); k = math.sin(math.pi * min(1., u * 1.15)) ** .8 * a * (1 - quiet)
        if k <= .01: continue
        p.setPen(QPen(fade(col, k), 2.1 * (1 - .45 * u), Qt.SolidLine, Qt.RoundCap)); p.setBrush(Qt.NoBrush); box = QRectF(c.x() - rad, c.y() - rad, 2 * rad, 2 * rad); half = 30 * (1 - .4 * quiet)
        if right: p.drawArc(box, round(-half * 16), round(2 * half * 16))
        if left: p.drawArc(box, round((180 - half) * 16), round(2 * half * 16))


# ---------------------------------------------------------------- scenes
class Scene:
    H, TILE, RIGHT = 116., 92., 74.; secs = 2.4
    def __init__(self, pop): self.pop = pop; self.t = 0.; self.accent = GREY
    def step(self, dt, now): self.t += dt
    def words(self): return '', ''
    def tile(self, p, T): pass
    def right(self, p, c): pass


class Sync(Scene):
    H, TILE, RIGHT = 158., 134., 78.; secs = 5.
    def __init__(self, pop): super().__init__(pop); self.done = None; self.zero = False; self.accent = LIGHT[pop.m.mode]
    def step(self, dt, now):
        super().step(dt, now); self.accent = LIGHT.get(self.pop.m.mode, GREY)
        if self.done is not None: self.done += dt
    def finish(self): self.done = 0.; self.zero = (self.pop.m.level or 0.) < .5
    def words(self):
        m = self.pop.m
        if self.done is not None: return 'In sync', 'Turn it up to where you want it' if self.zero else 'The big dial is in control'
        return ('Now turn it up', 'The dial takes over from 0') if m.bottom else ('Turn the big dial to 0', 'Then turn it up to where you want it')
    def tile(self, p, T): self.pop.art['dial'].paint(p, QPointF(0, 0))
    def right(self, p, c):
        col = QColor(self.accent); m = self.pop.m; up = m.bottom; full = p.opacity()
        if self.done is None or self.done < .12:                                   # an arrow that turns the way your hand should
            gone = 0. if self.done is None else self.done / .12; p.setOpacity(full * (1 - gone)); a = max(0., min(1., self.t / .4)); r = 17.
            u = (self.t * .62) % 1.; e = ease(u / .82); start = 215. if up else -35.; sweep = (-250. if up else 250.) * e; sweep = sweep or .01; vis = min(1., u * 9) * min(1., (1 - u) * 7) * a
            p.setBrush(Qt.NoBrush); p.setPen(QPen(fade(col, .16 * a), 3.4, Qt.SolidLine, Qt.RoundCap)); box = QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r); p.drawArc(box, round(-35 * 16), round(250 * 16))
            n = 14
            for i in range(n):                                                     # a tail that fades out behind the head
                q = (i + 1) / n; p.setPen(QPen(fade(col, vis * q ** 1.7), 3.4, Qt.SolidLine, Qt.FlatCap if i < n - 1 else Qt.RoundCap)); p.drawArc(box, round((start + sweep * i / n) * 16), round(sweep / n * 16) + (1 if sweep > 0 else -1))
            h = math.radians(start + sweep); x, y = c.x() + r * math.cos(h), c.y() - r * math.sin(h); p.save(); p.translate(x, y); p.rotate(-math.degrees(h) + (90 if up else -90)); p.setPen(QPen(fade(col.lighter(118), vis), 3.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)); p.drawPolyline([QPointF(-6.5, -6.5), QPointF(1.5, 0), QPointF(-6.5, 6.5)]); p.restore(); p.setOpacity(full)
        if self.done is not None: tick(p, c, col, self.done - .08)


def tick(p, c, col, t):
    """A ring closes, the tick draws, and sparks fly out."""
    if t <= 0: return
    u = back(t / .34); r = 20. * u; g = QRadialGradient(c, 30); g.setColorAt(0, fade(col, .30 * min(1., t / .2))); g.setColorAt(1, fade(col, 0.)); p.setPen(Qt.NoPen); p.setBrush(g); p.drawEllipse(c, 30, 30)
    p.setBrush(fade(col, .16 * min(1., t / .2))); p.setPen(QPen(col, 2.6, Qt.SolidLine, Qt.RoundCap)); p.drawEllipse(c, r, r); draw_on(p, STROKES['ok'], c, 27, QColor(col).lighter(125), seg(t, .16, .46), 3.)
    e = seg(t, .12, .62)
    if 0 < e < 1:
        for i in range(10):
            a = math.radians(36 * i + 12); r0 = 23 + 17 * out(e); ln = (5.5 if i % 2 else 3.) * (1 - e); p.setPen(QPen(fade(col, 1 - e), 2.2, Qt.SolidLine, Qt.RoundCap)); p.drawLine(QPointF(c.x() + r0 * math.cos(a), c.y() + r0 * math.sin(a)), QPointF(c.x() + (r0 + ln) * math.cos(a), c.y() + (r0 + ln) * math.sin(a)))


class Mode(Scene):
    secs = 2.3; RIGHT = 92.
    def __init__(self, pop, kind, missing=False):
        super().__init__(pop); self.kind = kind; self.accent = LIGHT[kind]; self.missing = missing; self.secs = 4.5 if missing else 2.3; q = self.q = pop.puppets['side']; old = 'speakers' if kind == 'headset' else 'headset'; q.profile, q.edges = pop.m.profile, {}
        q.live = True; q.mode = old; q.mix = {old: 1.}; q.small.x = q.small.to = -90. if old == 'headset' else 90.; q.small.v = 0.; q.level = 0.; q.small.w = 11.; self.flipped = False
    def step(self, dt, now):
        super().step(dt, now)
        if self.t > .20 and not self.flipped: self.flipped = True; self.q.set_mode(self.kind)
        self.q.step(dt, now)
    def words(self):
        if self.missing: return 'Speakers not plugged in', 'Plug them into the PC'
        return D.NAME[self.kind], 'Small dial on ' + ('Game' if self.kind == 'headset' else 'Voice')
    def tile(self, p, T): self.pop.art['side'].paint(p, QPointF(0, 0))
    def right(self, p, c):
        t = self.t - .30; col = QColor(self.accent)
        if t < 0: return
        if self.missing:                                                           # drawn, then struck out
            col = QColor('#AEB7C2'); draw_on(p, STROKES[self.kind], c, 42, col, seg(t, 0., .62), 1.75); s = seg(t, .66, .92)
            if s > 0: draw_on(p, STROKES['slash'], c, 48, QColor(27, 31, 36), s, 4.6); draw_on(p, STROKES['slash'], c, 48, col, s, 1.75)
            return
        a = seg(t, .42, .8); beat = 1 + .035 * a * max(0., math.sin(t * 8.4)) ** 3; waves(p, c, 25., 2, max(0., t - .42), col, .85 * a); draw_on(p, STROKES[self.kind], c, 43 * beat, col.lighter(108), seg(t, 0., .62), 1.75)


class PS5(Scene):
    secs = 5.4; RIGHT = 96.; TURN = 1.45; OUT, IN = .10, .78
    def __init__(self, pop, on, still=False, auto=False):
        super().__init__(pop); self.on = on; self.accent = LIGHT['ps5'] if on else GREY; self.still = still
        self.auto = auto
        if still: self.TURN = 99.                                                  # a reminder at start-up: no plug to move
    def words(self):
        title = 'PS5 mode on' if self.on else 'PS5 mode off'
        if self.still: return 'PS5 mode is still on', 'Turn the USB dial left for the PC'
        if self.t < self.TURN: return title, 'Test tones off' if self.on else 'Test tones back on'
        if self.auto and not self.on: return title, 'Put the PC cable back in the MixAmp'
        return title, 'Swap the PC cable for the speakers' if self.on else 'Swap the speakers for the PC cable'
    def step(self, dt, now):
        super().step(dt, now)
        if not self.on and self.t > self.TURN + 1.6: self.accent = LIGHT['headset']
    def tile(self, p, T):
        u = ease(seg(self.t, self.TURN, self.TURN + .42))
        if u < 1: p.save(); p.translate(0, -T * u); self.button(p, T); p.restore()
        if u > 0: p.save(); p.translate(0, T * (1 - u)); self.plug(p, T, self.t - self.TURN - .34); p.restore()
        if 0 < u < 1: y = T * (1 - u); g = QLinearGradient(0, y - 7, 0, y); g.setColorAt(0, QColor(0, 0, 0, 0)); g.setColorAt(1, QColor(0, 0, 0, 90)); p.fillRect(QRectF(0, y - 7, T, 7), g)
    def button(self, p, T):
        t = self.t - .16; c = QPointF(T / 2, T / 2); s = T / 12.6; col = QColor(LIGHT['ps5']); press = 1 - .055 * math.sin(math.pi * seg(t, 0., .24))
        p.drawPixmap(0, 0, self.pop.key); full = 360 * ease(seg(t, .10, .68)); sweep = full if self.on else 360 - full; r = 4.62 * s; box = QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r); lit = sweep / 360
        flash = max(0., 1 - abs(t - .74) / .24) if self.on else 0.; k = lit * (.80 + .20 * math.cos(max(0., t - .74) * 4.)) if self.on else lit
        if k > .01:                                                                # the plastic glows round the ring
            g = QRadialGradient(c, 7.4 * s)
            for q, a in ((.56, 0.), (.64, .78), (.72, .40), (.86, .11), (1., 0.)): g.setColorAt(q, fade(col, a * min(1., k + .5 * flash)))
            hole = QPainterPath(); hole.addRect(QRectF(0, 0, T, T)); hole.addEllipse(c, 4.2 * s, 4.2 * s); p.setPen(Qt.NoPen); p.setBrush(g); p.drawPath(hole)
        p.setBrush(Qt.NoBrush); a0 = 90 * 16
        if sweep > .5:
            for w, q in ((.95, col), (.36, col.lighter(155))): p.setPen(QPen(q, w * s, Qt.SolidLine, Qt.FlatCap if sweep > 359 else Qt.RoundCap)); p.drawArc(box, a0, round(-sweep * 16))
            if 3 < sweep < 357:                                                    # the bright end that runs round
                h = math.radians(90 - sweep); x = QPointF(c.x() + r * math.cos(h), c.y() - r * math.sin(h)); g = QRadialGradient(x, 2.1 * s); g.setColorAt(0, QColor(255, 255, 255, 240)); g.setColorAt(.3, fade(col.lighter(140), .8)); g.setColorAt(1, fade(col, 0.)); p.setPen(Qt.NoPen); p.setBrush(g); p.drawEllipse(x, 2.1 * s, 2.1 * s)
        if flash > 0: p.setPen(QPen(fade('#FFFFFF', .7 * flash), .5 * s)); p.setBrush(Qt.NoBrush); p.drawEllipse(c, r, r)
        tone = QColor(INK); hue = QColor(32, 74, 190); m = ease(lit); mix = QColor(*[round(a + (b - a) * m) for a, b in zip(tone.getRgb()[:3], hue.getRgb()[:3])]); icon(p, 'ps5', c, 5.9 * s * press, mix, 1.9)
    def plug(self, p, T, t):
        """The amp from above, its front edge: one plug comes out, the other goes in."""
        p.drawPixmap(0, 0, self.pop.edge); k = T / 30.; cx = 15 * k; lip = (137 - 120.5) * k; col = QColor(LIGHT['ps5'] if self.on else LIGHT['headset']); hit = t - self.IN - .40
        away = seg(t, self.OUT, self.OUT + .46); away = away * away * (1.6 - .6 * away)
        if away < 1: self.jack(p, k, cx, lip, 30 * away, QColor(LIGHT['headset'] if self.on else LIGHT['ps5']), 1 - away, 0., T)
        if t > self.IN: self.jack(p, k, cx, lip, 30 * (1 - back(seg(t, self.IN, self.IN + .52), 1.1)), col, .30 + .70 * seg(hit, 0., .1), t - self.IN, T)
        if hit > 0:                                                                # it clicks home
            u = out(hit / .6); a = (1 - seg(hit, 0., .75)) ** 1.4; hold = .42 * seg(hit, 0., .15); g = QRadialGradient(QPointF(cx, lip), (5 + 13 * u) * k); g.setColorAt(0, fade(col, max(a, hold))); g.setColorAt(.4, fade(col, .4 * max(a, hold))); g.setColorAt(1, fade(col, 0.)); p.setPen(Qt.NoPen); p.setBrush(g); p.drawEllipse(QPointF(cx, lip), 19 * k, 19 * k)
            p.setPen(QPen(fade(col.lighter(130), max(a, .55)), .7 * k, Qt.SolidLine, Qt.RoundCap)); w = (3 + 9 * u) * k; p.drawLine(QPointF(cx - w, lip - .3 * k), QPointF(cx + w, lip - .3 * k))
    def jack(self, p, k, cx, lip, gap, col, lit, t, T):
        """A 3.5 mm plug seen from above, its shoulder gap mm from the amp's edge."""
        y = lip + (gap + .2) * k; p.save(); p.setClipRect(QRectF(0, lip, T, T)); sway = math.sin(t * 9) * 1.6 * k * math.exp(-t * 3.2); p.setBrush(Qt.NoBrush)
        cable = QPainterPath(QPointF(cx, y + 10.5 * k)); cable.cubicTo(cx, y + 17 * k, cx + sway + 5 * k, y + 20 * k, cx + sway + 7 * k, y + 34 * k)
        for w, q in ((3.4, QColor(0, 0, 0, 90)), (2.4, QColor(52, 56, 62)), (.7, QColor(128, 135, 145))): p.setPen(QPen(q, w * k, Qt.SolidLine, Qt.RoundCap)); p.drawPath(cable)
        p.setPen(Qt.NoPen); p.setBrush(QColor(0, 0, 0, 95)); p.drawRoundedRect(QRectF(cx - 3.2 * k, y + 1 * k, 7.8 * k, 10. * k), 1.6 * k, 1.6 * k); p.drawRoundedRect(QRectF(cx - 1.3 * k, y - 13.4 * k, 3.6 * k, 14 * k), 1.5 * k, 1.5 * k)
        g = QLinearGradient(cx - 1.75 * k, 0, cx + 1.75 * k, 0); [g.setColorAt(q, QColor(v, v, min(255, v + 4))) for q, v in ((0, 128), (.28, 255), (.5, 222), (.8, 150), (1, 112))]
        p.setBrush(g); shaft = QPainterPath(); shaft.addRoundedRect(QRectF(cx - 1.75 * k, y - 14 * k, 3.5 * k, 14.6 * k), 1.5 * k, 1.5 * k); p.drawPath(shaft); p.setBrush(QColor(20, 20, 22)); [p.drawRect(QRectF(cx - 1.75 * k, y - q * k, 3.5 * k, .62 * k)) for q in (10.2, 6.6, 3.0)]
        g = QLinearGradient(cx - 3.7 * k, 0, cx + 3.7 * k, 0); [g.setColorAt(q, QColor(v, v + 2, v + 7)) for q, v in ((0, 44), (.2, 150), (.42, 104), (.75, 66), (1, 38))]
        p.setBrush(g); p.drawRoundedRect(QRectF(cx - 3.7 * k, y, 7.4 * k, 9. * k), 1.3 * k, 1.3 * k); p.drawRoundedRect(QRectF(cx - 2.1 * k, y + 8.4 * k, 4.2 * k, 3.4 * k), 1. * k, 1. * k); p.setBrush(fade(col, lit)); p.drawRect(QRectF(cx - 3.7 * k, y + 1.6 * k, 7.4 * k, 1.2 * k)); p.restore()

    def right(self, p, c):
        t = self.t; full = p.opacity(); col = QColor(LIGHT['ps5'] if self.on else LIGHT['headset'])
        gone = ease(seg(t, self.TURN - .12, self.TURN + .12))
        if gone < 1:                                                               # the test tone: a wave that lies down flat, or wakes up
            p.setOpacity(full * (1 - gone) * seg(t, .15, .4)); u = ease(seg(t, .45, 1.05)); amp = 11. * ((1 - u) if self.on else u); path = QPainterPath()
            for i in range(61): x = -26 + 52 * i / 60; y = amp * math.sin(x * .46 - t * 15) * math.cos(x / 26 * math.pi / 2) ** .8 if abs(x) < 26 else 0.; q = QPointF(c.x() + x, c.y() + y); path.lineTo(q) if i else path.moveTo(q)
            p.setBrush(Qt.NoBrush); p.setPen(QPen(fade(col, .22), 6.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)); p.drawPath(path); p.setPen(QPen(col.lighter(112), 2.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)); p.drawPath(path); p.setOpacity(full)
        t -= self.TURN + .34; first, then = ('pc', 'speakers') if self.on else ('speakers', 'pc')
        u = ease(seg(t, self.OUT + .10, self.OUT + .46))                           # what comes out drops away, what goes in draws itself
        if t > -.2 and u < 1: p.setOpacity(full * (1 - u) * seg(t, -.2, 0.)); draw_on(p, STROKES[first], QPointF(c.x(), c.y() + 13 * u), 42 * (1 - .12 * u), QColor(SOFT), 1., 1.75); p.setOpacity(full)
        t -= self.IN
        if t > 0: a = seg(t, .60, .95); draw_on(p, STROKES[then], c, 42, col.lighter(108), seg(t, 0., .55), 1.75); waves(p, c, 25., 2, max(0., t - .60), col, .85 * a) if self.on else None


class Zero(Scene):
    secs = 2.2; RIGHT = 88.
    def __init__(self, pop):
        super().__init__(pop); m = pop.m; self.kind = m.mode; self.accent = LIGHT[m.mode]; q = self.q = pop.puppets['zero']; q.profile, q.edges = m.profile, {}; e = q.edge(m.mode); q.live = True; q.mode = m.mode; q.mix = {m.mode: 1.}; q.held = False
        q.level = 0.; q.lit.x = q.lit.to = 6.; q.seen.x = 1.; q.glow = [1.] * 6 + [0.] * 15; q.flash = [0.] * 21; q.th = 1.; q.theta.x = q.trail.x = D.interp(6., sorted((l, t) for t, l in q.pts())); q.theta.to = q.theta.x; q.theta.v = 0.; q.theta.w = 8.; q.lit.w = 8.; self.low = max(0., e[0] - .05); q.level = 6.; self.rung = False
    def step(self, dt, now):
        super().step(dt, now)
        if self.t > .30 and not self.rung: self.rung = True; self.q.level = 0.; self.q.theta.to = self.low
        self.q.step(dt, now)
        if self.t > .98: self.accent = GREY; self.q.live = False
    def words(self): return 'Volume at 0', 'Headset is silent' if self.kind == 'headset' else 'Speakers are silent'
    def tile(self, p, T): self.pop.art['zero'].paint(p, QPointF(0, 0))
    def right(self, p, c):
        t = self.t; col = QColor(LIGHT[self.kind]); u = ease(seg(t, .95, 1.25)); mix = QColor(*[round(a + (b - a) * u) for a, b in zip(col.getRgb()[:3], QColor('#AEB7C2').getRgb()[:3])]); q = ease(seg(t, .40, 1.0))
        waves(p, c, 25., 2, t, col, .85 * seg(t, .15, .3), quiet=q); draw_on(p, STROKES[self.kind], c, 42, mix, seg(t, .05, .45), 1.75)
        s = seg(t, .88, 1.14)
        if s > 0: p.save(); draw_on(p, STROKES['slash'], c, 48, QColor(27, 31, 36), s, 4.6); draw_on(p, STROKES['slash'], c, 48, mix, s, 1.75); p.restore()


class Trouble(Scene):
    """What stopped the dial, and the cure. The picture shows the part to look at."""
    secs = 8.; RIGHT = 84.
    WORDS = dict(cable=('No sound from the MixAmp', 'Check the cable in its headphone jack'), linein=('MixAmp cable out of the PC', 'Push it back into the rear MIC jack'),
                 mixamp=('MixAmp not found', 'Check its USB cable. Its ring should be white'), voice=('MixAmp not fully started', 'Unplug its USB cable, then plug it back in'),
                 tones=('The test tones sound wrong', 'EQ or Dolby pressed? Press it back'), a50=('The A50 is not answering', 'Is its base station on, and set to PC?'),
                 level=('Line In level has changed', 'Set it back in the Realtek app'), format=('Sound settings have changed', 'Open the app and measure the dials again'))
    def __init__(self, pop, code, line=None): super().__init__(pop); self.code = code; self.line = line or [None, None]; self.accent = LIGHT['target']; self.jacks = PS5(pop, False)
    def words(self):
        if self.code == 'level' and self.line[0] is not None: return f'Line In is at {self.line[0]}, not {self.line[1]}', f'Set it back to {self.line[1]} in Realtek Audio Console'
        return self.WORDS[self.code]
    def tile(self, p, T):
        t = self.t; c = QPointF(T / 2, T / 2); red = QColor(LIGHT['target']); beat = .5 + .5 * math.sin(t * 4.2 - 1.)
        if self.code in ('cable', 'linein'):                                       # the plug, sliding home again and again
            p.drawPixmap(0, 0, self.pop.edge); k = T / 30.; cx = 15 * k; lip = 16.5 * k; u = (max(0., t - .45) % 2.5); gap = 13 * (1 - back(seg(u, .35, .85), 1.1)) if u < 2.1 else 13 * ease(seg(u, 2.1, 2.5)); hit = seg(u, .75, .85) * (1 - seg(u, 1.3, 2.))
            self.jacks.jack(p, k, cx, lip, gap, red, .55 + .45 * hit, u, T)
            if hit > 0: g = QRadialGradient(QPointF(cx, lip), 15 * k); g.setColorAt(0, fade(red, .55 * hit)); g.setColorAt(1, fade(red, 0.)); p.setPen(Qt.NoPen); p.setBrush(g); p.drawEllipse(QPointF(cx, lip), 15 * k, 15 * k)
        elif self.code in ('mixamp', 'voice', 'tones'):                            # the button, with light pulsing round it
            s = T / 12.6 if self.code != 'tones' else T / 14.; r = 4.62 * s; p.drawPixmap(0, 0, self.pop.key); a = .35 + .65 * beat; col = QColor('#FFFFFF') if self.code != 'tones' else red
            g = QRadialGradient(c, 7.4 * s); [g.setColorAt(q, fade(red if self.code == 'tones' else QColor('#B9C6D8'), v * a)) for q, v in ((.50, 0.), (.63, .7), (.74, .3), (1., 0.))]; p.setPen(Qt.NoPen); p.setBrush(g); p.drawEllipse(c, 7.4 * s, 7.4 * s)
            p.setBrush(Qt.NoBrush); p.setPen(QPen(fade(col, a), .8 * s)); p.drawEllipse(c, r, r); icon(p, 'eq' if self.code == 'tones' else 'power', c, 5.6 * s, QColor(INK), 2.1)
        else:                                                                      # the headset, or a level slider, on the amp's plastic
            g = QLinearGradient(0, 0, T, T); g.setColorAt(0, QColor(238, 238, 236)); g.setColorAt(1, QColor(204, 205, 205)); p.fillRect(QRectF(0, 0, T, T), g); ink = QColor(INK)
            if self.code == 'a50': icon(p, 'headset', c, T * .56, ink, 1.7)
            else:
                x0, x1 = T * .20, T * .80; want = .5; now = want + .30 * (1 - ease(seg(t, .7, 1.4))); x = x0 + (x1 - x0) * now
                p.setPen(QPen(QColor(70, 71, 68, 90), 4.2, Qt.SolidLine, Qt.RoundCap)); p.drawLine(QPointF(x0, T / 2), QPointF(x1, T / 2)); p.setPen(QPen(red, 4.2, Qt.SolidLine, Qt.RoundCap)); p.drawLine(QPointF(x0, T / 2), QPointF(x, T / 2))
                p.setPen(Qt.NoPen); p.setBrush(QColor(0, 0, 0, 50)); p.drawEllipse(QPointF(x, T / 2 + 1.6), 9.5, 9.5); p.setBrush(QColor(252, 252, 252)); p.drawEllipse(QPointF(x, T / 2), 9., 9.); p.setBrush(red); p.drawEllipse(QPointF(x, T / 2), 3.4, 3.4)
    def right(self, p, c):
        t = self.t - .3; col = QColor(self.accent)
        if t <= 0: return
        for lag in (0., .5):                                                       # a ring goes out twice, then it stays still
            u = (t - .35 - lag) / .9
            if 0 < u < 1: p.setBrush(Qt.NoBrush); p.setPen(QPen(fade(col, .55 * (1 - u)), 2.)); p.drawEllipse(c, 20 + 15 * out(u), 20 + 15 * out(u))
        r = 20. * back(t / .34); p.setBrush(fade(col, .16)); p.setPen(QPen(col, 2.6)); p.drawEllipse(c, r, r); k = back(seg(t, .16, .5))
        if k > 0: icon(p, 'warn', QPointF(c.x(), c.y() - .3), 27 * k, QColor(col).lighter(118), 3.2)


class Fixed(Scene):
    H, TILE, RIGHT = 158., 134., 78.; secs = 2.2
    def __init__(self, pop): super().__init__(pop); self.accent = LIGHT.get(pop.m.mode, GREY)
    def words(self): return 'Working again', 'The big dial is in control'
    def tile(self, p, T): self.pop.art['dial'].paint(p, QPointF(0, 0))
    def right(self, p, c): tick(p, c, QColor(self.accent), self.t - .3)


# ---------------------------------------------------------------- the popup itself
class Popup(QWidget):
    MW, MH, PAD, GAP, RAD = 580, 168, 44, 12., 27.

    def __init__(self, model):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground); self.setAttribute(Qt.WA_ShowWithoutActivating); self.resize(self.MW + 2 * self.PAD, self.MH + 2 * self.PAD); self.m = model
        self.inn = Bounce(0., 19., .66); self.open = Bounce(0., 15., .80); self.w = Spring(300., 17.); self.h = Spring(116., 17.); self.tile = Spring(92., 17.); self.rgb = [138., 148., 160.]
        self.title, self.sub = Line(), Line(.06); self.scene = self.old = None; self.xf = 1.; self.until = 0.; self.age = 0.; self.shine = 9.; self.art = None; self.cast = None; self.calm = False
        self.puppets = dict(side=Model(), zero=Model())
        if os.name == 'nt':                               # Windows "Animation effects" off: fade only
            v = ctypes.c_int(1)
            try: ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(v), 0); self.calm = not v.value
            except Exception: pass

    # -- asking for one
    @property
    def syncing(self): return isinstance(self.scene, Sync) and self.scene.done is None and self.isVisible()
    def mode(self, kind, missing=False): self.show_scene(Mode(self, kind, missing))
    def ps5(self, on, still=False, auto=False): self.show_scene(PS5(self, on, still, auto))
    def trouble(self, code, line=None): self.show_scene(Trouble(self, code, line))
    def fixed(self): self.show_scene(Fixed(self))
    def zero(self): self.show_scene(Zero(self))
    def sync(self, secs=5.):
        if self.syncing: self.until = max(self.until, time.perf_counter() + min(secs, 3.2)); return
        self.show_scene(Sync(self), secs)
    def synced(self):
        if self.syncing: self.scene.finish(); self.shine = 0.; self.until = time.perf_counter() + 1.9
    def leave(self, wait=0.): self.until = min(self.until, time.perf_counter() + wait)

    def show_scene(self, scene, secs=None):
        now = time.perf_counter()
        if self.art is None or self.dpr != self.devicePixelRatioF(): self.build()
        up = self.isVisible() and self.inn.to == 1.; self.old = self.scene if up else None; self.scene = scene; self.xf = 0. if self.old else 1.; self.until = now + (secs or scene.secs); a, b = scene.words()
        if up: self.title.put(a); self.sub.put(b)
        else:
            self.age = 0.; self.title.reset(a, .30); self.sub.reset(b, .30); self.w.x = self.width_for(a, b, scene); self.w.v = 0.; self.h.x, self.tile.x = scene.H, scene.TILE; self.h.v = self.tile.v = 0.; c = QColor(scene.accent); self.rgb = [float(c.red()), float(c.green()), float(c.blue())]
            self.inn.x = self.open.x = self.inn.v = self.open.v = 0.
            if self.calm: self.open.x = 1.
        self.inn.to = 1.
        if not self.isVisible():
            scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen(); g = scr.geometry()
            self.move(g.x() + (g.width() - self.width()) // 2, g.y() + g.height() - self.height() - round(g.height() * .06)); self.show()
        if os.name == 'nt':                               # back to the top of the pile, without activating
            try: ctypes.windll.user32.SetWindowPos(ctypes.c_void_p(int(self.winId())), ctypes.c_void_p(-1), 0, 0, 0, 0, 0x1 | 0x2 | 0x10)
            except Exception: pass

    def width_for(self, a, b, s): return min(self.MW, self.GAP + s.TILE + 20 + max(QFontMetricsF(font('Wide', 22)).horizontalAdvance(a), QFontMetricsF(font('Regular', 14.5)).horizontalAdvance(b)) + 14 + s.RIGHT)

    # -- time
    def tick(self, dt, now):
        if not self.isVisible() or self.scene is None: return False
        s = self.scene; self.age += dt; s.step(dt, now); self.shine += dt
        if self.old: self.xf += dt / .30; self.old.step(dt, now); self.old = None if self.xf >= 1 else self.old
        a, b = s.words(); self.title.put(a); self.sub.put(b); self.title.step(dt); self.sub.step(dt)
        self.w.to, self.h.to, self.tile.to = self.width_for(a, b, s), s.H, s.TILE
        for q in (self.w, self.h, self.tile): q.step(dt)
        c = QColor(s.accent); k = 1 - math.exp(-dt / .12); self.rgb = [v + (t - v) * k for v, t in zip(self.rgb, (c.red(), c.green(), c.blue()))]
        if now > self.until:                              # fold back into the tile, then drop away
            self.open.to = 1. if self.calm else 0.
            if self.calm or self.open.x < .22: self.inn.to = 0.
        else: self.inn.to = 1.; self.open.to = 1. if self.age > .13 else 0.
        self.inn.step(dt); self.open.step(dt)
        if self.inn.to == 0. and self.inn.x < .02: self.hide(); self.scene = self.old = None; self.inn.x = self.open.x = 0.; return False
        self.update(); return True

    # -- pieces
    def warm(self):
        if self.art is None: self.build()
        for n in ('headset', 'speakers'):
            for a in ('dial', 'zero'): self.art[a].arc_lights(n, self.m.edge(n))
            self.art['side'].side_light(n, self.m.edge(n), int(n == 'speakers'))

    def build(self):
        k = self.dpr = self.devicePixelRatioF(); r = self.RAD; self.sb = 20.; n = round((2 * (r + self.sb) + 40) * k)
        im = Image.new('L', (n, n), 0); b = self.sb * k; ImageDraw.Draw(im).rounded_rectangle([b, b, n - b, n - b], r * k, fill=185); a = np.zeros((n, n, 4), np.float32); a[..., 3] = np.asarray(im.filter(ImageFilter.GaussianBlur(8.5 * k)), np.float32) / 255.; self.shade = to_pix(a)
        t = Sync.TILE / 64.; self.art = dict(dial=Amp(t, k, self.m, mini=True), zero=Amp(Scene.TILE / 64., k, self.puppets['zero'], mini=True), side=Amp(Scene.TILE / 32., k, self.puppets['side'], crop=(24., 91., 32., 32.)))
        T = round(Scene.TILE * k); self.key = art_pix('button', T, k)
        im = art('body').convert('RGBA'); e = im.size[0] / (BW + 2 * MX); box = [(25 + MX) * e, (120.5 + MY) * e, (55 + MX) * e, (150.5 + MY) * e]
        pad = Image.new('RGBA', (im.size[0], im.size[1] + 200), (0, 0, 0, 0)); pad.paste(im, (0, 0)); a = np.asarray(pad.resize((T, T), Image.LANCZOS, box=tuple(box)), np.float32) / 255.
        yy, xx = np.mgrid[0:T, 0:T].astype(np.float32) / T; lip = 16.5 / 30.; g = np.random.default_rng(4).normal(0, .007, (T, T)).astype(np.float32); desk = (.225 + g) * (1 - .66 * np.exp(-np.maximum(yy - lip, 0) / .075)); f = np.ones((T, T, 4), np.float32); f[..., :3] = a[..., :3] * a[..., 3:] + (np.stack([desk * .97, desk, desk * 1.07], -1)) * (1 - a[..., 3:]); self.edge = to_pix(f, k)

    def chrome(self, T, paint):
        """A tile of white plastic with something on it, corners and edges finished."""
        k = self.dpr; pix = QPixmap(max(1, round(T * k)), max(1, round(T * k))); pix.setDevicePixelRatio(k); pix.fill(Qt.transparent); q = QPainter(pix); q.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing | QPainter.SmoothPixmapTransform)
        r = 18.; shape = QPainterPath(); shape.addRoundedRect(QRectF(0, 0, T, T), r, r); q.setClipPath(shape); paint(q); q.setClipping(False); q.setOpacity(1.)
        g = QLinearGradient(0, 0, 0, T); g.setColorAt(0, QColor(255, 255, 255, 210)); g.setColorAt(.4, QColor(255, 255, 255, 46)); g.setColorAt(1, QColor(0, 0, 0, 80)); q.setBrush(Qt.NoBrush); q.setPen(QPen(g, 1.1)); q.drawRoundedRect(QRectF(.55, .55, T - 1.1, T - 1.1), r - .5, r - .5); q.end(); return pix

    # -- one frame
    def paintEvent(self, e):
        s = self.scene
        if s is None or self.art is None: return
        p = QPainter(self); p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing | QPainter.SmoothPixmapTransform); vis = max(0., min(1., self.inn.x * 1.25)); C = QPointF(self.width() / 2, self.height() - self.PAD - self.MH / 2 + (self.MH - self.h.x) / 2)
        if not self.calm: z = .80 + .20 * self.inn.x; p.translate(C.x(), C.y() + 30 * (1 - self.inn.x)); p.scale(z, z); p.translate(-C)
        H, T, op = self.h.x, self.tile.x, max(0., self.open.x); shut = T + 2 * self.GAP; W = shut + (self.w.x - shut) * op; H = shut + (H - shut); r = QRectF(C.x() - W / 2, C.y() - H / 2, W, H); rad = min(self.RAD, H / 2); acc = QColor(*[int(max(0, min(255, v))) for v in self.rgb])
        # shadow, stretched from one small picture
        k = self.dpr; b = self.sb; key = (round((W + 2 * b) * k), round((H + 2 * b) * k)); p.setOpacity(vis)
        if self.cast is None or self.cast[0] != key:
            n = self.shade.width(); m = round((self.RAD + b + 6) * k); X, Y = key; m = min(m, X // 2, Y // 2); pix = QPixmap(X, Y); pix.fill(Qt.transparent); q = QPainter(pix); xs, ys, us = (0, m, X - m, X), (0, m, Y - m, Y), (0, m, n - m, n)
            for i in range(3):
                for j in range(3):
                    if xs[i + 1] > xs[i] and ys[j + 1] > ys[j]: q.drawPixmap(QRectF(xs[i], ys[j], xs[i + 1] - xs[i], ys[j + 1] - ys[j]), self.shade, QRectF(us[i], us[j], us[i + 1] - us[i], us[j + 1] - us[j]))
            q.end(); pix.setDevicePixelRatio(k); self.cast = (key, pix)
        p.drawPixmap(QPointF(r.left() - b, r.top() - b + 7), self.cast[1])
        # slab
        shape = QPainterPath(); shape.addRoundedRect(r, rad, rad); g = QLinearGradient(r.topLeft(), r.bottomLeft()); g.setColorAt(0, QColor(44, 49, 57, 248)); g.setColorAt(1, QColor(22, 25, 30, 248)); p.fillPath(shape, g)
        tc = QPointF(r.left() + self.GAP + T / 2, C.y()); g = QRadialGradient(tc, 90 + T); [g.setColorAt(a, fade(acc, v)) for a, v in ((0, .42), (.38, .20), (.7, .06), (1, 0))]; p.fillPath(shape, g)
        g = QLinearGradient(r.topLeft(), r.bottomLeft()); g.setColorAt(0, QColor(255, 255, 255, 84)); g.setColorAt(.35, QColor(255, 255, 255, 18)); g.setColorAt(1, QColor(255, 255, 255, 12)); p.setPen(QPen(g, 1)); p.setBrush(Qt.NoBrush); p.drawRoundedRect(r.adjusted(.5, .5, -.5, -.5), rad - .5, rad - .5)
        p.setClipPath(shape)
        if self.shine < .8 and not self.calm:                                       # light runs across when it catches
            x = r.left() - 90 + (W + 180) * ease(self.shine / .8); g = QLinearGradient(x - 80, r.top(), x + 80, r.top() + 46); g.setColorAt(0, fade(acc, 0.)); g.setColorAt(.5, fade(acc.lighter(140), .34)); g.setColorAt(1, fade(acc, 0.)); p.fillRect(r, g)
        # words and picture on the right
        seen = vis * seg(op, .45, .95); tx = r.left() + self.GAP + T + 20; mid = C.y(); right = r.right() - (s.RIGHT) / 2 - 4
        if seen > 0:
            self.title.draw(p, tx, mid - 1, font('Wide', 22), TEXT, seen); self.sub.draw(p, tx, mid + 23, font('Regular', 14.5), SOFT, seen); u = ease(self.xf)
            if self.old and u < 1: p.setOpacity(seen * max(0., 1 - 2 * u)); self.old.right(p, QPointF(right, mid))
            p.setOpacity(seen * (max(0., 2 * u - 1) if self.old else 1.)); s.right(p, QPointF(right, mid))
        # tile
        p.setOpacity(vis); at = QPointF(tc.x() - T / 2, tc.y() - T / 2); p.setPen(Qt.NoPen)
        for i in range(6): p.setBrush(QColor(0, 0, 0, 20)); p.drawRoundedRect(QRectF(at.x() - i * .7, at.y() + 2 + i * .5, T + i * 1.4, T + i * 1.), 18 + i * .7, 18 + i * .7)
        def paint(q):
            u = ease(self.xf)
            for sc, a, dy in (((self.old, 1., -T * u), (s, 1., T * (1 - u))) if self.old else ((s, 1., 0.),)):
                q.save(); q.translate(0, dy); q.scale(T / sc.TILE, T / sc.TILE); sc.tile(q, sc.TILE); q.restore()
        p.drawPixmap(at, self.chrome(T, paint))
