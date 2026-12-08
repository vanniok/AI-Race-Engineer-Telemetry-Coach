"""Native Tk Canvas primitives for the fixed three-column review."""
from functools import lru_cache
from math import atan2, ceil, cos, degrees, hypot, radians, remainder, sin, tau
from struct import pack
import tkinter as tk
from zlib import compress, crc32

from .analysis import _metrics


BG = "#0e171e"
PANEL = "#192a34"
GRID = "#344a58"
INK = "#edf5f8"
MUTED = "#abbfca"
GREEN = "#69e4b9"
BLUE = "#76baff"
MAP_GREEN = "#50f678"
MAP_BLUE = "#408eff"
ASPHALT = "#465561"
TRACK_BG = "#14212b"
LABELS = ("转向", "刹车", "油门", "车速")


def _rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def _fade(color, bg, opacity):
    return "#" + "".join(f"{round(b + (a - b) * opacity):02x}" for a, b in zip(_rgb(color), _rgb(bg)))


def loss_color(value):
    if value is None:
        return "#859297"
    value = round(value, 3)
    if value >= .5:
        return "#fa797c"
    if value >= .2:
        return "#ffa065"
    if value > 0:
        return "#f8cc77"
    return GREEN if value < 0 else "#b2bfc2"


def parts(samples):
    result = []
    current = []
    for s in samples:
        if s is None or s["x"] is None or s["z"] is None:
            if current:
                result.append(current)
                current = []
        else:
            current.append(s)
    if current:
        result.append(current)
    return result


class Projection:
    def __init__(self, xs, zs, x0, y0, x1, y1, fit_corner):
        self.cx, self.cz = (min(xs) + max(xs)) / 2, (min(zs) + max(zs)) / 2
        self.x, self.y = (x0 + x1) / 2, (y0 + y1) / 2
        dx, dz = max(1, max(xs) - min(xs)), max(1, max(zs) - min(zs))
        w, h = x1 - x0, y1 - y0
        upright, sideways = min(w / dx, h / dz), min(w / dz, h / dx)
        self.rotation = 90 if fit_corner and sideways > upright * 1.25 else 0
        self.scale = sideways if self.rotation else upright

    def __call__(self, x, z):
        dx, dz = x - self.cx, z - self.cz
        if self.rotation:
            dx, dz = dz, -dx
        return self.x + dx * self.scale, self.y + dz * self.scale


def projector(paths, x0, y0, x1, y1, *, fit_corner=False):
    points = [s for path in paths for s in path]
    if not points:
        return None
    xs, zs = [s["x"] for s in points], [s["z"] for s in points]
    return Projection(xs, zs, x0, y0, x1, y1, fit_corner)


def _chunk(kind, data):
    return pack(">I", len(data)) + kind + data + pack(">I", crc32(kind + data))


def _png(width, height, rows):
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + _chunk(b"IDAT", compress(rows, 1)) + _chunk(b"IEND", b""))


class CustomerTrace:
    """The blue line has true alpha where the two measured paths cross."""
    def __init__(self, canvas):
        self.photo = tk.PhotoImage(master=canvas)
        self.item = canvas.create_image(0, 0, anchor="nw", image=self.photo, tags="static")
        self.canvas = canvas

    def draw(self, strokes, opacity, width, height):
        coords = [p for path in strokes if len(path) > 1 for p in path]
        if not coords or not opacity:
            self.canvas.itemconfigure(self.item, state="hidden")
            return
        x0, y0 = max(0, int(min(x for x, _ in coords)) - 4), max(0, int(min(y for _, y in coords)) - 4)
        w = min(width, int(max(x for x, _ in coords)) + 5) - x0
        h = min(height, int(max(y for _, y in coords)) + 5) - y0
        if w <= 0 or h <= 0:
            self.canvas.itemconfigure(self.item, state="hidden")
            return
        pitch = 1 + 4 * w
        rgba = bytearray(pitch * h)
        color = bytes((*_rgb(MAP_BLUE), round(255 * opacity)))
        brush = [(dx, dy) for dx in range(-3, 4) for dy in range(-3, 4) if dx * dx + dy * dy <= 9]
        for path in strokes:
            length = 0.
            for (ax, ay), (bx, by) in zip(path, path[1:]):
                segment = hypot(bx - ax, by - ay)
                n = max(1, ceil(segment))
                for k in range(n + 1):
                    # Continuous dash phase across samples leaves green visible on shared lines.
                    if (length + segment * k / n) % 23 >= 10:
                        continue
                    x = round(ax + (bx - ax) * k / n) - x0
                    y = round(ay + (by - ay) * k / n) - y0
                    for dx, dy in brush:
                        if not (0 <= x + dx < w and 0 <= y + dy < h):
                            continue
                        i = (y + dy) * pitch + (x + dx) * 4 + 1
                        rgba[i:i + 4] = color
                length += segment
        self.photo.configure(data=_png(w, h, rgba), format="png")
        self.canvas.coords(self.item, x0, y0)
        self.canvas.itemconfigure(self.item, state="normal")


# Car coordinates are centred on the recorded position, with the nose toward +Z at heading zero.
BODY = ((-8, -21), (8, -21), (11, -18), (11, 13), (9, 19), (5, 21),
        (-5, 21), (-9, 19), (-11, 13), (-11, -18))
GLASS = ((-8, 6), (-6, 12), (6, 12), (8, 6), (6, 3), (-6, 3))
REAR_GLASS = ((-7, -8), (7, -8), (6, -14), (-6, -14))


@lru_cache(maxsize=360)
def _car_sprite(degree, customer, alpha):
    """Cache small RGBA bitmaps. Translation needs only one Canvas coordinate change."""
    size, center = 55, 27
    rows = bytearray(size * (1 + 4 * size))
    angle = radians(degree or 0)
    co, si = cos(angle), sin(angle)
    paint = MAP_BLUE if customer else MAP_GREEN
    trim = "#a5d5ff" if customer else "#a7ffaf"
    dark = "#152a3a"

    def polygon(shape, color, scale=1.):
        points = [(center + scale * (x * co + y * si), center + scale * (-x * si + y * co))
                  for x, y in shape]
        pixel = bytes((*_rgb(color), alpha))
        for y in range(ceil(min(p[1] for p in points)), ceil(max(p[1] for p in points))):
            hits = sorted(ax + (bx - ax) * (y - ay) / (by - ay)
                          for (ax, ay), (bx, by) in zip(points, points[1:] + points[:1])
                          if min(ay, by) <= y < max(ay, by))
            for a, b in zip(hits[::2], hits[1::2]):
                left, right = ceil(a), ceil(b)
                i = y * (1 + 4 * size) + 1 + 4 * left
                rows[i:i + 4 * (right - left)] = pixel * (right - left)

    if degree is None:
        # A circular position marker carries no implied heading.
        disk = [(8 * cos(i * tau / 24), 8 * sin(i * tau / 24)) for i in range(24)]
        polygon(disk, trim, 1.3 if not customer else 1.)
        polygon(disk, paint, .8)
    else:
        # A wider mint rim stays visible when the blue car runs exactly over it.
        polygon(BODY, trim, 1.16 if not customer else 1.)
        polygon(BODY, paint, .99 if not customer else .9)
        polygon(GLASS, dark)
        polygon(REAR_GLASS, dark)
        for x in (-8, 5):
            polygon(((x, 14), (x + 3, 14), (x + 3, 17), (x, 17)), "#f4fbff")
            polygon(((x, -18), (x + 3, -18), (x + 3, -16), (x, -16)), "#fb9e89")
    return _png(size, size, rows)


def lane_point(point, heading, rotation, side, nose=0.0):
    if point is None or heading is None:
        return point

    angle = radians(round(rotation - degrees(heading)))
    dx, dy = sin(angle), cos(angle)
    lateral = 16.0 if side == 0 else -16.0
    x, y = point
    return x + lateral * dy - nose * dx, y - lateral * dx - nose * dy


class Car:
    def __init__(self, canvas, customer):
        self.canvas, self.customer = canvas, customer
        self.photo = tk.PhotoImage(master=canvas)
        self.item = canvas.create_image(0, 0, image=self.photo, tags="cars")
        self.key = None

    def position(self, point, heading, opacity, rotation):
        if point is None or opacity == 0:
            self.canvas.itemconfigure(self.item, state="hidden")
            return
        # In AC a positive heading turns the nose toward -X on this X/Z map.
        degree = None if heading is None else round(rotation - degrees(heading)) % 360
        key = degree, self.customer, round(255 * opacity)
        if key != self.key:
            self.photo.configure(data=_car_sprite(*key), format="png")
            self.key = key
        self.canvas.coords(self.item, *point)
        self.canvas.itemconfigure(self.item, state="normal")


def rounded_box(x0, y0, x1, y1, r):
    return (x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
            x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0)


class DrivePanel:
    def __init__(self, canvas, color, name, tag):
        self.cv, self.color, self.tag = canvas, color, tag
        self.base = canvas.create_polygon(0, 0, 0, 0, smooth=True, fill=PANEL, tags=tag)
        self.title = canvas.create_text(0, 0, text=name, font=("Microsoft YaHei UI", 11, "bold"), tags=tag)
        self.rim = canvas.create_oval(0, 0, 0, 0, width=5, tags=tag)
        self.spokes = [canvas.create_line(0, 0, 0, 0, width=4, capstyle="round", tags=tag) for _ in range(3)]
        self.hub = canvas.create_oval(0, 0, 0, 0, width=2, tags=tag)
        self.hands = [canvas.create_polygon(0, 0, 0, 0, smooth=True, tags=tag) for _ in range(2)]
        self.grips = [canvas.create_line(0, 0, 0, 0, width=2, tags=tag) for _ in range(4)]
        self.pedals = [canvas.create_polygon(0, 0, 0, 0, smooth=True, tags=tag) for _ in range(2)]
        self.feet = [canvas.create_polygon(0, 0, 0, 0, smooth=True, tags=tag) for _ in range(2)]
        self.treads = [canvas.create_line(0, 0, 0, 0, width=2, tags=tag) for _ in range(4)]
        self.values = [canvas.create_text(0, 0, font=("Microsoft YaHei UI", 9, "bold"), tags=tag) for _ in LABELS]
        self.opacity = None

    def place(self, center, width, height):
        self.x = center
        self.s = min(width / 194, (height - 14) / 239, 1.3)
        self.y = (height - 239 * self.s) / 2
        self.edge = width / 2 - 6
        self.cv.coords(self.base, *rounded_box(center - self.edge, 4, center + self.edge, height - 4, 12))
        self.cv.coords(self.title, *self.xy(0, 14))
        self.cv.coords(self.rim, *self.xy(-35, 37), *self.xy(35, 107))
        self.cv.coords(self.hub, *self.xy(-10, 62), *self.xy(10, 82))
        for item, x, y in zip(self.values, (0, -42, 42, 0), (122, 203, 203, 226)):
            self.cv.coords(item, *self.xy(x, y))

    def xy(self, x, y):
        return self.x + x * self.s, self.y + y * self.s

    def shade(self, opacity):
        if self.opacity == opacity:
            return
        self.opacity = opacity
        cv = self.cv
        cv.itemconfigure(self.tag, state="normal" if opacity else "hidden")
        if not opacity:
            return
        body = _fade(PANEL, BG, opacity)
        accent = _fade(self.color, BG, opacity)
        edge = _fade(self.color, body, opacity * .52)
        light = _fade("#e1f4ff", body, opacity * .8)
        cv.itemconfigure(self.base, fill=body, outline=edge)
        cv.itemconfigure(self.rim, outline=accent)
        cv.itemconfigure(self.hub, fill=body, outline=accent)
        for item in (self.title, *self.spokes, *self.values):
            cv.itemconfigure(item, fill=accent)
        for item in self.pedals:
            cv.itemconfigure(item, fill=_fade(GRID, body, opacity), outline=edge)
        for item in (*self.feet, *self.hands):
            cv.itemconfigure(item, fill=accent, outline=light)
        for item in (*self.treads, *self.grips):
            cv.itemconfigure(item, fill=body)

    def position(self, sample, opacity):
        self.shade(opacity)
        if not opacity:
            return
        cv = self.cv
        co, si = cos(sample.steer), sin(sample.steer)

        def rotate(x, y):
            return self.xy(x * co - y * si, 72 + x * si + y * co)

        for item, x, y in zip(self.spokes, (-31, 31, 0), (-13, -13, 31)):
            cv.coords(item, *rotate(0, 0), *rotate(x, y))
        for i, sign in enumerate((-1, 1)):
            hand = ((29, -24), (35, -23), (40, -16), (43, -8), (47, 1), (45, 6),
                    (40, 5), (35, -4), (29, -8), (25, -16))
            cv.coords(self.hands[i], *(n for x, y in hand for n in rotate(sign * x, y)))
            for j, y in enumerate((-17, -13)):
                cv.coords(self.grips[2 * i + j], *rotate(sign * 30, y), *rotate(sign * 35, y - 2))
        for i, (x, value) in enumerate(((-42, sample.brake), (42, sample.gas))):
            press = 13 * value
            a, b = self.xy(x - 13, 137 + press)
            c, d = self.xy(x + 13, 178 + press / 2)
            cv.coords(self.pedals[i], *rounded_box(a, b, c, d, 3))
            shoe = ((-10, 161), (-6, 155), (2, 154), (10, 160), (11, 170),
                    (8, 188), (5, 191), (-9, 188), (-12, 184))
            cv.coords(self.feet[i], *(n for dx, y in shoe for n in self.xy(x + dx, y - press)))
            for j, y in enumerate((166, 172)):
                cv.coords(self.treads[2 * i + j], *self.xy(x - 6, y - press), *self.xy(x + 6, y + 2 - press))
        for item, label, display in zip(self.values, LABELS, (
            f"{degrees(sample.steer):.1f}°", f"{sample.brake:.1%}", f"{sample.gas:.1%}", f"{sample.speed:.1f} km/h",
        )):
            cv.itemconfigure(item, text=f"{label} {display}")


class Scene:
    def __init__(self, canvas):
        self.cv = canvas
        self.detail = self.cursor = self.project = None
        self.opacity = .55
        self.cv.bind("<Configure>", self.layout)
        self.track_box = canvas.create_polygon(0, 0, 0, 0, smooth=True, fill=TRACK_BG, outline=GRID, tags="static")
        self.title = canvas.create_text(0, 0, anchor="w", fill=INK, font=("Microsoft YaHei UI", 10, "bold"), tags="static")
        self.road_note = canvas.create_text(0, 0, anchor="sw", fill=MUTED, font=("Microsoft YaHei UI", 8), tags="static")
        self.split = canvas.create_text(0, 0, anchor="se", font=("Microsoft YaHei UI", 11, "bold"), tags="static")

        # A native child window clips the road, markers and cars at every zoom.
        self.plot = tk.Canvas(canvas, bg=TRACK_BG, borderwidth=0, highlightthickness=0)
        self.plot.bind("<MouseWheel>", self._wheel)
        self.plot.bind("<ButtonPress-1>", lambda e: setattr(self, "drag", (e.x, e.y)))
        self.plot.bind("<B1-Motion>", self._pan)
        self.plot.bind("<ButtonRelease-1>", lambda _: setattr(self, "drag", None))
        self.plot.bind("<Double-Button-1>", lambda _: self.reset_view())
        self.toolbar = tk.Frame(canvas, bg=TRACK_BG)
        for title, command in (("−", lambda: self.zoom_by(.8)), ("+", lambda: self.zoom_by(1.25)),
                               ("还原", self.reset_view)):
            tk.Button(self.toolbar, text=title, command=command, relief="flat", bd=0, bg=GRID, fg=INK,
                      activebackground=PANEL, activeforeground=INK, font=("Microsoft YaHei UI", 8),
                      padx=6, pady=0).pack(side="left", padx=1)
        self.zoom_label = tk.Label(self.toolbar, bg=TRACK_BG, fg=MUTED, width=5, font=("Microsoft YaHei UI", 8))
        self.zoom_label.pack(side="left")

        self.static_own = CustomerTrace(self.plot)
        self.links = [canvas.create_line(0, 0, 0, 0, dash=(4, 5), tags="cars") for _ in range(2)]
        self.plot_links = [self.plot.create_line(0, 0, 0, 0, dash=(4, 5)) for _ in range(2)]
        self.anchor_links = [self.plot.create_line(0, 0, 0, 0, width=2, state="hidden") for _ in range(2)]
        self.ref_car, self.own_car = Car(self.plot, False), Car(self.plot, True)
        self.anchor_dots = [self.plot.create_oval(0, 0, 0, 0, width=2, state="hidden") for _ in range(2)]
        self.car_labels = [self.plot.create_text(0, 0, text=name, font=("Microsoft YaHei UI", 9, "bold"))
                           for name in ("基准", "客户")]
        self.models = (DrivePanel(canvas, GREEN, "基准圈", "ref-model"), DrivePanel(canvas, BLUE, "客户圈", "own-model"))
        self.clear()

    def clear(self):
        self.detail = self.cursor = self.project = self.drag = None
        self.zoom, self.pan_x, self.pan_y = 1., 0., 0.
        self.own_trace = []
        self.plot.delete("scenery")
        self.plot.place_forget()
        self.toolbar.place_forget()
        for model in self.models:
            model.shade(0)
        self.cv.itemconfigure("cars", state="hidden")
        self.cv.itemconfigure("static", state="hidden")

    def load(self, detail, replay):
        self.detail = detail
        self.cursor = None
        self.zoom, self.pan_x, self.pan_y = 1., 0., 0.
        laps = (replay.reference, replay.customer)
        starts = [_metrics(lap)["brake_start"] for lap in laps]
        braking = [p for p in starts if p is not None]
        self.start = min(braking) if len(braking) == 2 else replay.start
        self.focus_name = "起刹至出弯" if len(braking) == 2 else "弯段起点至出弯"
        if all(s.brake == 0 for s in replay.customer):
            self.focus_name += " · 客户全段未刹车"
        first = replay.read("position", replay.progress(self.start))
        self.paths, self.markers = [], []
        for i, side in enumerate(("reference", "customer")):
            a = first[i]
            rows = [{"x": a.x, "z": a.z}, *(s for s in detail[side] if s["p"] > self.start)]
            self.paths.append(parts(rows))
            if starts[i] is not None:
                sample = replay.read("position", replay.progress(starts[i]))[i]
                if sample.x is not None and sample.z is not None:
                    self.markers.append((("基准起刹", "客户起刹")[i], sample, i))
        history = detail.get("brake_history")
        if history:
            from .model import Sample
            self.focus_name = self.focus_name.replace("弯段起点", "此前起刹").replace("全段未刹车", "本弯未刹车")
            for i, side in enumerate(("reference", "customer")):
                key = history["markers"].get(side)
                prefix = history["paths"][side]
                first_sample = laps[i][0]
                rows = [*prefix, {"x": first_sample.x, "z": first_sample.z},
                        *(s for s in detail[side] if s["p"] > first_sample.p)]
                self.paths[i] = parts(rows)
                if key and key["x"] is not None and key["z"] is not None:
                    label = ("基准上次起刹", "客户上次起刹")[i]
                    self.markers.append((label, Sample(**key), i))
        for i, lap in enumerate(laps):
            if lap[-1].x is not None and lap[-1].z is not None:
                self.markers.append(("出弯", lap[-1], i))
                break
        self.layout()

    def layout(self, _=None):
        if self.detail is None:
            return
        w, h = self.cv.winfo_width(), self.cv.winfo_height()
        if w < 100 or h < 100:
            return
        left, right = round(w * .245 + 4), round(w * .755 - 4)
        self.cv.coords(self.track_box, *rounded_box(left, 4, right, h - 4, 12))
        self.cv.coords(self.title, left + 12, 18)
        self.cv.itemconfigure(self.title, text=f"第 {self.detail['corner']['id']} 弯 · {self.focus_name}")
        self.cv.coords(self.road_note, left + 12, h - 9)
        self.cv.coords(self.split, right - 12, h - 8)
        self.cv.itemconfigure("static", state="normal")
        self.toolbar.place(x=right - 9, y=18, anchor="e")
        self.plot_x, self.plot_y = left + 2, 34
        self.width, self.height = right - left - 4, h - self.plot_y - 30
        self.plot.place(x=self.plot_x, y=self.plot_y, width=self.width, height=self.height)
        for i, model in enumerate(self.models):
            model.place(w * (.1225 if i == 0 else .8775), w * .245, h)
        self._draw_view()

    def _draw_view(self):
        w, h = self.width, self.height
        road_width = 2 * min(50, max(26, round(h * .17)))
        pad = min(max(26, road_width / 2 + 4), (min(w, h) - 1) / 2)
        self.project = projector(self.paths[0] + self.paths[1], pad, pad, w - pad, h - pad, fit_corner=True)
        self.plot.delete("scenery")
        self.own_trace = []
        reference = []
        if self.project:
            self.project.scale *= self.zoom
            self.project.x += self.pan_x
            self.project.y += self.pan_y
            reference, self.own_trace = [
                [[self.project(p["x"], p["z"]) for p in segment] for segment in side if len(segment) >= 2]
                for side in self.paths
            ]
            road_width *= self.zoom
            for width, color in ((road_width + 2, "#60717b"), (road_width, ASPHALT), (4, MAP_GREEN)):
                for trace in reference:
                    node = self.plot.create_line(*(n for p in trace for n in p), fill=color, width=width,
                                                 capstyle="round", joinstyle="round", tags=("scenery", "ref-track"))
                    self.plot.tag_lower(node, self.static_own.item)
        hint = "路宽示意 · 圆点为实测车位" if reference else "仅显示已记录的走线"
        self.blank_note = hint + " · 滚轮缩放 / 拖动平移"
        self.cv.itemconfigure(self.road_note, text=self.blank_note)
        self.zoom_label.configure(text=f"{self.zoom:.0%}")
        self._draw_customer_and_marks()
        if self.cursor:
            self.update(*self.cursor)

    def _draw_customer_and_marks(self):
        self.static_own.draw(self.own_trace, self.opacity, self.width, self.height)
        self.plot.delete("marker")
        for name, sample, side in self.markers:
            if not self.project or (side == 1 and not self.opacity):
                continue
            x, y = self.project(sample.x, sample.z)
            if not (0 <= x < self.width and 0 <= y < self.height):
                continue
            exit_mark = name == "出弯"
            color = INK if exit_mark else (MAP_BLUE if side else MAP_GREEN)
            color = _fade(color, TRACK_BG, self.opacity if side else 1.)
            if not exit_mark and sample.heading is not None:
                raw_x, raw_y = x, y
                x, y = lane_point((x, y), sample.heading, self.project.rotation, side)
                tick = self.plot.create_line(
                    raw_x, raw_y, x, y, fill=color, tags=("scenery", "marker")
                )
                self.plot.tag_lower(tick, self.plot_links[0])
            # Put the two brake labels on opposite sides even when the points coincide.
            dx, dy = ((26, -19) if exit_mark else ((42, 24) if side else (-42, -24)))
            if not exit_mark and sample.heading is not None:
                if dx * (x - raw_x) + dy * (y - raw_y) < 0:
                    dx, dy = -dx, -dy
            tx = min(max(x + dx, 30), self.width - 30)
            ty = min(max(y + dy, 11), self.height - 11)
            tags = ("scenery", "marker")
            line = self.plot.create_line(x, y, tx, ty, fill=color, tags=tags)
            dot = self.plot.create_oval(x - 4, y - 4, x + 4, y + 4, fill=TRACK_BG, outline=color, width=2, tags=tags)
            label = self.plot.create_text(tx, ty, text=name, fill=color, font=("Microsoft YaHei UI", 8), tags=tags)
            box = self.plot.bbox(label)
            plaque = self.plot.create_rectangle(box[0] - 2, box[1], box[2] + 2, box[3], fill=TRACK_BG, outline="", tags=tags)
            for item in (line, dot, plaque, label):
                self.plot.tag_lower(item, self.plot_links[0])

    def zoom_by(self, factor, x=None, y=None):
        if not self.project:
            return
        zoom = min(4., max(.5, self.zoom * factor))
        x = 0 if x is None else x - self.width / 2
        y = 0 if y is None else y - self.height / 2
        self.pan_x = x + (self.pan_x - x) * zoom / self.zoom
        self.pan_y = y + (self.pan_y - y) * zoom / self.zoom
        self.zoom = zoom
        self._draw_view()

    def _wheel(self, event):
        if event.delta:
            self.zoom_by(1.25 if event.delta > 0 else .8, event.x, event.y)
        return "break"

    def _pan(self, event):
        if self.drag and self.project:
            limit_x, limit_y = self.width * self.zoom / 2, self.height * self.zoom / 2
            self.pan_x = max(-limit_x, min(limit_x, self.pan_x + event.x - self.drag[0]))
            self.pan_y = max(-limit_y, min(limit_y, self.pan_y + event.y - self.drag[1]))
            self.drag = event.x, event.y
            self._draw_view()

    def reset_view(self):
        if self.detail is not None:
            self.zoom, self.pan_x, self.pan_y = 1., 0., 0.
            self._draw_view()

    def transparency(self, percent):
        self.opacity = 1 - percent / 100
        if self.detail is not None and hasattr(self, "width"):
            self._draw_customer_and_marks()
            if self.cursor:
                self.update(*self.cursor)

    def update(self, ref, own, difference):
        self.cursor = ref, own, difference
        if self.detail is None or not hasattr(self, "width"):
            return
        self.cv.itemconfigure(self.split, text=f"累计 {difference:+.3f} s", fill=loss_color(difference))
        before = max(ref.p, own.p) < self.start
        self.cv.itemconfigure(self.road_note, text="尚未进入图示区间" if before else self.blank_note)
        anchors = []
        for sample, opacity in ((ref, 1.), (own, self.opacity)):
            point = None
            if self.project and sample.x is not None and sample.z is not None and sample.p >= self.start and opacity:
                x, y = self.project(sample.x, sample.z)
                if -25 < x < self.width + 25 and -25 < y < self.height + 25:
                    point = x, y
            anchors.append(point)
        rotation = self.project.rotation if self.project else 0
        points = [
            lane_point(anchors[0], ref.heading, rotation, 0, nose=21.0 * 1.16),
            lane_point(anchors[1], own.heading, rotation, 1, nose=21.0),
        ]
        for i, (model, sample, car, link, inside_link, opacity) in enumerate(zip(
            self.models, (ref, own), (self.ref_car, self.own_car), self.links, self.plot_links, (1., self.opacity)
        )):
            model.position(sample, opacity)
            point, anchor = points[i], anchors[i]
            color = _fade(MAP_BLUE if i else MAP_GREEN, TRACK_BG, opacity)
            if point != anchor:
                self.plot.coords(self.anchor_links[i], *anchor, *point)
                self.plot.itemconfigure(self.anchor_links[i], state="normal", fill=color)
                ax, ay = anchor
                r = 2.5 if i else 5
                self.plot.coords(self.anchor_dots[i], ax - r, ay - r, ax + r, ay + r)
                self.plot.itemconfigure(self.anchor_dots[i], state="normal", outline=color, fill=color if i else "")
            else:
                self.plot.itemconfigure(self.anchor_links[i], state="hidden")
                self.plot.itemconfigure(self.anchor_dots[i], state="hidden")
            if point:
                x, y = point
                edge = model.x + (model.edge if i == 0 else -model.edge)
                wheel_y = model.xy(0, 72)[1]
                self.cv.coords(link, edge, wheel_y, x + self.plot_x, y + self.plot_y)
                self.cv.itemconfigure(link, state="normal", fill=color)
                self.plot.coords(inside_link, edge - self.plot_x, wheel_y - self.plot_y, x, y)
                self.plot.itemconfigure(inside_link, state="normal", fill=color)
            else:
                self.cv.itemconfigure(link, state="hidden")
                self.plot.itemconfigure(inside_link, state="hidden")
            car.position(point, sample.heading, opacity, rotation)
        a, b = points
        overlap = a and b and hypot(a[0] - b[0], a[1] - b[1]) < 55
        for i, (item, point) in enumerate(zip(self.car_labels, points)):
            self.plot.itemconfigure(item, state="normal" if overlap else "hidden")
            if overlap:
                x, y = point
                left_side = (a[0] <= b[0]) == (i == 0)
                x = max(16, min(self.width - 16, x + (-36 if left_side else 36)))
                y = max(10, min(self.height - 10, y + (-18 if left_side else 18)))
                self.plot.coords(item, x, y)
                self.plot.itemconfigure(item, fill=_fade(MAP_BLUE if i else MAP_GREEN, TRACK_BG, self.models[i].opacity))

