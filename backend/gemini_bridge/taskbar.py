"""A standalone Windows taskbar control, outside the notification area."""

import ctypes
import logging
import math
from functools import lru_cache
import os
import threading
import time

from .desktop_island import cursor_pos, load_automation, paint_layer
from .native_glass import Backdrop
from .island_motion import motion
from .island_view import DARK, LIGHT, PAD, box, shell, text

log = logging.getLogger(__name__)


IDLE_WIDTH = 76


def slot(bar, tray, apps_right, scale):
    left, top, right, bottom = bar
    if right - left <= bottom - top or not left < tray <= right:
        return None
    end = tray - round(6 * scale)
    height = min(round(28 * scale), bottom - top - round(4 * scale))
    if height < round(16 * scale):
        return None
    for width in (round(IDLE_WIDTH * scale), height):
        if end - width >= apps_right + round(6 * scale):
            return (end - width, (top + bottom - height) // 2), (width, height)
    return None


@lru_cache(maxsize=24)
def font(size, cjk):
    from PIL import ImageFont

    name = "msyhbd.ttc" if cjk else "seguisb.ttf"
    return ImageFont.truetype(os.path.join(os.environ["WINDIR"], "Fonts", name), size)


def chip_label(activity, count, zh):
    # Never substitute raw tool output, arguments or project names on the taskbar.
    if count:
        return "等待审批" if zh else "Approval needed"
    return str((activity or {}).get("label") or "Bridge")[:60]


def chip_dot(rect, scale):
    """Screen position of the actual painted dot, including compact mode."""
    x, y, right, bottom = rect
    w, h = right - x, bottom - y
    return x + (w / 2 if w == h else 14 * scale), y + h / 2


RESULT_HOLD_SECONDS = 5.6


class ChipRoll:
    """Use call identity so a finished row holds as long as the web bottom bar."""

    def __init__(self):
        self.current = (None, "Bridge")
        self.outgoing = ""
        self.started = 0
        self.finished = None
        self.hold_until = 0
        self.phase = self.glow = 0
        self.last = None

    def update(self, now, activity, count, zh, connected, enabled):
        activity = activity or {}
        status = "pending" if count else activity.get("status", "")
        call = activity.get("id") or status or None
        label = chip_label(activity, count, zh)
        if status in ("success", "failed"):
            # Hold finished call labels for the same duration as the extension bottom bar (5.6s).
            if self.finished != call:
                self.finished = call
                self.hold_until = now + RESULT_HOLD_SECONDS
            if now >= self.hold_until:
                call, label, status = None, "Bridge", ""
        if (call, label) != self.current:
            self.outgoing = self.current[1]
            self.current = call, label
            self.started = now
        t = min(1, (now - self.started) / 0.32) if enabled and self.outgoing else 1
        if t >= 1:
            self.outgoing = ""
        progress = t * t * (3 - 2 * t)
        dt = min(0.1, now - self.last) if self.last is not None else 0
        self.last = now
        lit = bool(connected or status)
        if enabled:
            self.glow = min(1, self.glow + dt / 0.34) if lit else max(0, self.glow - dt / 1.1)
            if lit or self.glow:
                self.phase = (self.phase + dt * 1000 / orbit_duration(status in ("", "pending"))) % 1
        else:
            self.glow = float(lit)
        phase = round(360 * self.phase) % 360 if self.glow else None
        high = bool(status and (activity.get("high") or status == "failed"))
        return label, status, phase, self.outgoing, progress, self.glow, high


@lru_cache(maxsize=2)
def orbit_duration(slow):
    return motion("orbitDuration", slow)


@lru_cache(maxsize=2)
def orbit_palette(high):
    stops = motion("orbitStops", high)
    colors = []
    for start, end in zip(stops, stops[1:]):
        for degree in range(start[0], end[0]):
            t = (degree - start[0]) / (end[0] - start[0])
            r, g, b, alpha = (a + (b - a) * t for a, b in zip(start[1:], end[1:]))
            colors.append((round(r), round(g), round(b), round(alpha * 255)))
    return colors


@lru_cache(maxsize=48)
def chip_outline(w, h, stretch, direction):
    points = [tuple(pt) for pt in motion("capsuleOutline", w - 1, h - 1, stretch, direction)]
    angles = [round(math.degrees(math.atan2(x - w / 2, h / 2 - y))) for x, y in points]
    return points, angles


def draw_orbit(image, points, angles, k, phase, glow, high):
    from PIL import Image, ImageDraw, ImageFilter

    ring = Image.new("RGBA", image.size)
    brush = ImageDraw.Draw(ring)
    colors = orbit_palette(high)
    rotation = phase
    width = max(2, round(2.7 * k))
    for i, angle in enumerate(angles):
        r, g, b, a = colors[(angle - rotation) % 360]
        brush.line((points[i - 1], points[i]), fill=(r, g, b, round(a * glow)), width=width)
    # The DIB ends at the capsule bounds. Keep the halo on its inside edge.
    mask = image.getchannel("A")
    image.alpha_composite(ring.filter(ImageFilter.GaussianBlur(1.65 * k)))
    image.alpha_composite(ring)
    image.putalpha(mask)


@lru_cache(maxsize=64)
def label_width(label, scale):
    return font(round(24 * scale), not label.isascii()).getlength(label) / (2 * scale)


@lru_cache(maxsize=48)
def label_image(label, k, ink):
    from PIL import Image, ImageDraw

    face = font(round(12 * k), not label.isascii())
    left, top, right, bottom = face.getbbox(label)
    image = Image.new("RGBA", (right - left, bottom - top))
    ImageDraw.Draw(image).text((-left, -top), label, font=face, fill=ink)
    return image


def draw_labels(image, k, ink, label, outgoing, progress, count):
    from PIL import Image

    w, h = image.size
    left = round(23 * k)
    width = w - left - round((24 if count else 10) * k)
    if width <= 0:
        return
    # Clip both rows to one viewport, leaving the dot, count and rim stationary.
    pad = round(3 * k)
    view = Image.new("RGBA", (width, h - 2 * pad))
    for value, offset in ((outgoing, -progress), (label, 1 - progress)):
        if not value or abs(offset) >= 1:
            continue
        row = label_image(value, k, ink)
        y = round((view.height - row.height) / 2 + offset * view.height)
        if offset:
            # Soften the row near the rim while leaving the centered text crisp.
            alpha = 1 - abs(offset) ** 1.5
            row = row.copy()
            row.putalpha(row.getchannel("A").point(lambda a: a * alpha))
        view.alpha_composite(row, (0, y))
    image.alpha_composite(view, (left, pad))


@lru_cache(maxsize=360)
def idle_frame(size, scale, light, online, phase):
    # Reuse the slow orbit after the first revolution. Never cache activity or command frames here.
    return draw_chip(size, scale, light, online, 0, False, phase=phase)


def draw_chip(
    size,
    scale,
    light,
    online,
    count,
    hover,
    zh=True,
    stretch=0,
    direction=1,
    label="Bridge",
    status="",
    phase=None,
    outgoing="",
    progress=1,
    glow=1,
    high=False,
):
    from PIL import Image, ImageDraw

    w, h = (v * 2 for v in size)
    k = scale * 2
    im = Image.new("RGBA", (w, h))
    d = ImageDraw.Draw(im)
    bg = ("#ffffff" if hover else "#f9fbff") if light else ("#383e49" if hover else "#222630")
    ink, edge = ("#202838", "#ccd4df") if light else ("#f4f7ff", "#485263")
    points, angles = chip_outline(w, h, stretch, direction)
    d.polygon(points, fill=bg, outline=edge, width=max(1, round(k * 0.75)))
    if phase is not None:
        draw_orbit(im, points, angles, k, phase, glow, high)
    color = {"failed": "#eb5050", "running": "#5488ff", "success": "#15b77b", "pending": "#ef8c19", "waiting": "#efad19"}.get(
        status, "#15b77b" if online else "#8993a6"
    )
    if count:
        color = "#ef8c19"
    x, y = chip_dot((0, 0, w, h), k)
    r = min(3.7 * k, h / 4)
    d.ellipse((x - r, y - r, x + r, y + r), fill=color)
    if w > h:
        draw_labels(im, k, ink, label, outgoing, progress, count)
        if count:
            d.text(
                (w - 14 * k, y - k),
                str(count) if count < 10 else "9+",
                font=font(round(10 * k), False),
                fill=ink,
                anchor="mm",
            )
    return im.resize(size, Image.Resampling.LANCZOS)


def service_issue(state, zh):
    """Map diagnostics to safe explanations without displaying raw URLs or tokens."""
    error = state.get("error") if state.get("lifecycle") == "error" else state.get("tunnelWarning")
    if not error and state.get("lifecycle") != "error":
        return None
    if seconds := state.get("retrySeconds"):
        minutes, seconds = divmod(seconds, 60)
        clock = f"{minutes}:{seconds:02}"
        return {"status": "cooldown", "clock": clock, "detail": (
            f"本地运行中，公网限流，{clock} 后重试" if zh else f"Local active. Rate limited, retry in {clock}"
        )}
    reason = str(error or "").lower()
    if state.get("lifecycle") != "error" and any(
        key in reason for key in ("starting", "reconnecting", "正在启动", "正在重新连接")
    ):
        return None
    if any(key in reason for key in ("10048", "address already in use", "端口被占用")):
        hint = "本机端口被其他程序占用。" if zh else "Another application is using the local port."
    elif any(key in reason for key in ("tls", "ssl", "certificate")):
        hint = "安全连接握手失败，请检查网络或证书。" if zh else "TLS handshake failed. Check network or certificates."
    elif any(key in reason for key in ("10013", "permission denied", "access is denied", "拒绝访问")):
        hint = "系统拒绝访问，请检查服务权限。" if zh else "Access denied. Check service permissions."
    elif any(key in reason for key in ("timeout", "timed out", "超时")):
        hint = "连接超时，请检查网络。" if zh else "Connection timed out. Check your network."
    elif state.get("tunnelWarning") or "tunnel" in reason:
        hint = "隧道连接异常，请检查网络和隧道配置。" if zh else "Check the tunnel settings and network."
    else:
        hint = "服务启动失败，请在服务设置中查看详情。" if zh else "Startup failed. See service settings for details."
    return {"status": "error", "detail": hint}


def detail_card(scale, light, online, count, zh, activity):
    from PIL import Image, ImageDraw

    ink, sec, _, _, deep, blue, ok, warn, danger, _, _ = LIGHT if light else DARK
    activity = activity or {}
    status = "pending" if count else activity.get("status")
    states = {
        "pending": ("待审批", "Pending", warn),
        "running": ("执行中", "Running", blue),
        "success": ("已完成", "Completed", ok),
        "failed": ("未完成", "Failed", danger),
        "cooldown": ("本地在线", "Local online", warn),
        "error": ("服务异常", "Service issue", danger),
    }
    cn, en, color = states.get(status, ("离线", "Offline", sec))
    label = activity.get("label") or (chip_label(None, count, zh) if count else "")
    if status == "cooldown":
        label = "等待公网隧道恢复" if zh else "Waiting for public tunnel"
    if status == "error":
        label = "检查服务与连接" if zh else "Check service and connection"
    duration = activity.get("duration")
    if duration is not None:
        elapsed = f"{duration * 1000:.0f} ms" if duration < 1 else f"{duration:.2f} s"
        label += " · " + elapsed
    if status == "pending" and zh:
        label = label.removeprefix("待审批 · ")
    if count > 1:
        label += f" · 共 {count} 条" if zh else f" · {count} requests"
    project = activity.get("project") or ""
    source = activity.get("source") or ""
    detail = activity.get("detail") or ""
    if detail.startswith(("run_command · ", "Bash · ")):
        detail = ("命令 " if zh else "Command ") + detail.split(" · ", 1)[1]
    img = shell(304, 128, light).copy()
    d = ImageDraw.Draw(img)
    d.ellipse(box(16, 17, 24, 25), fill=color)
    text(d, 31, 20, cn if zh else en, 11.5, color, True)
    text(d, 102, 20, source or project, 11.5, sec, limit=186)
    text(d, 16, 45, label, 15, ink, True, limit=272)
    d.rounded_rectangle(box(12, 63, 292, 116), radius=30, fill=deep)
    if project and source:
        text(d, 23, 79, ("项目 " if zh else "Project ") + project, 12, sec, limit=258)
        text(d, 23, 99, detail or label, 12, ink, limit=258)
    else:
        text(d, 23, 89, detail or project or label, 12, ink, limit=258)
    return img.resize(
        (round((304 + 2 * PAD) * scale), round((128 + 2 * PAD) * scale)), Image.Resampling.LANCZOS
    )


def fold(card, target, origin, progress):
    """Warp the card between a single screen pixel and its full bounds."""
    from PIL import Image

    if progress >= 1:
        return card, target
    w, h = card.size
    x, y = target
    ox, oy = map(round, origin)
    below = oy < y + h / 2
    p = max(0, progress)
    # Both dimensions start quadratically so there is no initial line.
    lift = 1 - (1 - p) ** 3 * (1 + 3 * p)
    height = max(1, round(1 + (h - 1) * lift))

    def spread(near):
        near = near * near * (3 - 2 * near)
        t = min(1, max(0, (p - 0.36 * near) / 0.64))
        return t * t * (3 - 2 * t)

    # The dot can move outside the original drawer when the capsule resizes.
    # Only allocate pixels between the near and far edges at this instant.
    near, far = spread(1), spread(0)
    left = math.floor(ox + min((x - ox) * near, (x - ox) * far))
    right = math.ceil(ox + 1 + max((x + w - ox - 1) * near, (x + w - ox - 1) * far))
    width = right - left
    edge = round(oy + ((y if below else y + h - 1) - oy) * near)
    top = edge if below else edge + 1 - height

    def row(row_y):
        u = row_y / height
        eased = spread(1 - u if below else u)
        ratio = (1 + (w - 1) * eased) / w
        offset = left - ox - (x - ox) * eased
        return offset / ratio, u * h, (width + offset) / ratio

    mesh = []
    step = max(1, height // 32)
    for y in range(0, height, step):
        end = min(y + step, height)
        a, b, c = row(y)
        d, e, f = row(end)
        mesh.append(((0, y, width, end), (a, b, d, e, f, e, c, b)))
    # Drawer frames are already premultiplied at physical monitor resolution.
    fast = card.mode == "RGBa"
    frame = card.transform(
        (width, height),
        Image.Transform.MESH,
        mesh,
        Image.Resampling.NEAREST if fast else Image.Resampling.BILINEAR,
    )
    if p < 0.25:
        if fast:
            frame = frame.point([round(i * p * 4) for i in range(256)] * 4)
        else:
            frame.putalpha(frame.getchannel("A").point(lambda v: round(v * p * 4)))
    return frame, (left, top)


class Peek:
    def __init__(self):
        self.backdrop = Backdrop()
        self.entered = None
        self.progress = 0
        self.content = None
        self.frame = None
        self.hwnd = None
        self.snapshot = None
        self.bounds = None
        self.leave_at = None

    def contains(self, point, chip, scale):
        if not self.bounds or point is None:
            return False
        x, y = point
        left, top, right, bottom = self.bounds
        if left <= x < right and top <= y < bottom:
            return True
        # Join the facing edges, including a little room for diagonal travel.
        gap = round(8 * scale)
        return (chip[0] - gap <= x < chip[2] + gap and
                (bottom <= y < chip[1] or chip[3] <= y < top))

    def hide(self):
        import win32gui as gui
        import win32con as c

        self.backdrop.close()
        if self.hwnd and self.frame:
            gui.ShowWindow(self.hwnd, c.SW_HIDE)
        self.entered = self.frame = self.content = self.card = None
        self.snapshot = self.bounds = self.leave_at = None
        self.progress = 0

    def update(self, hover, now, dt, enabled, chip, tray, monitor, scale, light, state, zh, activity, pointer=None):
        import win32gui as gui
        import win32con as c

        engaged = hover or self.contains(pointer, chip, scale)
        if engaged:
            self.leave_at = None
        elif self.progress and self.leave_at is None:
            self.leave_at = now + 0.18
        held = self.leave_at is not None and now < self.leave_at
        if not activity and not state[1] and self.content:
            previous = self.content[-1]
            if previous and previous.get("status") in ("success", "failed") and (engaged or held):
                activity = previous
        useful = bool(state[1] or activity)
        if engaged and useful and self.entered is None:
            self.entered = now - 0.23 if self.progress else now
        opening = useful and (engaged or held) and self.entered is not None and now - self.entered >= 0.22
        if not opening and not (hover and useful):
            self.entered = None
        if enabled:
            self.progress = max(0, min(1, self.progress + dt / (0.36 if opening else -0.23)))
        else:
            self.progress = float(opening)
        if not self.progress:
            if self.frame:
                self.hide()
            return False
        key = (scale, light, *state, zh, activity)
        if opening and key != self.content:
            self.card = detail_card(*key)
            self.content = key
            self.frame = None
        x, y, right, bottom = chip
        below = tray[1] < (monitor[1] + monitor[3]) / 2
        width = self.card.width
        if width > monitor[2] - monitor[0] or self.card.height > monitor[3] - monitor[1] - (
            tray[3] - tray[1]
        ):
            self.hide()
            return False
        left = round(max(monitor[0], min(monitor[2] - width, (x + right - width) / 2)))
        frame = (chip, self.progress, left, tray)
        if frame != self.frame:
            pad = round((PAD - 6) * scale)
            top = tray[3] - pad if below else tray[1] + pad - self.card.height
            inset = round(PAD * scale)
            self.bounds = (left + inset, top + inset, left + width - inset, top + self.card.height - inset)
            img, (left, top) = fold(self.card, (left, top), chip_dot(chip, scale), self.progress)
            if self.progress < 1:
                self.backdrop.close()
            paint_layer(self.hwnd, img, (left, top))
            self.snapshot = img, (left, top)
            if self.frame is None:
                gui.SetWindowPos(
                    self.hwnd,
                    c.HWND_TOPMOST,
                    left,
                    top,
                    0,
                    0,
                    c.SWP_NOACTIVATE | c.SWP_NOSIZE | c.SWP_SHOWWINDOW,
                )
            if self.progress == 1:
                self.backdrop.show(
                    self.hwnd, (left, top), img.size, round(PAD * scale), round(19 * scale), light
                )
            self.frame = frame
        return self.progress < 1


def taskbar_reader():
    import win32gui as gui
    import win32api
    import win32con as c
    import winreg

    load_automation()
    from System import IntPtr
    from System.Windows.Automation import AutomationElement as A, TreeWalker

    walker = TreeWalker.RawViewWalker

    def find_apps(node, depth=0):
        child = walker.GetFirstChild(node)
        while child is not None:
            if child.Current.AutomationId == "TaskbarFrameRepeater":
                return child
            if depth < 3 and not child.Current.ClassName.startswith("SystemTray."):
                match = find_apps(child, depth + 1)
                if match is not None:
                    return match
            child = walker.GetNextSibling(child)

    cached = None
    classic_list = None
    classic_hwnd = None
    previous = None

    def classic_apps_right(rebar):
        nonlocal classic_list, classic_hwnd
        sw = gui.FindWindowEx(rebar, 0, "MSTaskSwWClass", None)
        tl = gui.FindWindowEx(sw, 0, "MSTaskListWClass", None) if sw else 0
        rebar_left = gui.GetWindowRect(rebar)[0]
        if not tl:
            return rebar_left
        if classic_list is None or classic_hwnd != tl:
            try:
                classic_list = A.FromHandle(IntPtr(tl))
                classic_hwnd = tl
            except Exception:
                classic_list = None
                classic_hwnd = None
                return None
        rightmost = rebar_left
        try:
            child = walker.GetFirstChild(classic_list)
            while child is not None:
                br = child.Current.BoundingRectangle
                if math.isfinite(br.Right) and math.isfinite(br.Left) and br.Right > br.Left:
                    if br.Right > rightmost:
                        rightmost = br.Right
                child = walker.GetNextSibling(child)
        except Exception:
            classic_list = None
            classic_hwnd = None
            return None
        return rightmost

    def read():
        nonlocal cached, classic_list, classic_hwnd, previous
        bar = gui.FindWindow("Shell_TrayWnd", None)
        if not bar or not gui.IsWindowVisible(bar):
            return None
        tray = gui.FindWindowEx(bar, 0, "TrayNotifyWnd", None)
        if not tray:
            return None
        rect = gui.GetWindowRect(bar)
        tray_left = gui.GetWindowRect(tray)[0]
        scale = (ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(bar)) or 96) / 96
        if cached is None or previous != bar:
            if previous != bar:
                classic_list = None
                classic_hwnd = None
            root = A.FromHandle(IntPtr(bar))
            cached = find_apps(root)
            previous = bar
        if cached is not None:
            try:
                apps = cached.Current.BoundingRectangle.Right
            except Exception:
                cached = None
                return None
        else:
            # Classic taskbar has no XAML repeater; ReBarWindow32 stretches to TrayNotifyWnd,
            # so measure the rightmost button inside MSTaskListWClass instead.
            rebar = gui.FindWindowEx(bar, 0, "ReBarWindow32", None)
            if not rebar or gui.FindWindowEx(
                bar, 0, "Windows.UI.Composition.DesktopWindowContentBridge", None
            ):
                return None
            apps = classic_apps_right(rebar)
            if apps is None:
                return None
        placement = slot(rect, tray_left, apps, scale)
        if not placement:
            return None
        monitor = win32api.GetMonitorInfo(win32api.MonitorFromWindow(bar, c.MONITOR_DEFAULTTONEAREST))[
            "Monitor"
        ]
        light = True
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
            ) as key:
                light = bool(winreg.QueryValueEx(key, "SystemUsesLightTheme")[0])
        except OSError:
            pass
        return bar, rect, monitor, placement, scale, light, apps

    return read


class TaskbarButton:
    def __init__(self, menu, fallback, toggle_settings=None):
        self.menu = menu
        self.fallback = fallback
        self.toggle_settings = toggle_settings
        self.pinned = False
        self.dot_center = None
        self.notifications = None
        self.on_outside_press = None
        self.handoff = None
        self.wait_for_leave = False
        self.connected = False
        self.issue = None
        self.activity = None
        self.peek = Peek()
        self.zh = True
        self.state = False, 0
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, name="BridgeTaskbar", daemon=True)

    def stop(self):
        self.stopped.set()

    def popup(self, hwnd):
        import win32gui as gui
        import win32con as c

        menu = gui.CreatePopupMenu()
        try:
            items = self.menu()
            for index, item in enumerate(items, 1):
                if item is None:
                    gui.AppendMenu(menu, c.MF_SEPARATOR, 0, "")
                else:
                    label, action, checked = item
                    flags = c.MF_CHECKED if checked else 0
                    gui.AppendMenu(menu, flags if action else flags | c.MF_GRAYED, index, label)
            left, t, r, b = gui.GetWindowRect(hwnd)
            # Windows can deny a foreground change during an app switch.
            ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
            flags = c.TPM_RIGHTALIGN | c.TPM_RETURNCMD | c.TPM_RIGHTBUTTON
            below = t < (self.monitor[1] + self.monitor[3]) / 2
            index = gui.TrackPopupMenu(
                menu, flags if below else flags | c.TPM_BOTTOMALIGN, r, b if below else t, 0, hwnd, None
            )
            gui.PostMessage(hwnd, c.WM_NULL, 0, 0)
            if index:
                items[index - 1][1]()
        finally:
            gui.DestroyMenu(menu)

    def message(self, hwnd, msg, wp, lp):
        import win32gui as gui
        import win32con as c

        if msg in (c.WM_LBUTTONUP, c.WM_RBUTTONUP, c.WM_CONTEXTMENU):
            try:
                self.wait_for_leave = True
                if msg == c.WM_LBUTTONUP and self.toggle_settings:
                    self.handoff = self.peek.snapshot
                    self.toggle_settings(gui.GetWindowRect(hwnd))
                else:
                    self.handoff = None
                    self.popup(hwnd)
            except Exception:
                log.exception("Cannot open taskbar menu")
                self.fallback()
            return 0
        return gui.DefWindowProc(hwnd, msg, wp, lp)

    def run(self):
        import win32gui as gui
        import win32api
        import win32con as c

        user = ctypes.windll.user32
        user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        cls = gui.WNDCLASS()
        cls.lpszClassName = f"BridgeTaskbar{os.getpid()}"
        cls.hInstance = win32api.GetModuleHandle(None)
        cls.lpfnWndProc = self.message
        cls.hCursor = gui.LoadCursor(0, c.IDC_HAND)
        hwnd = None
        try:
            gui.RegisterClass(cls)
            hwnd = gui.CreateWindowEx(
                c.WS_EX_LAYERED | c.WS_EX_TOOLWINDOW | c.WS_EX_TOPMOST,
                cls.lpszClassName,
                "Gemini Bridge Taskbar",
                c.WS_POPUP,
                0,
                0,
                0,
                0,
                0,
                0,
                cls.hInstance,
                None,
            )
            # Keep pointer input on the preview instead of passing a click to the app behind it.
            self.peek.hwnd = gui.CreateWindowEx(
                c.WS_EX_LAYERED | c.WS_EX_TOOLWINDOW | c.WS_EX_TOPMOST | 0x08000000,
                "STATIC",
                "",
                c.WS_POPUP | c.SS_NOTIFY,
                0,
                0,
                0,
                0,
                0,
                0,
                cls.hInstance,
                None,
            )
            read = taskbar_reader()
            frame = layout = None
            check = 0
            zoom = reveal = velocity = stretch = speed = 0
            last = time.monotonic()
            enabled = ctypes.c_int(1)
            direction = 1
            mouse_down = False
            roll = ChipRoll()
            while not self.stopped.is_set() and not gui.PumpWaitingMessages():
                now = time.monotonic()
                dt, last = min(0.025, now - last), now
                if now >= check:
                    check = now + 0.6
                    user.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0)
                    try:
                        layout = read()
                    except Exception:
                        layout = None
                        log.debug("Taskbar layout unavailable", exc_info=True)
                if self.pinned and self.on_outside_press:
                    # React only to a new press, never to dragging out of the card.
                    down = bool(user.GetAsyncKeyState(c.VK_LBUTTON) & 0x8000)
                    if down and not mouse_down:
                        try:
                            point = cursor_pos(gui)
                            if point is not None:
                                self.on_outside_press(point)
                        except gui.error:
                            log.debug("Window disappeared during outside click", exc_info=True)
                    mouse_down = down
                else:
                    mouse_down = False
                peeking = False
                phase = None
                outgoing = ""
                visible = False
                if layout:
                    bar, rect, self.monitor, (pos, size), scale, light, apps = layout
                    fg = gui.GetForegroundWindow()
                    visible = gui.IsWindow(bar) and gui.GetWindowRect(bar) == rect
                    if visible and fg and fg != bar and not user.IsZoomed(ctypes.c_void_p(fg)):
                        left, t, r, b = gui.GetWindowRect(fg)
                        x, y, x2, y2 = self.monitor
                        visible = not (left <= x and t <= y and r >= x2 and b >= y2)
                    visible = visible and self.monitor[1] <= pos[1] <= self.monitor[3] - size[1]
                if visible:
                    pointer = cursor_pos(gui)
                    activity = self.activity
                    online, count = self.state
                    details = activity or (self.issue if not count else None)
                    zh = self.zh
                    content = roll.update(now, activity, count, zh, self.connected, enabled.value)
                    label, status, phase, outgoing, progress, glow, _ = content
                    if not count and not activity and details and details.get("clock"):
                        label = ("重试 " if zh else "Retry ") + details["clock"]
                        content = (label, "waiting", *content[2:])
                    elif online and not self.connected and not status:
                        label, status = ("等待连接" if zh else "Waiting"), "waiting"
                        content = (label, status, *content[2:])
                    available = max(0, (pos[0] - apps) / scale - 6) if size[0] > size[1] else 0
                    hover = bool(
                        pointer
                        and pos[0] - reveal * scale <= pointer[0] < pos[0] + size[0]
                        and pos[1] <= pointer[1] < pos[1] + size[1]
                    )
                    idle = not details and not count and not self.pinned and not self.peek.progress
                    target = float(hover and idle and enabled.value)
                    zoom += (target - zoom) * (1 - math.exp(-22 * dt))
                    if abs(zoom - target) < 0.01:
                        zoom = target
                    if zoom and enabled.value:
                        gain = min(0.06 * zoom, max(0, (rect[3] - rect[1] - 2) / size[1] - 1),
                                   available * scale / size[0])
                        dw, dh = (round(v * gain) for v in size)
                        pos = pos[0] - dw, pos[1] - dh // 2
                        size = size[0] + dw, size[1] + dh
                        scale *= 1 + gain
                        available = max(0, available - dw / scale)
                    # Ease the width home as the previous row clears the viewport.
                    rows = (label, outgoing) if outgoing and progress < 0.56 else (label,)
                    space = max(label_width(row, scale) for row in rows)
                    goal = min(available, max(0, space + (49 if count else 35) - IDLE_WIDTH))
                    prev = reveal
                    if enabled.value and (velocity or goal != reveal):
                        reveal, velocity = motion("flightAxis", reveal, velocity, goal, dt, goal < prev, True)
                        if abs(goal - reveal) < 0.15 and abs(velocity) < 2:
                            reveal, velocity = goal, 0
                    elif not enabled.value:
                        reveal, velocity, stretch, speed = goal, 0, 0, 0
                    dx = (prev - reveal) / 2 if enabled.value else 0
                    if dx:
                        direction = 1 if dx > 0 else -1
                    amount = 0
                    if dx or speed or stretch:
                        stretch, speed, amount = motion("liquidFrame", stretch, speed, dx, dt)
                    delta = round(min(available, max(0, reveal)) * scale)
                    pos, size = (pos[0] - delta, pos[1]), (size[0] + delta, size[1])
                    key = (
                        size,
                        scale,
                        light,
                        online,
                        count,
                        hover or self.pinned,
                        zh,
                        amount,
                        direction,
                        *content,
                    )
                    if not hover:
                        self.wait_for_leave = False
                    if self.pinned and self.handoff is not None:
                        # Keep the exact last frame visible until the drawer takes over.
                        pass
                    elif self.pinned:
                        self.peek.hide()
                    else:
                        chip = (*pos, pos[0] + size[0], pos[1] + size[1])
                        peeking = self.peek.update(
                            hover and not self.wait_for_leave,
                            now,
                            dt,
                            enabled.value,
                            chip,
                            rect,
                            self.monitor,
                            scale,
                            light,
                            (online, count),
                            zh,
                            details,
                            pointer,
                        )
                    if frame != (key, pos):
                        if not (status or outgoing or hover or self.pinned or amount or delta) and glow == 1:
                            image = idle_frame(size, scale, light, online, phase)
                        else:
                            image = draw_chip(*key)
                        paint_layer(hwnd, image, pos)
                        frame = key, pos
                    self.dot_center = chip_dot((*pos, pos[0] + size[0], pos[1] + size[1]), scale)
                    if (
                        not gui.IsWindowVisible(hwnd)
                        or gui.GetAncestor(
                            gui.WindowFromPoint((pos[0] + size[0] // 2, pos[1] + size[1] // 2)), 2
                        )
                        == bar
                    ):
                        gui.SetWindowPos(
                            hwnd,
                            c.HWND_TOPMOST,
                            *pos,
                            0,
                            0,
                            c.SWP_NOACTIVATE | c.SWP_NOSIZE | c.SWP_SHOWWINDOW,
                        )
                else:
                    self.dot_center = None
                    self.peek.hide()
                    if gui.IsWindowVisible(hwnd):
                        gui.ShowWindow(hwnd, c.SW_HIDE)
                notifying = False
                if self.notifications:
                    try:
                        notifying = self.notifications.update(dt, enabled.value)
                    except Exception:
                        log.exception("Could not update desktop notifications")
                        self.notifications.stop()
                        self.notifications = None
                if (
                    notifying or visible and (
                        velocity or speed or zoom != target or peeking or outgoing or (enabled.value and phase is not None)
                    )
                ) and ctypes.windll.dwmapi.DwmFlush() == 0:
                    continue
                delay = 12 if self.pinned else 45
                user.MsgWaitForMultipleObjects(0, None, False, delay, c.QS_ALLINPUT)
        except Exception:
            log.exception("Taskbar button failed")
            if not self.stopped.is_set():
                self.fallback()
        finally:
            self.dot_center = None
            self.peek.backdrop.close()
            if self.notifications:
                self.notifications.stop()
            if self.peek.hwnd:
                gui.DestroyWindow(self.peek.hwnd)
            if hwnd:
                gui.DestroyWindow(hwnd)
                gui.UnregisterClass(cls.lpszClassName, cls.hInstance)
