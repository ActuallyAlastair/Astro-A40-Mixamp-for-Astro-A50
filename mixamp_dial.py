"""Everything that moves on screen: the amp and its lights.
The body is a finished render (art/) laid out like the real one: same proportions, same places for
the dials and buttons. The lights are worked out against it here, from a second render that says
where light from each part of the arc lands. Sizes are in mm of the real body, 80 x 137.
"""
import math
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw, ImageFilter
from PySide6.QtCore import Qt, QPointF, QRectF, QTimer, Signal
from PySide6.QtGui import (QImage, QPixmap, QPainter, QColor, QPen, QFont, QPainterPath, QLinearGradient,
                           QRadialGradient, QFontMetricsF)
from PySide6.QtWidgets import QWidget

ART = Path(__file__).resolve().parent / 'art'
TEXT = '#EDF0F4'; SOFT = '#A2ABB7'; FAINT = '#66707D'
LIGHT = dict(headset='#35E0B4', speakers='#FFA93B', ps5='#5B8DFF', target='#FF6F91', off='#7C8795')
NAME = dict(headset='Headset', speakers='Speakers', ps5='PS5 mode')
STEPS = 21                                  # the A50 has 21 volume steps, so the arc has 21 lights
LAMP = dict(headset=(.0, .78, .47), speakers=(1., .37, .02), ps5=(.07, .25, 1.), target=(1., .07, .22), off=(.45, .5, .56))   # linear light
STEEP = [[i * 6 / 21, float(i)] for i in range(22)]


def font(style, px, tab=False):
    f = QFont('MixAmp ' + style); f.setPixelSize(max(6, round(px))); f.setHintingPreference(QFont.PreferNoHinting)
    if tab:
        try: f.setFeature(QFont.Tag('tnum'), 1)
        except Exception: pass
    return f


def interp(x, pts):
    if x <= pts[0][0]: return pts[0][1]
    for (a, u), (b, w) in zip(pts, pts[1:]):
        if x <= b: return u + (w - u) * (x - a) / max(b - a, 1e-9)
    return pts[-1][1]


def to_pix(rgba, dpr=1.):
    """float or uint8 premultiplied RGBA array -> pixmap"""
    a = np.ascontiguousarray(rgba if rgba.dtype == np.uint8 else (np.clip(rgba, 0, 1) * 255 + .5).astype(np.uint8))
    q = QImage(a.data, a.shape[1], a.shape[0], a.shape[1] * 4, QImage.Format_RGBA8888_Premultiplied)
    p = QPixmap.fromImage(q.convertToFormat(QImage.Format_ARGB32_Premultiplied)); p.setDevicePixelRatio(dpr)
    return p


def rgb(hexcol): c = QColor(hexcol); return np.array([c.redF(), c.greenF(), c.blueF()], np.float32)


_src = {}
def art(name):
    if name not in _src: _src[name] = Image.open(ART / (name + '.webp')).copy()
    return _src[name]


def art_pix(name, px, dpr):
    im = art(name).convert('RGBA').resize((px, px), Image.LANCZOS, reducing_gap=2.)
    a = np.asarray(im, np.float32) / 255.; a = a.copy(); a[..., :3] *= a[..., 3:]
    return to_pix(a, dpr)


# ---------------------------------------------------------------- movement
class Spring:
    """Critically damped: quick, no overshoot, and smooth at any frame rate."""
    def __init__(self, x=0., w=30.): self.x = self.to = float(x); self.v = 0.; self.w = w
    def step(self, dt):
        d = self.x - self.to; k = self.v + self.w * d; e = math.exp(-self.w * dt)
        self.x = self.to + (d + k * dt) * e; self.v = (self.v - self.w * k * dt) * e
        if abs(self.x - self.to) < 4e-4 and abs(self.v) < 4e-3: self.x = self.to; self.v = 0.; return False
        return True


class Model:
    """What the dial shows. Fed by the engine process; stepped once per frame."""
    def __init__(self):
        self.profile = dict(headset=STEEP); self.has_profile = False
        self.mode = 'headset'; self.live = False; self.held = False; self.level = None
        self.th = None; self.theta = Spring(3., 34.); self.trail = Spring(3., 11.)
        self.lit = Spring(0., 26.); self.small = Spring(-90., 13.); self.seen = Spring(0., 12.)
        self.mix = dict(headset=1.); self.glow = [0.] * STEPS; self.flash = [0.] * STEPS
        self.moved = -9.; self.target = None; self.aim = None; self.edges = {}
        self.pulse = 0.; self.wait = False; self.bottom = False; self.guide = Spring(0., 9.); self.boost = [0.] * STEPS
        self.caught = None; self.catch_at = 0.; self.awake = 0.

    def pts(self, mode=None):
        return self.profile.get(mode or self.mode) or self.profile.get('headset') or STEEP

    def theta_of(self, level, mode=None):
        return interp(level, sorted((l, t) for t, l in self.pts(mode)))

    def set_profile(self, p):
        self.has_profile = bool(p); self.profile = p or dict(headset=STEEP); self.edges = {}

    def edge(self, mode=None):
        mode = mode if mode in self.profile else 'headset'
        if mode not in self.edges: self.edges[mode] = [self.theta_of(i, mode) for i in range(STEPS + 1)]
        return self.edges[mode]

    def set_mode(self, mode):
        self.mode = mode
        if self.aim is None and mode in ('headset', 'speakers'): self.small.to = -90. if mode == 'headset' else 90.

    def set_target(self, big, small):
        self.target = big; self.aim = small
        if big is not None: self.theta.to = big
        if small: self.small.to = dict(game=-135., voice=135., centre=0.)[small]
        elif big is None: self.set_mode(self.mode)

    def set_theta(self, th, now):
        if self.target is not None: return
        lo = self.edge()[0]
        if th is not None: self.bottom = False
        if th is None:                      # silent below 0, or no clear reading: rest where it was heading
            if self.th is not None and self.th < lo + .9: self.theta.to = max(0., lo - .25); self.bottom = True; self.awake = 0.
            self.th = None; return
        if self.th is None or abs(th - self.theta.to) > .012:
            if self.th is not None and abs(th - self.theta.to) > .03: self.moved = now; self.awake = 0.
            self.theta.to = th
        self.th = th

    def step(self, dt, now):
        busy = self.theta.step(dt); self.trail.to = self.theta.x
        busy |= self.trail.step(dt); busy |= self.small.step(dt)
        on = self.live and self.level is not None and self.mode != 'ps5'
        self.seen.to = 1. if on else 0.; busy |= self.seen.step(dt)
        if on:
            # In control and turning: the lights follow your hand. Otherwise they show the real volume.
            if self.held and self.th is not None and now - self.moved < .4:
                self.lit.to = interp(self.theta.to, self.pts()); busy = True
                if self.mode == 'headset': self.lit.to = float(round(self.lit.to))
            else: self.lit.to = float(self.level)
        busy |= self.lit.step(dt)
        for i in range(STEPS):
            want = 1. if self.mode == 'ps5' and self.live else max(0., min(1., self.lit.x - i)) * self.seen.x * (1. - .62 * self.guide.x)
            g = self.glow[i]
            if want > .5 and g <= .5 and self.mode != 'ps5' and self.guide.to == 0.: self.flash[i] = 1.
            g += (want - g) * (1 - math.exp(-dt / (.03 if want > g else .13)))
            if abs(g - want) < .004: g = want
            else: busy = True
            self.glow[i] = g
            if self.flash[i] > 0:
                self.flash[i] *= math.exp(-dt / .16); busy = True
                if self.flash[i] < .01: self.flash[i] = 0.
        want = self.mode if self.live else 'off'
        for k in set(self.mix) | {want}:
            a = self.mix.get(k, 0.); b = 1. if k == want else 0.
            a += (b - a) * (1 - math.exp(-dt / .11))
            if abs(a - b) < .01: a = b
            else: busy = True
            if a or k == want: self.mix[k] = a
            else: self.mix.pop(k, None)
        go = self.waiting; self.guide.to = 1. if go else 0.; busy |= self.guide.step(dt)
        if go or self.target is not None or self.aim is not None or self.guide.x > .01:
            self.awake += dt                          # guide for a while, then hold still until something changes
            if self.awake < 30.: self.pulse += dt; busy = True
        else: self.pulse = self.awake = 0.
        self.boost = [0.] * STEPS
        if self.guide.x > .01 and self.target is None:
            here = interp(self.theta.x, self.pts()); u = (self.pulse % 1.6) / 1.25; u = min(1., u); e = u * u * (3 - 2 * u); span = 9. if self.bottom else max(here, 1.5); fade = min(1., (1. - u) * 5, u * 8)
            x = span * e if self.bottom else span * (1 - e); way = -1 if self.bottom else 1
            for i in range(STEPS):
                d = (i + .5 - x) * way; self.boost[i] = self.guide.x * fade * (math.exp(-(d / .8) ** 2) if d < 0 else math.exp(-d / 2.4))
            if not self.bottom: self.boost[0] = max(self.boost[0], self.guide.x * (.62 + .38 * math.sin(self.pulse * 2 * math.pi / 1.6 - 1.2)))
        if self.caught is not None:
            self.caught += dt; busy = True; front = self.caught * 34.; f = max(0., 1 - self.caught / .75)
            for i in range(STEPS): self.boost[i] = max(self.boost[i], f * math.exp(-((abs(i + .5 - self.catch_at) - front) / 2.2) ** 2))
            if self.caught > 1.5: self.caught = None
        return busy

    def catch(self):
        """The dial has taken over."""
        self.caught = 0.; self.catch_at = interp(self.theta.to, self.pts()); self.wait = False

    @property
    def waiting(self):
        """The dial has not taken over yet, so turning it does nothing: show the way."""
        return (self.wait and self.live and self.target is None and self.aim is None and self.mode in ('headset', 'speakers')
                and self.level is not None and (self.level > .3 or self.th is not None))

    @property
    def silent(self): return self.live and self.mode != 'ps5' and self.level is not None and self.level < .3 and not self.wait


# ---------------------------------------------------------------- icons (drawn, one stroke weight)
def icon(p, kind, c, s, col, width=None):
    p.save(); p.translate(c); p.scale(s / 24, s / 24)
    p.setPen(QPen(QColor(col), width or 1.7, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)); p.setBrush(Qt.NoBrush)
    if kind == 'headset':
        path = QPainterPath(QPointF(-8.5, 3)); path.lineTo(-8.5, -.5)
        path.arcTo(QRectF(-8.5, -9, 17, 17), 180, -180); path.lineTo(8.5, 3); p.drawPath(path)
        p.setBrush(QColor(col))
        p.drawRoundedRect(QRectF(-9.4, 1.4, 3.8, 6.6), 1.6, 1.6); p.drawRoundedRect(QRectF(5.6, 1.4, 3.8, 6.6), 1.6, 1.6)
    elif kind == 'speakers':
        p.drawRoundedRect(QRectF(-6.5, -10, 13, 20), 2.4, 2.4); p.drawEllipse(QPointF(0, 3.3), 3.7, 3.7)
        p.setBrush(QColor(col)); p.drawEllipse(QPointF(0, -5.2), 1.1, 1.1); p.drawEllipse(QPointF(0, 3.3), .6, .6)
    elif kind == 'ps5':
        path = QPainterPath(QPointF(-5.5, -6)); path.lineTo(5.5, -6)
        path.cubicTo(9, -6, 10, -2, 10.6, 3); path.cubicTo(11, 7.4, 7.6, 8.4, 5.8, 5); path.lineTo(4.6, 2.8)
        path.lineTo(-4.6, 2.8); path.lineTo(-5.8, 5); path.cubicTo(-7.6, 8.4, -11, 7.4, -10.6, 3)
        path.cubicTo(-10, -2, -9, -6, -5.5, -6); p.drawPath(path)
        p.drawLine(QPointF(-6.6, -1.7), QPointF(-3.4, -1.7)); p.drawLine(QPointF(-5, -3.3), QPointF(-5, -.1))
        p.setBrush(QColor(col)); p.setPen(Qt.NoPen)
        for x, y in ((5, -3.4), (5, 0), (3.3, -1.7), (6.7, -1.7)): p.drawEllipse(QPointF(x, y), .85, .85)
    elif kind == 'power':
        p.drawArc(QRectF(-7, -6.2, 14, 14), 128 * 16, 284 * 16); p.drawLine(QPointF(0, -8.4), QPointF(0, -.6))
    elif kind == 'eq':
        for x, h in ((-6.6, 13), (-2.2, 8), (2.2, 5), (6.6, 9.5)): p.drawLine(QPointF(x, 6.5), QPointF(x, 6.5 - h))
    elif kind == 'surround':
        path = QPainterPath(QPointF(-7.2, 3)); path.lineTo(-7.2, .5); path.arcTo(QRectF(-7.2, -7.5, 14.4, 15), 180, -180); path.lineTo(7.2, 3); p.drawPath(path)
        p.drawLine(QPointF(-3, -1), QPointF(-3, 5.5)); p.drawLine(QPointF(0, -2.4), QPointF(0, 7)); p.drawLine(QPointF(3, -1), QPointF(3, 5.5))
        p.setBrush(QColor(col)); p.drawRoundedRect(QRectF(-8.6, 1.6, 2.6, 5.4), 1.2, 1.2); p.drawRoundedRect(QRectF(6, 1.6, 2.6, 5.4), 1.2, 1.2)
    elif kind == 'ok':
        p.drawPolyline([QPointF(-5.5, .5), QPointF(-1.5, 4.5), QPointF(6, -4.5)])
    elif kind == 'bad':
        p.drawLine(QPointF(-4.5, -4.5), QPointF(4.5, 4.5)); p.drawLine(QPointF(4.5, -4.5), QPointF(-4.5, 4.5))
    elif kind == 'warn':
        p.drawLine(QPointF(0, -6), QPointF(0, 1.6)); p.setBrush(QColor(col)); p.drawEllipse(QPointF(0, 5.8), .5, .5)
    p.restore()


def _path(*pts):
    p = QPainterPath(QPointF(*pts[0]))
    for q in pts[1:]: p.lineTo(*q)
    return p


def _round(x, y, w, h, r): p = QPainterPath(); p.addRoundedRect(QRectF(x, y, w, h), r, r); return p
def _circle(x, y, r): p = QPainterPath(); p.addEllipse(QPointF(x, y), r, r); return p


def _band(): p = QPainterPath(QPointF(-8.5, 3)); p.lineTo(-8.5, -.5); p.arcTo(QRectF(-8.5, -9, 17, 17), 180, -180); p.lineTo(8.5, 3); return p


STROKES = dict(                             # (outline, filled in once drawn)
    headset=[(_band(), False), (_round(-9.4, 1.4, 3.8, 6.6, 1.6), True), (_round(5.6, 1.4, 3.8, 6.6, 1.6), True)],
    speakers=[(_round(-6.5, -10, 13, 20, 2.4), False), (_circle(0, 3.3, 3.7), False), (_circle(0, -5.2, 1.1), True)],
    pc=[(_round(-10, -8, 20, 13, 1.8), False), (_path((0, 5), (0, 8.6)), False), (_path((-4.5, 8.6), (4.5, 8.6)), False)],
    ok=[(_path((-6, .5), (-1.8, 4.8), (6.6, -5)), False)], slash=[(_path((-8.5, 8.5), (8.5, -8.5)), False)])


def draw_on(p, strokes, c, size, col, t, width=1.7, fill=1.):
    """Draws an icon as a pen would, stroke after stroke. t runs 0 to 1."""
    p.save(); p.translate(c); p.scale(size / 24, size / 24); col = QColor(col); n = len(strokes); each = 1 / (1 + .45 * (n - 1))
    for i, (path, solid) in enumerate(strokes):
        u = max(0., min(1., (t - i * .45 * each) / each)); u = u * u * (3 - 2 * u)
        if u <= 0: continue
        if u >= 1: part = path
        else:
            part = QPainterPath(path.pointAtPercent(0.)); k = max(2, int(48 * u))
            for j in range(1, k + 1): part.lineTo(path.pointAtPercent(u * j / k))
        f = QColor(col); f.setAlphaF(col.alphaF() * max(0., (u - .6) / .4) * fill); p.setBrush(f if solid else Qt.NoBrush); p.setPen(QPen(col, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)); p.drawPath(part)
    p.restore()


# ---------------------------------------------------------------- the amp
BW, BH, MX, MY = 80., 137., 14., 9.         # body, and the margin round it in the render (room for its shadow)
BIG, SMALL = (40., 52.), (40., 107.)        # dial centres on the face
BIG_TOP, SMALL_TOP = (40., 50.87, 23.0), (40., 107.27, 8.72)      # their grey tops as seen from above: x, y, radius
R0, R1, Q0, Q1 = 27.5, 30.4, 12.0, 13.3     # printed arcs: inner and outer edge, big and small
BUTTONS = dict(power=(18., 18.), eq=(19.8, 84.5), surround=(60.2, 84.5))
TAB = (29.7, 0., 20.6, 14.8)
SECTORS = 36                                # the light render has one picture per 5 degrees of the arc
INK = QColor(70, 71, 68)


def ang(th): return math.radians(180 - 30 * th)


def lin(a): return np.power(np.clip(a, 0, 1), 2.2)
def unlin(a): return np.power(np.clip(a, 0, 1), 1 / 2.2)


def over(b, t, k=None):
    """The see-through picture that turns b into t when laid on top."""
    a = np.maximum((t - b) / (1.004 - b), (b - t) / (b + .004)).max(-1, keepdims=True); a = np.clip(a, 0, 1)
    if k is not None: a = a * k[..., None]; t = b + (t - b) * k[..., None]
    return np.concatenate([np.clip(t - (1 - a) * b, 0, a), a], -1)


class Amp:
    """The body at one size. k = device pixels per mm. mini = just the big dial on its white plastic.
    crop = any other piece of it (x, y, w, h in mm)."""
    def __init__(self, ppm, dpr, model, mini=False, crop=None):
        self.ppm, self.dpr, self.k, self.m, self.mini, self.crop = ppm, dpr, ppm * dpr, model, mini, crop
        self.x0, self.y0, w, h = crop or ((8., 19., 64., 64.) if mini else (-MX, -MY, BW + 2 * MX, BH + 2 * MY))
        self.W, self.H = round(w * self.k), round(h * self.k); size = (self.W, self.H)
        def cut(name, mode):
            im = art(name).convert(mode)
            if not crop: return np.asarray(im.resize(size, Image.LANCZOS, reducing_gap=2.), np.float32) / 255.
            e = im.size[0] / (BW + 2 * MX); return np.asarray(im.resize(size, Image.LANCZOS, box=((crop[0] + MX) * e, (crop[1] + MY) * e, (crop[0] + MX + w) * e, (crop[1] + MY + h) * e), reducing_gap=2.), np.float32) / 255.
        a = cut('dial' if mini else 'body', 'RGBA')
        rgb_, al = a[..., :3], a[..., 3:]
        if mini: self.base = np.concatenate([rgb_, np.ones_like(al)], -1)
        else:
            sh = cut('shade', 'L')[..., None]
            self.base = np.concatenate([rgb_ * al, al + (1 - al) * sh], -1)         # body, then its shadow on whatever is behind
        self.bodies = {}; self.lights = {}; self.traced = {}; self.slots = {}; self.run = {}

    def at(self, x, y): return QPointF((x - self.x0) * self.ppm, (y - self.y0) * self.ppm)

    # -- printing: the parts that never change, for one set of dial ends
    def body(self, edges):
        key = tuple(edges)
        if key not in self.bodies:
            if len(self.bodies) > 3: self.bodies.clear()
            pix = to_pix(self.base.copy(), self.dpr); p = QPainter(pix); p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing); self.ink(p, edges); p.end()
            q = pix.toImage().convertToFormat(QImage.Format_RGBA8888_Premultiplied)
            arr = np.frombuffer(q.constBits(), np.uint8).reshape(q.height(), q.bytesPerLine())[:, :q.width() * 4].reshape(q.height(), q.width(), 4)
            self.bodies[key] = (pix, arr.astype(np.float32) / 255.)
        return self.bodies[key]

    def ring(self, c, r0, r1, a0, a1):
        """A piece of a printed arc, from angle a0 to a1 (degrees, anticlockwise from 3 o'clock)."""
        c = self.at(*c); path = QPainterPath(); o, n = r1 * self.ppm, r0 * self.ppm; ro = QRectF(c.x() - o, c.y() - o, 2 * o, 2 * o); ri = QRectF(c.x() - n, c.y() - n, 2 * n, 2 * n)
        path.arcMoveTo(ro, a0); path.arcTo(ro, a0, a1 - a0); path.arcTo(ri, a1, a0 - a1); path.closeSubpath(); return path

    def ink(self, p, edges):
        s = self.ppm; p.setPen(Qt.NoPen); p.setBrush(QColor(60, 62, 60, 62))
        for t0, t1 in ((0., edges[0] - .05), (edges[-1] + .05, 6.)):                  # the ends that do nothing: plain print
            if t1 > t0 + .02: p.setBrush(QColor(60, 62, 60, 40)); p.drawPath(self.ring(BIG, R0, R1, 180 - 30 * t0, 180 - 30 * t1))
        for i in range(STEPS):                                                        # one window per volume step
            a0, a1 = 180 - 30 * edges[i], 180 - 30 * edges[i + 1]; g = min(.42, (a0 - a1) * .16)
            p.setBrush(QColor(52, 55, 55, 92)); p.drawPath(self.ring(BIG, R0, R1, a0 - g, a1 + g))
        if self.mini: return
        c = self.at(*BIG); q = 29. * s; p.setBrush(Qt.NoBrush); p.setPen(QPen(QColor(60, 62, 60, 80), .28 * s, Qt.SolidLine, Qt.FlatCap))
        p.drawArc(QRectF(c.x() - q, c.y() - q, 2 * q, 2 * q), round(-3.5 * 16), round(-173 * 16))
        p.setPen(QPen(QColor(60, 62, 60, 120), .32 * s, Qt.SolidLine, Qt.FlatCap))
        for x in (-1, 1): p.drawLine(QPointF(c.x() + x * 27.3 * s, c.y() + .9 * s), QPointF(c.x() + x * 31.4 * s, c.y() + .9 * s))
        def text(x, y, t, px, col, style='Medium'):
            p.setFont(font(style, px * s)); p.setPen(col); o = self.at(x, y); p.drawText(QRectF(o.x() - 90, o.y() - 30, 180, 60), Qt.AlignCenter, t)
        grey = QColor(70, 72, 70, 190)
        for th, t in ((edges[0], '0'), (self.mid(edges), '50'), (edges[-1], '100')):
            rr = 33.6 if t == '50' else 34.0 if t == '0' else 35.0; text(BIG[0] + rr * math.cos(ang(th)), BIG[1] - (rr - (.6 if t == '50' else 0)) * math.sin(ang(th)), t, 2.7, grey)
        p.setPen(Qt.NoPen); p.setBrush(QColor(52, 55, 55, 175))
        for a in (0, 180): p.drawPath(self.ring(SMALL, Q0, Q1, a + 50, a - 50))
        p.setBrush(QColor(60, 62, 60, 34)); p.drawPath(self.ring(SMALL, Q0, Q1, 124, 56))
        text(19.4, 105.7, 'GAME', 2.75, grey); text(60.9, 105.7, 'VOICE', 2.75, grey)
        for kind, (x, y) in BUTTONS.items(): icon(p, kind, self.at(x, y), 5.0 * s, INK, 2.1)
        for kind in ('eq', 'surround') if not self.crop else (): x, y = BUTTONS[kind]; text(x, y + 7.6, 'Leave alone', 2.15, QColor(176, 38, 52, 235))

    def mid(self, edges): return 3.

    # -- light
    def trace(self, i):
        """Where light from sector i of the arc lands (36 and 37: the small arcs), cut to its useful part."""
        if i not in self.traced:
            im = art(f'lit{i:02d}').convert('L'); e = im.size[0] / (BW + 2 * MX); w, h = im.size
            box = ((self.x0 + MX) * e, (self.y0 + MY) * e, min(w, (self.x0 + MX + self.W / self.k) * e), min(h, (self.y0 + MY + self.H / self.k) * e))
            a = np.asarray(im.resize((self.W, self.H), Image.BILINEAR, box=box), np.float32) / 255.
            self.traced[i] = a * a * 2.
        return self.traced[i]

    def lamp(self, colour, edges, shape, sectors, reach=None):
        """One light, lit: the window in the print, its glow inside the plastic, and what it throws around.
        shape = (centre, r0, r1, a0, a1) with angles in radians. Returns pixmap and position."""
        (cx, cy), r0, r1, a0, a1 = shape; am = (a0 + a1) / 2; rm = (r0 + r1) / 2; k = self.k; hw = abs(a0 - a1) / 2
        reach = reach or 12.5 + hw * rm
        mx, my = cx + rm * math.cos(am), cy - rm * math.sin(am)
        ix = max(0, round((mx - reach - self.x0) * k)); iy = max(0, round((my - reach - self.y0) * k)); jx = min(self.W, round((mx + reach - self.x0) * k)); jy = min(self.H, round((my + reach - self.y0) * k))
        b = self.body(edges)[1][iy:jy, ix:jx]
        yy, xx = np.mgrid[iy:jy, ix:jx].astype(np.float32); x = (xx + .5) / k + self.x0 - cx; y = -((yy + .5) / k + self.y0 - cy); r = np.hypot(x, y)
        d = np.abs(np.angle(np.exp(1j * (np.arctan2(y, x) - am)))).astype(np.float32)
        dist = np.maximum(np.abs(r - rm) - (r1 - r0) / 2, (d - hw) * r); core = np.clip(.5 - dist * k, 0, 1)
        far = np.hypot(np.maximum(np.abs(r - rm) - (r1 - r0) / 2, 0), np.maximum(d - hw, 0) * r)
        glow = .50 * np.exp(-far / .75) + .30 * np.exp(-far / 2.6) + .13 * np.exp(-far / 7.)
        top = BIG_TOP if r1 > 20 else SMALL_TOP; inside = np.clip(((top[2] + (2.6 if r1 > 20 else 1.7)) - np.hypot(x + cx - top[0], y - cy + top[1])) * 1.4 + .5, 0, 1)
        glow *= 1 - inside                                                         # the dial stands above the plastic: no glow through it
        thrown = sum((w * self.trace(i)[iy:jy, ix:jx] for i, w in sectors), np.zeros_like(r))
        c = np.array(LAMP[colour], np.float32); l = lin(b[..., :3])
        hot = np.exp(-((r - rm) / ((r1 - r0) * .22)) ** 2)[..., None]
        t = l * (1 - np.clip(glow * 1.25, 0, .9)[..., None] * (1 - c) * .92) + c * (glow * .42 + thrown * 2.6)[..., None]
        lit = c * .92 + .035 + hot * (.30 + .34 * c)
        t = t * (1 - core[..., None]) + lit * core[..., None]
        edge = np.clip((reach - np.maximum(np.abs(xx / k + self.x0 - mx), np.abs(yy / k + self.y0 - my))) / (reach * .4), 0, 1) * b[..., 3]
        return to_pix(over(b[..., :3], unlin(t), edge * edge * (3 - 2 * edge)), self.dpr), QPointF(ix / self.dpr, iy / self.dpr)

    def arc_lights(self, colour, edges):
        key = (colour, tuple(edges))
        if key not in self.lights:
            if len(self.lights) > 9: self.lights.pop(next(iter(self.lights)))
            out = []
            for i in range(STEPS): out.append(self.step_light(colour, edges, edges[i], edges[i + 1]))
            self.lights[key] = out
        return self.lights[key]

    def settled(self, name, edges, n):
        """The first n lights, fully lit, as one picture. Grows by one light at a time as the dial turns up."""
        lamps = self.arc_lights(name, edges); key = tuple(edges); old = self.run.get(name)
        if old is None or old[0] != key or old[2] > n:
            x0 = min(q.x() for _, q in lamps); y0 = min(q.y() for _, q in lamps); x1 = max(q.x() + s.width() / self.dpr for s, q in lamps); y1 = max(q.y() + s.height() / self.dpr for s, q in lamps)
            pix = QPixmap(round((x1 - x0) * self.dpr), round((y1 - y0) * self.dpr)); pix.setDevicePixelRatio(self.dpr); pix.fill(Qt.transparent); old = [key, QPointF(x0, y0), 0, pix]
        if old[2] < n:
            q = QPainter(old[3])
            for s, at in lamps[old[2]:n]: q.drawPixmap(at - old[1], s)
            q.end(); old[2] = n
        self.run[name] = old; return old

    def step_light(self, colour, edges, t0, t1):
        a, b = t0 * SECTORS / 6, t1 * SECTORS / 6; sec = [(i, min(b, i + 1) - max(a, i)) for i in range(max(0, int(a)), min(SECTORS, int(math.ceil(b))))]
        g = math.radians(min(.42, 30 * (t1 - t0) * .16)); return self.lamp(colour, edges, (BIG, R0, R1, ang(t0) - g, ang(t1) + g), sec)

    def side_light(self, colour, edges, voice):
        key = ('side', colour, voice)
        if key not in self.lights:
            a = 0. if voice else math.pi; h = math.radians(50); self.lights[key] = self.lamp(colour, edges, (SMALL, Q0, Q1, a + h, a - h), [(SECTORS + int(voice), 1.)], 21.)
        return self.lights[key]

    # -- the slot in a dial's grey top, worked out afresh for every angle so its shading stays true
    def slot(self, p, top, deg, lag, col, power, off=QPointF(0, 0)):
        big = top[2] > 15; key = (round(deg, 2), round(lag, 2), tuple(np.round(col, 3)), round(power, 2)); was = self.slots.get(big)
        if was and was[0] == key: p.drawPixmap(off + was[1], was[2]); return
        cx, cy, R = top; k = self.k; rc = R * (.862 if big else .80); hl, hw = (2.55, .70) if big else (1.40, .48)
        if self.mini: hw *= 1.35
        a = math.radians(90 - deg); span = math.radians(max(-70., min(70., lag))) if big and abs(lag) > .4 else 0.
        pts = [a] + ([a - span * q for q in (.25, .5, .75, 1.)] if span else []); m = 8. if big else 6.
        xs = [cx + rc * math.cos(q) for q in pts]; ys = [cy - rc * math.sin(q) for q in pts]
        ix, iy = int((min(xs) - m - self.x0) * k), int((min(ys) - m - self.y0) * k); jx, jy = int((max(xs) + m - self.x0) * k) + 1, int((max(ys) + m - self.y0) * k) + 1
        yy, xx = np.ogrid[iy:jy, ix:jx]; x = ((xx + .5) / k + self.x0 - cx).astype(np.float32); y = (cy - (yy + .5) / k - self.y0).astype(np.float32)
        ca, sa = math.cos(a), math.sin(a); u = x * ca + y * sa - rc; v = -x * sa + y * ca
        du, dv = np.abs(u) - hl, np.abs(v) - hw; d = np.maximum(du, dv); hole = np.clip(.5 - d * k, 0, 1)
        # light comes from the upper left: that wall is in shade, the far lip catches it
        lx, ly = -.62, .78; lu, lv = lx * ca + ly * sa, -lx * sa + ly * ca
        lip = np.clip(1 - np.abs(np.maximum(np.abs(u + lu * .13) - hl, np.abs(v + lv * .13) - hw)) * k * .8, 0, 1) * (1 - hole)
        shade = .055 + .10 * np.clip((-(u * lu + v * lv) / (abs(lu) * hl + abs(lv) * hw)) * .5 + .5, 0, 1) ** 2
        c = np.asarray(col, np.float32); H, W = d.shape; out = np.zeros((H, W, 4), np.float32)
        sa_ = lip * .34; out[..., :3] = (sa_ * .92)[..., None]; out[..., 3] = sa_
        if power > .01:
            wire = np.maximum(np.abs(u) - hl * .74, np.abs(v) - hw * .30); line = np.clip(.5 - wire * k, 0, 1); far = np.maximum(d, 0)
            halo = (.46 * np.exp(-far / .55) + .17 * np.exp(-far / 1.7)) * power
            if span:                                                                # a moving slot leaves light behind it
                r = np.hypot(x, y); rel = np.angle(np.exp(1j * (np.arctan2(y, x) - a))) / (-span); f = np.clip(rel, 0, 1)
                away = np.hypot(np.maximum(np.abs(r - rc) - hl * .8, 0), (rel - f) * abs(span) * rc)
                halo = np.maximum(halo, np.exp(-away / .5) * (1 - f) ** 1.6 * min(1., abs(lag) / 9) * .62 * power)
            halo *= np.clip((R - .15 - np.hypot(x, y)) * k, 0, 1)
            g = np.clip(halo, 0, 1)[..., None]; cs = unlin(c * .9 + .06); out = out * (1 - g); out[..., :3] += g * cs; out[..., 3:] += g
        h = hole[..., None]; inner = np.repeat(shade[..., None], 3, -1)
        if power > .01:
            spill = np.exp(-np.maximum(wire, 0) / .22)[..., None] * power; inner = inner + unlin(c) * spill * .55; hot = unlin(c * .55 + .45)
            inner = inner * (1 - line[..., None] * power) + hot * line[..., None] * power
        out[..., :3] = out[..., :3] * (1 - h) + np.clip(inner, 0, 1) * h; out[..., 3:] = out[..., 3:] * (1 - h) + h
        self.slots[big] = (key, QPointF(ix / self.dpr, iy / self.dpr), to_pix(out, self.dpr)); p.drawPixmap(off + self.slots[big][1], self.slots[big][2])

    # -- showing the way back into step
    def guidance(self, p, o, m, col):
        g = m.guide.x; t = m.caught
        if g < .01 and t is None: return
        cx, cy, R = BIG_TOP; s = self.ppm; c = o + self.at(cx, cy); q = 1.75 if self.mini else 1.; full = p.opacity(); lo = m.edge(m.mode)[0]; th = m.theta.x
        tint = unlin(np.asarray(col) * .82 + .10); ink = lambda a, w=0.: QColor.fromRgbF(*[float(v + (1 - v) * w) for v in tint], max(0., min(1., a)))
        cap = QPainterPath(); cap.addEllipse(c, (R - .1) * s, (R - .1) * s); p.setClipPath(cap, Qt.IntersectClip); p.setBrush(Qt.NoBrush)
        if g > .01 and m.target is None:
            A, B = 180 - 30 * th, (180 - 30 * lo if not m.bottom else 180 - 30 * (th + 2.6)); sgn = 1 if B > A else -1; total = abs(B - A); r = .565 * R * s; box = QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r)
            if total > 1.5:                                                      # a path of light on the rubber, from the slot to 0
                for w, a in ((9.5 * q ** .6, .05), (7.6 * q ** .6, .09), (5.8 * q ** .6, .13)):
                    n = max(6, int(total / 5))
                    for i in range(n):                                           # brighter towards where to go
                        u = (i + .5) / n; pen = QPen(ink(g * a * (.35 + 1.5 * u)), w * s * .62, Qt.SolidLine, Qt.FlatCap); p.setPen(pen); p.drawArc(box, round((A + sgn * total * i / n) * 16), round(sgn * total / n * 16) + sgn)
                gap = 17.5 * q ** .6; d = (m.pulse * 52.) % gap; wing, back = 2.55 * q ** .75 * s, 1.75 * q ** .75 * s
                while d < total:
                    f = min(1., d / 11.) * min(1., (total - d) / 9.); wave = .34 + .66 * (.5 + .5 * math.cos((d / total) * 5.2 - m.pulse * 7.5 + 1.)) ; a = math.radians(A + sgn * d)
                    p.save(); p.translate(c.x() + r * math.cos(a), c.y() - r * math.sin(a)); p.rotate(-math.degrees(a) - 90 * sgn)   # +x is the way to turn
                    line = [QPointF(-back, -wing), QPointF(back * .55, 0), QPointF(-back, wing)]
                    for w, k, white in ((3.4, .13, 0.), (2.2, .24, 0.), (1.05, 1., .30)): p.setPen(QPen(ink(g * f * wave * k, white), w * q ** .7 * s, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)); p.drawPolyline(line)
                    p.restore(); d += gap
            if not m.bottom:                                                     # an empty slot at 0, waiting for the real one
                near = math.exp(-total / 38.); beat = .5 + .5 * math.sin(m.pulse * 2 * math.pi / 1.6 - 1.2); a = math.radians(B); rc = .862 * R * s; grow = 1. + .10 * beat * (1 - near)
                p.save(); p.translate(c.x() + rc * math.cos(a), c.y() - rc * math.sin(a)); p.rotate(-math.degrees(a)); hl, hw = 2.55 * s * grow * 1.22, .70 * q ** .5 * s * grow * 2.05; rr = QRectF(-hl, -hw, 2 * hl, 2 * hw)
                show = g * min(1., total / 5.) * (.62 + .30 * beat + .5 * near)
                for w, k, white in ((2.8, .14, 0.), (1.7, .28, 0.), (.60, 1., .35)): p.setPen(QPen(ink(show * k, white), w * q * s, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)); p.drawRoundedRect(rr, hw * .55, hw * .55)
                p.restore()
        if t is not None:                                                        # caught: a ripple runs out from the slot
            a = math.radians(180 - 30 * th); x, y = c.x() + .862 * R * s * math.cos(a), c.y() - .862 * R * s * math.sin(a)
            for lag, k in ((0., 1.), (.13, .55)):
                u = (t - lag) / .85
                if 0 < u < 1:
                    e = 1 - (1 - u) ** 2.4; rad = (2. + 47. * e) * s
                    for w, z, white in ((5.2, .10, 0.), (2.6, .20, .1), (.8, .8, .5)): p.setPen(QPen(ink(k * z * (1 - u) ** 1.5, white), w * q * s * (1 - .5 * u))); p.drawEllipse(QPointF(x, y), rad, rad)
            u = min(1., t / 1.0); p.setPen(QPen(ink(.55 * (1 - u) ** 2, .2), 1.5 * q * s)); p.drawEllipse(c, (R - .6) * s, (R - .6) * s)
        p.setOpacity(full)

    # -- one frame
    def paint(self, p, o, body=True):
        """The body, its lights and both slots. o = where the render's top left goes."""
        m = self.m; edges = m.edge('speakers' if m.mode == 'speakers' else 'headset'); full = p.opacity()
        if body: p.drawPixmap(o, self.body(edges)[0])
        def put(s, a):
            if a > .004: p.setOpacity(full * min(1., a)); p.drawPixmap(o + s[1], s[0])
        aim = m.target is not None or m.aim is not None
        arc = not self.crop                                                      # a cropped piece only has the small dial
        if m.target is not None and arc:
            t = min(5.93, max(.07, m.target)); key = ('aim', round(t, 3), tuple(edges))
            if key not in self.lights: self.lights[key] = self.step_light('target', edges, t - .085, t + .085)
            put(self.lights[key], .80 + .20 * math.sin(m.pulse * 5))
        elif not aim and arc:
            for name, a in m.mix.items():
                if name == 'off': continue
                dim = a * (.86 if name == 'ps5' else 1.); lamps = self.arc_lights(name, edges); n = 0
                while n < STEPS and m.glow[n] == 1. and m.flash[n] == 0.: n += 1
                if n: p.setOpacity(full * dim); p.drawPixmap(o + self.settled(name, edges, n)[1], self.run[name][3])
                for s, g, fl in list(zip(lamps, m.glow, m.flash))[n:]:
                    put(s, dim * g); put(s, .55 * a * fl)                           # flares as the slot passes
                for s, b in zip(lamps, m.boost): put(s, a * b)
        if not self.mini:
            if aim:
                for v in (0, 1):
                    if m.aim == ('game', 'voice')[v]: put(self.side_light('target', edges, v), .80 + .20 * math.sin(m.pulse * 5))
            else:
                for name, v in (('headset', 0), ('speakers', 1)): put(self.side_light(name, edges, v), m.mix.get(name, 0.))
        p.setOpacity(full); mix = dict(target=1.) if aim else m.mix; tot = sum(mix.values()) or 1.
        col = sum(np.array(LAMP[n], np.float32) * a for n, a in mix.items()) / tot; on = 1 - mix.get('off', 0.) / tot
        clear = 1. if m.th is not None or aim or m.bottom else .4
        
        if arc: p.save(); self.guidance(p, o, m, col); p.restore()
        beat = 1. - m.guide.x * (.30 + .30 * math.sin(m.pulse * 2 * math.pi / 1.6)) + (.0 if m.caught is None else .9 * max(0., 1 - m.caught / .6))
        if arc: self.slot(p, BIG_TOP, (m.theta.x - 3) * 30, (m.trail.x - m.theta.x) * 30, col, beat * on * clear * (.3 if m.mode == 'ps5' and not aim else 1.) * (0. if m.aim and m.target is None else 1.), o)
        if not self.mini: self.slot(p, SMALL_TOP, m.small.x, 0., col, on * (.3 if m.mode == 'ps5' and not aim else 0. if m.target is not None and not m.aim else 1.), o)


class Dial(QWidget):
    """The left side of the window: the amp on a dark desk."""
    hint = Signal(str)
    HINTS = dict(power='The ring round this button must be white: that is PC mode.', eq='Leave EQ alone. It changes the test tones, so the dial reads wrong.',
                 surround='Leave the surround button alone. It changes the test tones, so the dial reads wrong.')

    def __init__(self, model):
        super().__init__(); self.m = model; self.setMinimumSize(520, 610); self.setAttribute(Qt.WA_OpaquePaintEvent); self.setMouseTracking(True)
        self.amp = None; self.desk = None; self.under = None; self.pools = {}; self.key = None; self.prep = []
        self.later = QTimer(self); self.later.setSingleShot(True); self.later.timeout.connect(self.build)

    def resizeEvent(self, e): self.later.start(90 if self.amp else 0)

    def geo(self):
        w, h = self.width(), self.height(); s = max(3., min((h - 44) / BH, (w - 70) / BW, 11.)); d = self.devicePixelRatioF()
        return QPointF(round((w / 2 - (BW / 2 + MX) * s) * d) / d, round((h / 2 - (BH / 2 + MY) * s) * d) / d), s

    def build(self):
        o, s = self.geo(); dpr = self.devicePixelRatioF(); key = (round(s, 2), dpr)
        if key != self.key: self.key = key; self.amp = Amp(s, dpr, self.m)
        self.desk = self.under = None; self.pools = {}; self.update(); self.prep = ['headset', 'speakers', 'ps5']; QTimer.singleShot(250, self.warm)

    def warm(self):
        """Make the other modes' lights ahead of time, so switching never stutters."""
        if not self.prep or not self.amp: return
        n = self.prep.pop(0); self.pool(n); e = self.m.edge('speakers' if n == 'speakers' else 'headset'); self.amp.arc_lights(n, e)
        if n != 'ps5': self.amp.side_light(n, e, int(n == 'speakers'))
        QTimer.singleShot(60, self.warm)

    def surface(self):
        """The desk: dark woven cloth, lit from the upper left like the amp."""
        if self.desk is None:
            k = self.devicePixelRatioF(); W, H = round(self.width() * k), round(self.height() * k); yy, xx = np.mgrid[0:H, 0:W].astype(np.float32); g = np.random.default_rng(1)
            n = g.normal(0, 1, (H, W)).astype(np.float32)
            weave = (n + np.roll(n, 1, 0) + np.roll(n, 1, 1) + np.roll(n, 1, (0, 1))) / 2
            v = .098 - .030 * (yy / H) - .022 * (xx / W) + .045 * np.exp(-((xx / W - .12) ** 2 / .22 + (yy / H - .05) ** 2 / .30))
            v = v * (1 + .055 * weave); a = np.stack([v * .97, v, v * 1.06, np.ones_like(v)], -1); self.desk = to_pix(a, k)
        return self.desk

    def pool(self, name):
        """The colour each mode throws on the desk round the amp."""
        if name not in self.pools:
            o, s = self.geo(); k = self.devicePixelRatioF(); w, h = self.width(), self.height(); yy, xx = np.mgrid[0:round(h * k / 2), 0:round(w * k / 2)].astype(np.float32) * (2 / k)
            x = (xx - o.x()) / s - MX; y = (yy - o.y()) / s - MY; q = np.hypot(np.maximum(np.abs(x - 40) - 31, 0), np.maximum(np.abs(y - 68.5) - 59.5, 0)) - 9
            a = (.34 * np.exp(-np.maximum(q, 0) / 5.5) + .16 * np.exp(-np.maximum(q, 0) / 22.)) * (.45 + .55 * np.exp(-((y - 40) / 55) ** 2))
            im = Image.fromarray(a.astype(np.float32)).resize((round(w * k), round(h * k)), Image.BILINEAR); a = np.asarray(im)
            a = np.clip(a + np.random.default_rng(2).normal(0, .003, a.shape).astype(np.float32), 0, 1)[..., None]; self.pools[name] = to_pix(np.concatenate([a * rgb(LIGHT[name]), a * .4], -1), k)
        return self.pools[name]

    def scene(self, o):
        """Desk, the mode's glow on it, and the unlit amp. Redrawn only when the glow visibly changes."""
        m = self.m; power = (.30 + .70 * m.lit.x / STEPS * m.seen.x) if m.mode != 'ps5' else .8; edges = m.edge('speakers' if m.mode == 'speakers' else 'headset')
        glow = [(n, round(a * power * 28) / 28) for n, a in ([('target', .5)] if m.target is not None or m.aim else sorted(m.mix.items())) if n != 'off']; key = (tuple(glow), tuple(edges), id(self.desk))
        if self.under is None or self.under[0] != key:
            k = self.devicePixelRatioF(); size = (round(self.width() * k), round(self.height() * k)); pix = self.under[1] if self.under and (self.under[1].width(), self.under[1].height()) == size else QPixmap(*size); pix.setDevicePixelRatio(k)
            p = QPainter(pix); p.drawPixmap(0, 0, self.surface())
            for n, a in glow:
                if a: p.setOpacity(a); p.drawPixmap(0, 0, self.pool(n))
            p.setOpacity(1.); p.drawPixmap(o, self.amp.body(edges)[0]); p.end(); self.under = ((key[0], key[1], id(self.desk)), pix)
        return self.under[1]

    def paintEvent(self, e):
        if not self.amp: self.build()
        m = self.m; o, s = self.geo(); p = QPainter(self); p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing | QPainter.SmoothPixmapTransform)
        p.drawPixmap(0, 0, self.scene(o)); self.amp.paint(p, o, False); p.translate(o); self.display(p, s); self.labels(p, s)

    def display(self, p, s):
        """The little screen at the top edge."""
        m = self.m; c = self.amp.at(40, 7.0); w = TAB[2] * s
        def line(text, y, f, col): p.setFont(f); p.setPen(QColor(col)); p.drawText(QRectF(c.x() - w / 2, c.y() + y * s - 40, w, 80), Qt.AlignCenter, text)
        small = font('Medium', 2.3 * s)
        if m.target is not None:
            h = round(m.target * 4) / 4; mins = int(round((h - int(h)) * 60)); b = ('9', '10', '11', '12', '1', '2', '3')[int(h)]
            line(f'{b}:{mins:02d}', -.9, font('Wide', 5.9 * s, True), TEXT); line("o'clock" if not mins else 'halfway' if mins == 30 else 'big dial', 4.2, small, LIGHT['target']); return
        if m.aim: line({'game': 'GAME', 'voice': 'VOICE', 'centre': 'Centre'}[m.aim], -.9, font('Wide', 4.3 * s), TEXT); line('small dial', 4.2, small, LIGHT['target']); return
        if m.mode == 'ps5' and m.live: icon(p, 'ps5', QPointF(c.x(), c.y() - 1.2 * s), 9.2 * s, LIGHT['ps5'], 1.6); line('PS5 mode', 4.6, small, TEXT); return
        if not m.live or m.level is None: line('Off' if m.has_profile else 'Set up', .4, font('Medium', 3.6 * s), SOFT); return
        col = QColor(LIGHT[m.mode]); y = c.y() - .7 * s
        if m.caught is not None and m.caught < 1.45:
            draw_on(p, STROKES['ok'], QPointF(c.x(), y), 8.6 * s, col.lighter(115), min(1., m.caught / .4), 2.5); line('In sync', 4.6, small, TEXT); return
        if m.waiting:
            up = m.bottom; f = font('Wide', 6.6 * s, True); p.setFont(f); p.setPen(QColor(TEXT)); x = c.x() + (0 if up else 1.5 * s)
            if not up: p.drawText(QRectF(c.x() - 9.4 * s, y - 20 * s, 7 * s, 40 * s), Qt.AlignCenter, '0')
            for i in range(3):                               # three arrows running the way to turn
                k = i if up else 2 - i; a = .22 + .78 * max(0., math.cos((m.pulse * 1.5 - k * .22) * 2 * math.pi)) ** 2; q = QColor(col); q.setAlphaF(a)
                cx = x + ((i - 1) * 4.2 + (0 if up else 1.7)) * s; d = 1.15 * s if up else -1.15 * s; p.setPen(QPen(q, .85 * s, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)); p.drawPolyline([QPointF(cx - d, y - 2 * s), QPointF(cx + d, y), QPointF(cx - d, y + 2 * s)])
            line('Now turn up' if up else 'Turn to 0', 4.6, small, col); return
        icon(p, m.mode, QPointF(c.x(), y), 7.9 * s, SOFT if m.silent else col, 1.75)
        if m.silent: p.setPen(QPen(QColor(16, 18, 21), 1.5 * s, Qt.SolidLine, Qt.RoundCap)); a, b = QPointF(c.x() - 3.4 * s, y + 3.4 * s), QPointF(c.x() + 3.4 * s, y - 3.4 * s); p.drawLine(a, b); p.setPen(QPen(QColor(SOFT), .62 * s, Qt.SolidLine, Qt.RoundCap)); p.drawLine(a, b)
        line('At 0' if m.silent else NAME[m.mode], 4.6, small, TEXT)

    def labels(self, p, s):
        """What each side of the small dial does here, under the printed words."""
        m = self.m; aim = m.aim is not None or m.target is not None; p.setFont(font('SemiBold', 2.55 * s)); ink = dict(headset=QColor(0, 118, 84), speakers=QColor(168, 86, 0))
        for x, kind in ((19.4, 'headset'), (60.9, 'speakers')):
            on = 0. if aim else m.mix.get(kind, 0.); c = self.amp.at(x, 109.6); q = QColor(70, 72, 70, 150); a = QColor(ink[kind])
            col = QColor(*[round(u + (v - u) * on) for u, v in zip(q.getRgb(), a.getRgb())]); p.setPen(col); p.drawText(QRectF(c.x() - 90, c.y() - 30, 180, 60), Qt.AlignCenter, NAME[kind])

    def button_at(self, pos):
        if not self.amp: return None
        o, s = self.geo(); x, y = (pos.x() - o.x()) / s - MX, (pos.y() - o.y()) / s - MY
        return next((k for k, (a, b) in BUTTONS.items() if math.hypot(x - a, y - b) < 5.2), None)

    def mouseMoveEvent(self, e): self.setCursor(Qt.PointingHandCursor if self.button_at(e.position()) else Qt.ArrowCursor)
    def mousePressEvent(self, e):
        k = self.button_at(e.position())
        if k: self.hint.emit(self.HINTS[k])
