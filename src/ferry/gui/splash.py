"""Animated start-up splash: the ferry sails in across the waves, its cargo is
checked off, and the window fades into the app. About two seconds.

Set FERRY_NO_SPLASH=1 to skip it."""

from __future__ import annotations

import math

from PySide6.QtCore import QElapsedTimer, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from .. import __version__

W, H = 560, 340
DURATION = 2300          # ms before the splash may close
FADE = 280               # ms fade-out

NAVY_TOP = QColor("#0B2E4A")
NAVY_BOTTOM = QColor("#16607A")
SEA_TOP = QColor("#2BB3B1")
SEA_BOTTOM = QColor("#147A86")
SEA_BACK = QColor(15, 94, 110, 180)
SUN = QColor("#FFD27A")
CARGO = [QColor("#F5A524"), QColor("#FF6B6B"), QColor("#7BD88F"), QColor("#5AB0FF")]
CHECK = QColor("#1E9E6A")


def ease_out(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return 1 - (1 - x) ** 3


def ease_out_back(x: float) -> float:
    x = max(0.0, min(1.0, x))
    c1, c3 = 1.70158, 2.70158
    return 1 + c3 * (x - 1) ** 3 + c1 * (x - 1) ** 2


class Splash(QWidget):
    def __init__(self):
        super().__init__(None, Qt.SplashScreen | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedSize(W, H)
        self._clock = QElapsedTimer()
        self._fixed_t: float | None = None     # for screenshots / tests
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.update)
        self._on_done = None
        self._closing_at: int | None = None
        scr = QGuiApplication.primaryScreen()
        if scr:
            g = scr.availableGeometry()
            self.move(g.center().x() - W // 2, g.center().y() - H // 2)

    # ---- lifecycle -------------------------------------------------------------
    def start(self):
        self._clock.start()
        self._timer.start(16)
        self.show()

    def finish(self, callback):
        """Call `callback` once the animation has played, then fade out."""
        self._on_done = callback
        wait = max(0, DURATION - self._clock.elapsed())
        QTimer.singleShot(wait, self._begin_fade)

    def _begin_fade(self):
        self._closing_at = self._clock.elapsed()
        if self._on_done:
            self._on_done()
        tick = QTimer(self)

        def step():
            p = (self._clock.elapsed() - self._closing_at) / FADE
            if p >= 1:
                tick.stop()
                self._timer.stop()
                self.close()
            else:
                self.setWindowOpacity(1 - p)

        tick.timeout.connect(step)
        tick.start(16)

    def set_time(self, ms: float):
        self._fixed_t = ms
        self.update()

    def _t(self) -> float:
        return self._fixed_t if self._fixed_t is not None else float(self._clock.elapsed())

    # ---- drawing -----------------------------------------------------------------
    def paintEvent(self, _):
        t = self._t()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        card = QPainterPath()
        card.addRoundedRect(QRectF(0, 0, W, H), 22, 22)
        p.setClipPath(card)

        sky = QLinearGradient(0, 0, 0, H)
        sky.setColorAt(0, NAVY_TOP)
        sky.setColorAt(1, NAVY_BOTTOM)
        p.fillRect(self.rect(), sky)

        # sun rises a little
        sun_y = 74 - 14 * ease_out(t / 1400)
        p.setPen(Qt.NoPen)
        glow = QColor(SUN)
        glow.setAlpha(40)
        p.setBrush(glow)
        p.drawEllipse(QPointF(W - 88, sun_y), 40, 40)
        p.setBrush(SUN)
        p.drawEllipse(QPointF(W - 88, sun_y), 24, 24)

        # title + tagline fade/slide in
        a = ease_out((t - 250) / 600)
        p.setOpacity(a)
        f = QFont()
        f.setPointSizeF(34)
        f.setWeight(QFont.Bold)
        p.setFont(f)
        p.setPen(QColor("white"))
        p.drawText(QPointF(40, 78 + (1 - a) * 12), "Ferry")
        f2 = QFont()
        f2.setPointSizeF(11.5)
        p.setFont(f2)
        p.setPen(QColor("#A9D3E2"))
        p.drawText(QPointF(42, 106 + (1 - a) * 12), "Carry your VMs across — VMware · Proxmox · Hyper-V")
        p.setOpacity(1)

        waterline = 250
        self._wave(p, t, waterline - 6, 9, 0.022, 0.0042, SEA_BACK, back=True)

        # the ferry sails in from the left and settles, bobbing gently
        travel = ease_out(t / 1300)
        x = -200 + travel * (W / 2 - 110 + 200)
        bob = math.sin(t / 260) * 3.2
        tilt = math.sin(t / 380) * 1.6
        p.save()
        p.translate(x + 110, waterline - 10 + bob)
        p.rotate(tilt)
        p.translate(-110, -(waterline - 10))
        self._boat(p, t, waterline)
        p.restore()

        self._wave(p, t, waterline, 8, 0.018, 0.0055, None, back=False)

        # wake behind the boat while it moves
        if travel < 1:
            p.setPen(QPen(QColor(232, 251, 250, int(200 * (1 - travel))), 4, Qt.SolidLine, Qt.RoundCap))
            for i, dy in enumerate((8, 20)):
                p.drawLine(QPointF(x - 30 - i * 18, waterline + dy), QPointF(x + 4 - i * 10, waterline + dy))

        # footer
        p.setOpacity(ease_out((t - 600) / 500))
        f3 = QFont()
        f3.setPointSizeF(9)
        p.setFont(f3)
        p.setPen(QColor(232, 251, 250, 200))
        dots = "." * (1 + int(t / 300) % 3)
        p.drawText(QPointF(40, H - 24), f"Starting{dots}")
        p.drawText(QRectF(0, H - 38, W - 36, 20), Qt.AlignRight | Qt.AlignVCenter, f"v{__version__} · Quiet Byte")
        p.end()

    def _wave(self, p, t, base, amp, k, speed, color, back):
        path = QPainterPath()
        path.moveTo(0, H)
        phase = t * speed + (1.3 if back else 0)
        for xi in range(0, W + 8, 8):
            y = base + amp * math.sin(xi * k + phase) + amp * 0.4 * math.sin(xi * k * 2.3 - phase * 1.4)
            path.lineTo(xi, y)
        path.lineTo(W, H)
        path.closeSubpath()
        if color is not None:
            p.fillPath(path, color)
        else:
            g = QLinearGradient(0, base - amp, 0, H)
            g.setColorAt(0, SEA_TOP)
            g.setColorAt(1, SEA_BOTTOM)
            p.fillPath(path, g)

    def _boat(self, p, t, waterline):
        # containers drop onto the deck one by one, then the check pops on the top one
        deck = waterline - 46
        cw, ch = 50, 38
        slots = [(18, deck - ch), (74, deck - ch), (130, deck - ch), (46, deck - 2 * ch - 6)]
        for i, (cx, cy) in enumerate(slots):
            d = ease_out_back((t - 700 - i * 120) / 380)
            if d <= 0:
                continue
            drop = (1 - min(d, 1)) * -60
            p.setOpacity(min(1.0, max(0.0, (t - 700 - i * 120) / 160)))
            r = QRectF(cx, cy + drop, cw, ch)
            p.setPen(Qt.NoPen)
            p.setBrush(CARGO[i])
            p.drawRoundedRect(r, 7, 7)
            p.setPen(QPen(QColor(11, 46, 74, 64), 4, Qt.SolidLine, Qt.RoundCap))
            for fx in (0.33, 0.66):
                p.drawLine(QPointF(cx + cw * fx, cy + drop + 9), QPointF(cx + cw * fx, cy + drop + ch - 9))
            p.setOpacity(1)

        # hull
        hull = QPainterPath()
        hull.moveTo(0, deck)
        hull.lineTo(220, deck)
        hull.lineTo(196, waterline + 4)
        hull.lineTo(24, waterline + 4)
        hull.closeSubpath()
        g = QLinearGradient(0, deck, 0, waterline)
        g.setColorAt(0, QColor("#FFFFFF"))
        g.setColorAt(1, QColor("#DCE6EE"))
        p.setPen(Qt.NoPen)
        p.fillPath(hull, g)
        p.setBrush(QColor(22, 96, 122, 220))
        p.drawRoundedRect(QRectF(16, deck + 12, 188, 7), 3.5, 3.5)

        # verified badge
        s = ease_out_back((t - 1450) / 420)
        if s > 0:
            cx, cy = 46 + cw + 18, deck - 2 * ch - 6 + 4
            p.save()
            p.translate(cx, cy)
            p.scale(s, s)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("white"))
            p.drawEllipse(QPointF(0, 0), 19, 19)
            pen = QPen(CHECK, 5.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            path = QPainterPath()
            path.moveTo(-8, 0)
            path.lineTo(-2, 6)
            path.lineTo(9, -6)
            p.drawPath(path)
            p.restore()
