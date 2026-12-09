#!/usr/bin/env python3
"""
claude_cube.py: a real-time 3D Rubik's Cube for the terminal.

How it works
  * The cube is modelled as 27 cubies with integer positions; each sticker is
    keyed by the world-space direction it faces. A turn rotates the cubies in
    a layer, which makes smooth animation trivial: draw the layer rotated by
    a fraction of 90 degrees, then commit the integer rotation.
  * Rendering is a tiny software rasteriser: perspective projection, z-buffer,
    Lambert + specular lighting, anti-aliased rounded stickers. Every terminal
    cell holds two square pixels via the upper-half block (fg = top pixel,
    bg = bottom pixel) in 24-bit colour.
  * Mouse (SGR mode): grab a sticker and drag to turn its layer; drag empty
    space to orbit (with inertia); scroll to zoom.

Usage
    python3 claude_cube.py               play
    python3 claude_cube.py --snapshot    print one rendered frame and exit
    python3 claude_cube.py --selftest    run the logic tests
"""

from __future__ import annotations

import math
import os
import random
import re
import select
import shutil
import sys
import time
from collections import deque

# ═════════════════════════════════════════════════════════════════════════════
#  Cube model
# ═════════════════════════════════════════════════════════════════════════════

FACE_NORMALS = {
    "U": (0, 1, 0), "D": (0, -1, 0),
    "R": (1, 0, 0), "L": (-1, 0, 0),
    "F": (0, 0, 1), "B": (0, 0, -1),
}
STICKER_RGB = {
    "U": (236, 236, 228),  # white
    "D": (255, 207, 0),    # yellow
    "R": (200, 16, 46),    # red
    "L": (255, 106, 0),    # orange
    "F": (0, 160, 80),     # green
    "B": (0, 80, 200),     # blue
}
PLASTIC_RGB = (20, 20, 24)

# name -> (axis, layers, quarter turns about +axis that make one clockwise turn)
# Clockwise is judged looking at the named face from outside the cube.
# Filled in by configure() for the chosen size.
MOVE_DEFS: dict[str, tuple] = {}
SIZE = 3
COORDS: list = []   # layer coordinates along each axis, e.g. -1 0 1, or -1.5 -0.5 0.5 1.5
OUTER = 1           # coordinate of the outer layers

# face -> (axis, sign of its normal, quarter-turn direction for clockwise)
_FACE_AXES = {"R": (0, 1, -1), "L": (0, -1, 1), "U": (1, 1, -1),
              "D": (1, -1, 1), "F": (2, 1, -1), "B": (2, -1, 1)}


def configure(n: int) -> None:
    """Set up the cube size. Layer coordinates step by 1 and are centred on 0,
    so a 3x3 uses -1 0 1 and a 4x4 uses ±0.5 ±1.5 (halves rotate exactly)."""
    global SIZE, OUTER
    if not 2 <= n <= 9:
        raise ValueError("cube size must be between 2 and 9")
    SIZE = n
    h = (n - 1) / 2
    COORDS[:] = [int(i - h) if n % 2 else i - h for i in range(n)]
    OUTER = COORDS[-1]
    defs = {}
    for face, (ax, sg, d) in _FACE_AXES.items():
        defs[face] = (ax, (sg * OUTER,), d)
    if n >= 3:
        inner = tuple(COORDS[1:-1])
        defs["M"], defs["E"], defs["S"] = (0, inner, 1), (1, inner, 1), (2, inner, -1)
        for face, (ax, sg, d) in _FACE_AXES.items():
            defs[face + "w"] = (ax, (sg * OUTER, sg * (OUTER - 1)), d)
    everything = tuple(COORDS)
    defs["x"], defs["y"], defs["z"] = (0, everything, -1), (1, everything, -1), (2, everything, -1)
    for face, (ax, sg, d) in _FACE_AXES.items():
        for k in range(2, n // 2 + 1):          # 2R: just the 2nd layer in from R
            defs[f"{k}{face}"] = (ax, (sg * (OUTER - k + 1),), d)
        for k in range(3, n):                   # 3Rw: the outer three layers
            defs[f"{k}{face}w"] = (ax, tuple(sg * (OUTER - j) for j in range(k)), d)
    MOVE_DEFS.clear()
    MOVE_DEFS.update(defs)


configure(3)

NORMALS = [(1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)]
NORMAL_INDEX = {n: i for i, n in enumerate(NORMALS)}


def rot_q(v: tuple, axis: int, q: int) -> tuple:
    """Rotate an integer vector by q quarter turns (right-handed) about an axis."""
    x, y, z = v
    for _ in range(q % 4):
        if axis == 0:
            y, z = -z, y
        elif axis == 1:
            x, z = z, -x
        else:
            x, y = -y, x
    return (x, y, z)


class Move:
    __slots__ = ("name", "turns", "view")

    def __init__(self, name: str, turns: int = 1, view: "Move | None" = None):
        self.name = name
        self.turns = 2 if abs(turns) == 2 else turns  # 1, -1 (prime) or 2
        self.view = view  # the same move as the player saw it (relative to the camera)

    @property
    def axis(self) -> int:
        return MOVE_DEFS[self.name][0]

    @property
    def layers(self) -> tuple:
        return MOVE_DEFS[self.name][1]

    @property
    def quarters(self) -> int:
        return MOVE_DEFS[self.name][2] * self.turns

    @property
    def is_rotation(self) -> bool:
        return self.name in ("x", "y", "z")

    def inverse(self) -> "Move":
        view = self.view.inverse() if self.view else None
        return Move(self.name, 2 if self.turns == 2 else -self.turns, view)

    def __str__(self) -> str:
        if self.view is not None:
            return str(self.view)
        return self.name + {1: "", -1: "'", 2: "2"}[self.turns]

    __repr__ = __str__

    def __eq__(self, other) -> bool:
        return isinstance(other, Move) and (self.name, self.turns) == (other.name, other.turns)


_TOKEN = re.compile(r"(\d?[URFDLB]w?|[MES]|[urfdlbxyz])(2'|'2|2|'|’)?")


def parse_moves(text: str) -> list[Move]:
    """Parse standard notation: R U R' U2 M E S x y z Rw r (lowercase = wide)."""
    out, i = [], 0
    text = text.replace("(", " ").replace(")", " ").replace(",", " ")
    while i < len(text):
        if text[i].isspace():
            i += 1
            continue
        m = _TOKEN.match(text, i)
        if not m:
            raise ValueError(f"can't read {text[i:i + 6]!r}")
        name, suffix = m.group(1), m.group(2) or ""
        if name in "urfdlb":
            name = name.upper() + "w"
        turns = 2 if "2" in suffix else (-1 if suffix else 1)
        if name not in MOVE_DEFS:
            raise ValueError(f"{name} isn't a move on a {SIZE}×{SIZE}")
        out.append(Move(name, turns))
        i = m.end()
    return out


def move_for(axis: int, layer, quarters: int) -> Move:
    """The named single-layer move that turns `layer` by one quarter about +axis."""
    return named(axis, (layer,), quarters)


def named(axis: int, layers: tuple, quarters: int) -> Move:
    """The named move turning `layers` by `quarters` (±1 or ±2) about +axis."""
    layers = tuple(sorted(layers))
    for name, (ax, ls, sign) in MOVE_DEFS.items():
        if ax == axis and tuple(sorted(ls)) == layers:
            return Move(name, quarters * sign)
    raise ValueError("no such move")


def view_frame(V: tuple) -> list[tuple[int, int]]:
    """Which cube direction currently points right, up and toward the viewer.

    Returns [(world_axis, sign)] for the view's right, up and front axes, always
    a proper right-handed frame, so relative moves stay valid cube moves.
    """
    front = max(((k, s) for k in range(3) for s in (1, -1)), key=lambda ks: V[2][ks[0]] * ks[1])
    up = max(((k, s) for k in range(3) if k != front[0] for s in (1, -1)),
             key=lambda ks: V[1][ks[0]] * ks[1])
    u = [0, 0, 0]
    f = [0, 0, 0]
    u[up[0]], f[front[0]] = up[1], front[1]
    r = (u[1] * f[2] - u[2] * f[1], u[2] * f[0] - u[0] * f[2], u[0] * f[1] - u[1] * f[0])
    k = next(i for i in range(3) if r[i])
    return [(k, r[k]), up, front]


def remap(move: Move, frame: list, to_world: bool = True) -> Move:
    """Translate a move between the viewer's frame and the cube's world frame."""
    if to_world:
        k, s = frame[move.axis]
    else:
        k = next(i for i, (ax, _) in enumerate(frame) if ax == move.axis)
        s = frame[k][1]
    return named(k, tuple(l * s for l in move.layers), move.quarters * s)


def random_scramble(n: int | None = None, rng=random) -> list[Move]:
    """Random-move scramble in the WCA style: outer turns, plus Rw Uw Fw on 4x4+."""
    n = n or {2: 11, 3: 25, 4: 40, 5: 60}.get(SIZE, 80)
    pool = list("URFDLB") + (["Rw", "Uw", "Fw"] if SIZE >= 4 else [])
    out: list[Move] = []
    axis, used = None, set()
    while len(out) < n:
        face = rng.choice(pool)
        ax = MOVE_DEFS[face][0]
        if ax == axis and face in used:
            continue  # no "R R" and no "R L R"
        if ax != axis:
            axis, used = ax, set()
        used.add(face)
        out.append(Move(face, rng.choice((1, -1, 2))))
    return out


class Cubie:
    __slots__ = ("pos", "stickers")

    def __init__(self, pos: tuple, stickers: dict):
        self.pos = pos
        self.stickers = stickers  # world normal -> home face letter


class Cube:
    # For the 2D net: face -> (normal, right, down) as the face is drawn.
    NET_AXES = {
        "U": ((0, 1, 0), (1, 0, 0), (0, 0, 1)),
        "F": ((0, 0, 1), (1, 0, 0), (0, -1, 0)),
        "R": ((1, 0, 0), (0, 0, -1), (0, -1, 0)),
        "B": ((0, 0, -1), (-1, 0, 0), (0, -1, 0)),
        "L": ((-1, 0, 0), (0, 0, 1), (0, -1, 0)),
        "D": ((0, -1, 0), (1, 0, 0), (0, 0, -1)),
    }

    def __init__(self):
        self.reset()

    def reset(self) -> None:
        self.cubies: list[Cubie] = []
        for x in COORDS:
            for y in COORDS:
                for z in COORDS:
                    p = (x, y, z)
                    st = {n: f for f, n in FACE_NORMALS.items()
                          if p[0] * n[0] + p[1] * n[1] + p[2] * n[2] == OUTER}
                    self.cubies.append(Cubie(p, st))  # inner ones fill the gaps mid-turn

    def apply(self, move: Move) -> None:
        axis, layers, q = move.axis, move.layers, move.quarters
        for c in self.cubies:
            if c.pos[axis] in layers:
                c.pos = rot_q(c.pos, axis, q)
                c.stickers = {rot_q(n, axis, q): f for n, f in c.stickers.items()}

    def apply_all(self, moves) -> None:
        for m in moves:
            self.apply(m)

    def is_solved(self) -> bool:
        seen: dict = {}
        for c in self.cubies:
            for n, f in c.stickers.items():
                if seen.setdefault(n, f) != f:
                    return False
        return True

    def net(self) -> dict[str, list[list[str]]]:
        """Each face as an N×N grid of home-face letters."""
        at = {c.pos: c for c in self.cubies}
        out = {}
        for face, (n, r, d) in self.NET_AXES.items():
            grid = []
            for row in range(SIZE):
                line = []
                for col in range(SIZE):
                    p = tuple(n[i] * OUTER + COORDS[col] * r[i] + COORDS[row] * d[i]
                              for i in range(3))
                    line.append(at[p].stickers[n])
                grid.append(line)
            out[face] = grid
        return out

    def signature(self) -> tuple:
        return tuple(sorted((c.pos, tuple(sorted(c.stickers.items()))) for c in self.cubies))


# ═════════════════════════════════════════════════════════════════════════════
#  Maths helpers
# ═════════════════════════════════════════════════════════════════════════════


def axis_matrix(axis: int, a: float) -> tuple:
    c, s = math.cos(a), math.sin(a)
    if axis == 0:
        return ((1, 0, 0), (0, c, -s), (0, s, c))
    if axis == 1:
        return ((c, 0, s), (0, 1, 0), (-s, 0, c))
    return ((c, -s, 0), (s, c, 0), (0, 0, 1))


def mat_mul(a: tuple, b: tuple) -> tuple:
    return tuple(tuple(sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3))
                 for i in range(3))


def normalize(v: tuple) -> tuple:
    n = math.sqrt(sum(c * c for c in v))
    return tuple(c / n for c in v)


def pack(rgb) -> int:
    r, g, b = (max(0, min(255, int(c))) for c in rgb)
    return (r << 16) | (g << 8) | b


def lerp_rgb(a, b, t):
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


# ═════════════════════════════════════════════════════════════════════════════
#  Camera
# ═════════════════════════════════════════════════════════════════════════════

def q_axis(axis: int, deg: float) -> tuple:
    h = math.radians(deg) / 2
    v = [0.0, 0.0, 0.0]
    v[axis] = math.sin(h)
    return (math.cos(h), v[0], v[1], v[2])


def q_mul(a: tuple, b: tuple) -> tuple:
    w1, x1, y1, z1 = a
    w2, x2, y2, z2 = b
    return (w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
            w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2)


def q_norm(q: tuple) -> tuple:
    n = math.sqrt(sum(c * c for c in q))
    return tuple(c / n for c in q)


def q_dot(a: tuple, b: tuple) -> float:
    return sum(x * y for x, y in zip(a, b))


def q_angle(a: tuple, b: tuple) -> float:
    return 2 * math.degrees(math.acos(min(1.0, abs(q_dot(a, b)))))


def q_slerp(a: tuple, b: tuple, t: float) -> tuple:
    d = q_dot(a, b)
    if d < 0:
        b, d = tuple(-c for c in b), -d
    if d > 0.9995:
        return q_norm(tuple(x + (y - x) * t for x, y in zip(a, b)))
    th = math.acos(d)
    sa, sb = math.sin((1 - t) * th), math.sin(t * th)
    return q_norm(tuple(x * sa + y * sb for x, y in zip(a, b)))


def q_to_mat(q: tuple) -> tuple:
    w, x, y, z = q
    return ((1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)),
            (2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)),
            (2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)))


def q_from_mat(m: tuple) -> tuple:
    tr = m[0][0] + m[1][1] + m[2][2]
    if tr > 0:
        s = math.sqrt(tr + 1) * 2
        q = (s / 4, (m[2][1] - m[1][2]) / s, (m[0][2] - m[2][0]) / s, (m[1][0] - m[0][1]) / s)
    elif m[0][0] > m[1][1] and m[0][0] > m[2][2]:
        s = math.sqrt(1 + m[0][0] - m[1][1] - m[2][2]) * 2
        q = ((m[2][1] - m[1][2]) / s, s / 4, (m[0][1] + m[1][0]) / s, (m[0][2] + m[2][0]) / s)
    elif m[1][1] > m[2][2]:
        s = math.sqrt(1 + m[1][1] - m[0][0] - m[2][2]) * 2
        q = ((m[0][2] - m[2][0]) / s, (m[0][1] + m[1][0]) / s, s / 4, (m[1][2] + m[2][1]) / s)
    else:
        s = math.sqrt(1 + m[2][2] - m[0][0] - m[1][1]) * 2
        q = ((m[1][0] - m[0][1]) / s, (m[0][2] + m[2][0]) / s, (m[1][2] + m[2][1]) / s, s / 4)
    return q_norm(q)


def _cube_group() -> list[tuple]:
    """The 24 rotations that map the cube onto itself."""
    from itertools import permutations, product
    out = []
    for perm in permutations(range(3)):
        for signs in product((1, -1), repeat=3):
            m = tuple(tuple(signs[i] if j == perm[i] else 0 for j in range(3)) for i in range(3))
            det = (m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
                   - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
                   + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0]))
            if det == 1:
                out.append(m)
    return out


# Snap views: turn so one face shows ~65% of the width and its neighbour ~35%
# (tan θ = 35/65), tilted 22.5° so the top face shows a little. Up/down tip in
# 45° steps about the screen's horizontal axis, so the tilts are ±22.5° (clean
# views from above / below) and ±67.5° (looking mostly at the top / bottom).
SNAP_YAW = math.degrees(math.atan(35 / 65))  # ≈ 28.3°
SNAP_PITCH = 22.5
SNAP_TILTS = (22.5, -22.5, 67.5, -67.5)
HOME = q_mul(q_axis(0, SNAP_PITCH), q_axis(1, -SNAP_YAW))  # F front, R and U showing
CUBE_GROUP = _cube_group()


def _snap_quat(g: int, ys: int, tilt_deg: float) -> tuple:
    """Snap view: cube orientation CUBE_GROUP[g], turned ys·yaw, tilted tilt_deg."""
    tilt = q_mul(q_axis(0, tilt_deg), q_axis(1, ys * SNAP_YAW))
    return q_norm(q_mul(tilt, q_from_mat(CUBE_GROUP[g])))


SNAP_VIEWS = {(g, ys, t): _snap_quat(g, ys, t)
              for g in range(len(CUBE_GROUP)) for ys in (1, -1) for t in SNAP_TILTS}


def nearest_snap(q: tuple) -> tuple:
    """The (g, ys, tilt) key of the snap view closest to orientation q (the
    gentler tilt wins a tie, so a cube tipped past upside down reads upright)."""
    return max(SNAP_VIEWS, key=lambda k: (round(abs(q_dot(q, SNAP_VIEWS[k])), 9), -abs(k[2])))


def _group_index(m: tuple) -> int:
    key = tuple(tuple(round(v) for v in row) for row in m)
    return CUBE_GROUP.index(key)


class Camera:
    """Free trackball camera. Drags rotate about the screen's own axes, so the
    cube can be spun any way at all, with no gimbal limits. The orientation
    eases towards a target, and a flick keeps it spinning for a moment."""

    def __init__(self):
        self.q = self.qt = HOME
        self.zoom = self.t_zoom = 1.0
        self.v_yaw = self.v_pitch = 0.0  # inertia, degrees/second about screen y / x
        self.spin = 0.0                  # pending celebratory spin, degrees

    def nudge(self, dyaw: float, dpitch: float, instant: bool = False) -> None:
        r = q_mul(q_axis(0, dpitch), q_axis(1, dyaw))
        self.qt = q_norm(q_mul(r, self.qt))
        if instant:
            self.q = self.qt

    def reset(self) -> None:
        self.qt = HOME
        self.t_zoom = 1.0
        self.v_yaw = self.v_pitch = 0.0

    def snap(self) -> None:
        self.qt = SNAP_VIEWS[nearest_snap(self.qt)]
        self.v_yaw = self.v_pitch = 0.0

    def step(self, axis: int, sign: int) -> None:
        """Arrow keys in snap mode.

        Left/right: first swap which side face shows, then turn the cube a
        quarter, so 8 stops around, at whatever tilt you're at. Up/down: always
        tip 45° about the screen's horizontal axis. ↑ tips the front up, so one
        press shows the bottom and ↓ tips straight back; keep going to tumble."""
        if axis == 0:
            self.qt = SNAP_VIEWS[nearest_snap(q_mul(q_axis(0, sign * 45), self.qt))]
            return
        g, ys, tilt = nearest_snap(self.qt)
        if ys == -sign:
            ys = sign
        else:
            ys = -sign
            g = _group_index(mat_mul(axis_matrix(1, sign * math.pi / 2), CUBE_GROUP[g]))
        self.qt = SNAP_VIEWS[(g, ys, tilt)]

    def update(self, dt: float, dragging: bool) -> None:
        if not dragging and (self.v_yaw or self.v_pitch):
            self.nudge(self.v_yaw * dt, self.v_pitch * dt)
            decay = math.exp(-2.8 * dt)
            self.v_yaw *= decay
            self.v_pitch *= decay
            if abs(self.v_yaw) < 2 and abs(self.v_pitch) < 2:
                self.v_yaw = self.v_pitch = 0.0
        if self.spin:
            d = min(self.spin, max(self.spin * (1 - math.exp(-3 * dt)), 90 * dt))
            r = q_axis(1, d)
            self.q, self.qt = q_norm(q_mul(r, self.q)), q_norm(q_mul(r, self.qt))
            self.spin -= d
            if self.spin < 0.01:
                self.spin = 0.0
        k = 1 - math.exp(-14 * dt)
        self.q = q_slerp(self.q, self.qt, k)
        self.zoom += (self.t_zoom - self.zoom) * k

    @property
    def moving(self) -> bool:
        return (q_angle(self.q, self.qt) > 0.02 or abs(self.t_zoom - self.zoom) > 0.001
                or bool(self.v_yaw or self.v_pitch or self.spin))

    def matrix(self, target: bool = False) -> tuple:
        return q_to_mat(self.qt if target else self.q)


# ═════════════════════════════════════════════════════════════════════════════
#  Renderer
# ═════════════════════════════════════════════════════════════════════════════

DIST = 10.0                                  # camera distance from cube centre
LIGHT = normalize((-0.35, 0.85, 0.55))       # view space, upper-left-front
HALF = normalize((LIGHT[0], LIGHT[1], LIGHT[2] + 1.0))
AMBIENT, DIFFUSE, SPECULAR = 0.40, 0.66, 0.30

STICKER_HALF = 0.5 - 0.085                   # sticker half-size in face uv units
STICKER_RADIUS = 0.15
STICKER_CORE = STICKER_HALF - STICKER_RADIUS
AA_LEVELS = 8


PEEK_SHOW = 0.25      # show a peek once its face is this hidden (view-space z of its normal)
PEEK_DIST = 3.55      # how far from the centre peeks float, in cube units
PEEK_SCALE = 0.6
PEEK_TILT = 0.75      # how far peeks turn to face the viewer (1 = flat on)
PEEK_FIT = {None: 1.0, "edges": 0.95, "faces": 0.64}  # shrink the scene so peeks fit
PEEK_MODES = [None, "edges", "faces"]


def _rotation_between(a: tuple, b: tuple, amount: float = 1.0) -> tuple:
    """Rotation taking unit vector a part (`amount`) of the way onto unit vector b."""
    ax = (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])
    s = math.sqrt(sum(c * c for c in ax))
    cos = max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b))))
    if s < 1e-9:
        return ((1, 0, 0), (0, 1, 0), (0, 0, 1))
    x, y, z = (c / s for c in ax)
    t = math.atan2(s, cos) * amount
    c, sn, C = math.cos(t), math.sin(t), 1 - math.cos(t)
    return ((c + x * x * C, x * y * C - z * sn, x * z * C + y * sn),
            (y * x * C + z * sn, c + y * y * C, y * z * C - x * sn),
            (z * x * C - y * sn, z * y * C + x * sn, c + z * z * C))


def _face_corners(n: tuple) -> list[tuple]:
    ax = next(i for i in range(3) if n[i])
    t1 = [0, 0, 0]
    t1[(ax + 1) % 3] = 1
    t2 = [0, 0, 0]
    t2[(ax + 2) % 3] = 1
    return [tuple(0.5 * n[i] + 0.5 * su * t1[i] + 0.5 * sv * t2[i] for i in range(3))
            for su, sv in ((-1, -1), (1, -1), (1, 1), (-1, 1))]


FACE_CORNERS = {n: _face_corners(n) for n in NORMALS}


class Renderer:
    def __init__(self):
        self.w = self.h = 0
        self.bg: list[int] = []
        self._bg_key = None
        self.color: list[int] = []
        self.pick: list[int] = []
        self._esc: dict[int, str] = {}
        self._view = None
        self._focal = 1.0
        self.dist = DIST
        self.fit = 1.0  # extra scale so peeks have room
        self.antialias = True

    # ── setup ──────────────────────────────────────────────────────────────
    def focal(self, zoom: float) -> float:
        # projected cube radius ≈ 0.40 of the smaller screen dimension
        return 0.40 * min(self.w, self.h) * DIST / 2.55 * zoom

    def _background(self, zoom: float) -> None:
        key = (self.w, self.h, round(zoom, 3))
        if key == self._bg_key:
            return
        self._bg_key = key
        W, H = self.w, self.h
        top, bottom = (30, 33, 48), (9, 9, 13)
        cx, cy = W / 2, H / 2
        R = self.focal(zoom) * 1.6 / DIST
        sx, sy, rx, ry = cx, cy + R * 1.32, R * 1.15, R * 0.26
        diag = math.hypot(cx, cy) or 1
        bg = []
        for y in range(H):
            row = lerp_rgb(top, bottom, y / max(1, H - 1))
            for x in range(W):
                vig = 1 - 0.35 * (math.hypot(x - cx, y - cy) / diag) ** 2
                e = ((x - sx) / rx) ** 2 + ((y - sy) / ry) ** 2
                shadow = 1 - 0.6 * max(0.0, 1 - e) ** 1.5
                k = vig * shadow
                bg.append(pack((row[0] * k, row[1] * k, row[2] * k)))
        self.bg = bg

    # ── projection ─────────────────────────────────────────────────────────
    def project(self, p: tuple, view: tuple | None = None, focal: float | None = None):
        V = view or self._view
        f = focal or self._focal
        vx = V[0][0] * p[0] + V[0][1] * p[1] + V[0][2] * p[2]
        vy = V[1][0] * p[0] + V[1][1] * p[1] + V[1][2] * p[2]
        vz = V[2][0] * p[0] + V[2][1] * p[1] + V[2][2] * p[2]
        s = f / (self.dist - vz)
        return self.w / 2 + vx * s, self.h / 2 - vy * s

    # ── frame ──────────────────────────────────────────────────────────────
    def render(self, cube: Cube, cam: Camera, anim=None, particles=(), peeks=None) -> None:
        """anim = (axis, layers, angle_radians) for the layer currently turning."""
        W, H = self.w, self.h
        if W <= 0 or H <= 0:
            return
        zoom = cam.zoom * self.fit
        self._background(zoom)
        self._buf = (self.bg[:], [0.0] * (W * H), [0] * (W * H))
        V = cam.matrix()
        self._view, self._focal = V, self.focal(zoom)
        # bigger cubes are bigger in world units; back the camera off to match
        self.dist = DIST * SIZE / 3

        A = axis_matrix(anim[0], anim[2]) if anim else None
        VA = mat_mul(V, A) if anim else None
        for idx, c in enumerate(cube.cubies):
            p = c.pos
            moving = bool(anim) and p[anim[0]] in anim[1]
            faces = list(c.stickers.items())
            if anim:
                # open the cut: expose plastic faces between turning and still layers
                ax, layers = anim[0], anim[1]
                for s in (-1, 1):
                    n = tuple(s if i == ax else 0 for i in range(3))
                    nb = p[ax] + s
                    if n not in c.stickers and -OUTER <= nb <= OUTER and (nb in layers) != moving:
                        faces.append((n, None))
            M = VA if moving else V
            for n, letter in faces:
                self._face(M, p, n, letter, idx * 8 + NORMAL_INDEX[n] + 1)

        if peeks == "faces":
            self._peeks(cube, V, anim, A)
        elif peeks == "edges":
            self._edge_peeks(cube, V, anim, VA)

        color = self._buf[0]
        for pt in particles:
            x, y = int(pt[0]), int(pt[1])
            if 0 <= x < W and 0 <= y < H:
                color[y * W + x] = pt[4]
        self.color, self.pick = color, self._buf[2]

    def _peeks(self, cube: Cube, V: tuple, anim, A) -> None:
        """Show each hidden face as an X-ray 'hint' floating beside the cube, on the
        side where that face is, tilted towards the viewer so it stays readable."""
        for h in NORMALS:
            hv = tuple(V[r][0] * h[0] + V[r][1] * h[1] + V[r][2] * h[2] for r in range(3))
            hx, hy, hz = hv
            fade = (PEEK_SHOW - hz) / 0.2
            if fade <= 0:
                continue  # the face is plainly visible already
            fade = min(1.0, fade)
            # where to put it: the direction the face points on screen; when it
            # points straight away from us, ease towards the upper right
            l = math.hypot(hx, hy)
            if l < 0.4:
                hx, hy = hx + (0.4 - l) * 0.6, hy + (0.4 - l) * 0.8
                l = math.hypot(hx, hy)
            ox, oy = (hx / l * PEEK_DIST * SIZE / 3, hy / l * PEEK_DIST * SIZE / 3)
            # mirror the cube through the plane perpendicular to h: the hidden
            # face lands at -1.5h, laid out as if seen through the cube
            R = tuple(tuple((1 if i == j else 0) - 2 * h[i] * h[j] for j in range(3)) for i in range(3))
            VR = mat_mul(V, R)
            VRA = mat_mul(VR, A) if anim else None
            c = tuple(-SIZE / 2 * x for x in hv)
            # tilt it most of the way to face the camera
            nr = tuple(-x for x in hv)
            B = _rotation_between(nr, (0.0, 0.0, 1.0), PEEK_TILT)
            post = (B, c, PEEK_SCALE, ox, oy)
            dim = 0.82 * fade
            for c_ in cube.cubies:
                moving = bool(anim) and c_.pos[anim[0]] in anim[1]
                for n, letter in c_.stickers.items():
                    if moving:
                        wn = tuple(A[r][0] * n[0] + A[r][1] * n[1] + A[r][2] * n[2] for r in range(3))
                    else:
                        wn = n
                    if wn[0] * h[0] + wn[1] * h[1] + wn[2] * h[2] < 0.5:
                        continue
                    self._face(VRA if moving else VR, c_.pos, n, letter, 0, post, dim)

    def _face(self, M, p, n, letter, pid, post=None, dim=1.0) -> None:
        """Light, project and rasterise one cubie face. `post` = (B, c, S, ox, oy)
        re-poses a peek in view space: v -> B(v - c)·S + (ox, oy, 0)."""
        (m00, m01, m02), (m10, m11, m12), (m20, m21, m22) = M
        nx = m00 * n[0] + m01 * n[1] + m02 * n[2]
        ny = m10 * n[0] + m11 * n[1] + m12 * n[2]
        nz = m20 * n[0] + m21 * n[1] + m22 * n[2]
        if post:
            B, (c0, c1, c2), S, ox, oy = post
            nx, ny, nz = (B[r][0] * nx + B[r][1] * ny + B[r][2] * nz for r in range(3))
            (b00, b01, b02), (b10, b11, b12), (b20, b21, b22) = B
        else:
            fx, fy, fz = p[0] + 0.5 * n[0], p[1] + 0.5 * n[1], p[2] + 0.5 * n[2]
            cvx = m00 * fx + m01 * fy + m02 * fz
            cvy = m10 * fx + m11 * fy + m12 * fz
            cvz = m20 * fx + m21 * fy + m22 * fz
            if -nx * cvx - ny * cvy + nz * (self.dist - cvz) <= 0:
                return  # back face

        lx, ly, lz = LIGHT
        hx, hy, hz = HALF
        lam = nx * lx + ny * ly + nz * lz
        k = (AMBIENT + DIFFUSE * (lam if lam > 0 else 0)) * dim
        sp = nx * hx + ny * hy + nz * hz
        spec = SPECULAR * 255 * (sp ** 36 if sp > 0 else 0) * dim
        plastic_rgb = tuple(ch * k + spec * 0.5 for ch in PLASTIC_RGB)
        plastic = pack(plastic_rgb)
        if letter is not None:
            sticker_rgb = tuple(ch * k + spec for ch in STICKER_RGB[letter])
            palette = [pack(lerp_rgb(plastic_rgb, sticker_rgb, i / AA_LEVELS))
                       for i in range(AA_LEVELS + 1)]
        else:
            palette = None

        f, cx, cy, dist = self._focal, self.w * 0.5, self.h * 0.5, self.dist
        pts = []
        for ox_, oy_, oz_ in FACE_CORNERS[n]:
            wx, wy, wz = p[0] + ox_, p[1] + oy_, p[2] + oz_
            vx = m00 * wx + m01 * wy + m02 * wz
            vy = m10 * wx + m11 * wy + m12 * wz
            vz = m20 * wx + m21 * wy + m22 * wz
            if post:
                dx, dy, dz = vx - c0, vy - c1, vz - c2
                vx = (b00 * dx + b01 * dy + b02 * dz) * S + ox
                vy = (b10 * dx + b11 * dy + b12 * dz) * S + oy
                vz = (b20 * dx + b21 * dy + b22 * dz) * S
            iz = 1.0 / (dist - vz)
            pts.append((cx + vx * f * iz, cy - vy * f * iz, iz))

        color, depth, pick = self._buf
        a, b, c, d = pts
        self._tri(color, depth, pick, a, b, c, 0, 0, 1, 0, 1, 1, palette, plastic, pid)
        self._tri(color, depth, pick, a, c, d, 0, 0, 1, 1, 0, 1, palette, plastic, pid)

    def _edge_peeks(self, cube: Cube, V: tuple, anim, VA) -> None:
        """Outline the silhouette with the hidden stickers that sit just behind it.

        A cubie edge is on the silhouette when one of its two stickers faces us
        and the other faces away. Each such edge gets a flat band of constant
        screen width, just outside the outline, in the hidden sticker's colour."""
        W, H = self.w, self.h
        f, cx, cy, dist = self._focal, W * 0.5, H * 0.5, self.dist
        width = max(2.0, min(5.0, 0.03 * min(W, H)))  # band thickness, pixels
        gap = 0.7                                     # clear of the cube's own edge

        def proj(M, q):
            vx = M[0][0] * q[0] + M[0][1] * q[1] + M[0][2] * q[2]
            vy = M[1][0] * q[0] + M[1][1] * q[1] + M[1][2] * q[2]
            vz = M[2][0] * q[0] + M[2][1] * q[1] + M[2][2] * q[2]
            iz = 1.0 / (dist - vz)
            return cx + vx * f * iz, cy - vy * f * iz, iz

        def faces_us(M, p, n):
            fx, fy, fz = p[0] + 0.5 * n[0], p[1] + 0.5 * n[1], p[2] + 0.5 * n[2]
            nx = M[0][0] * n[0] + M[0][1] * n[1] + M[0][2] * n[2]
            ny = M[1][0] * n[0] + M[1][1] * n[1] + M[1][2] * n[2]
            nz = M[2][0] * n[0] + M[2][1] * n[1] + M[2][2] * n[2]
            vx = M[0][0] * fx + M[0][1] * fy + M[0][2] * fz
            vy = M[1][0] * fx + M[1][1] * fy + M[1][2] * fz
            vz = M[2][0] * fx + M[2][1] * fy + M[2][2] * fz
            return -nx * vx - ny * vy + nz * (dist - vz) > 0

        for idx, c in enumerate(cube.cubies):
            if len(c.stickers) < 2:
                continue
            p = c.pos
            M = VA if anim and p[anim[0]] in anim[1] else V
            seen = {n: faces_us(M, p, n) for n in c.stickers}
            for front, shown in seen.items():
                if not shown:
                    continue
                for back, letter in c.stickers.items():
                    if seen[back] or back == front:
                        continue
                    # the shared edge runs along the third axis
                    t = tuple(1 if not (front[i] or back[i]) else 0 for i in range(3))
                    e = tuple(p[i] + 0.5 * front[i] + 0.5 * back[i] for i in range(3))
                    trim = 0.5 - (0.5 - STICKER_HALF) * 1.2  # gaps like the sticker borders
                    x0, y0, w0 = proj(M, tuple(e[i] - trim * t[i] for i in range(3)))
                    x1, y1, w1 = proj(M, tuple(e[i] + trim * t[i] for i in range(3)))
                    sx, sy, _ = proj(M, tuple(p[i] + 0.5 * front[i] for i in range(3)))
                    ex, ey = x1 - x0, y1 - y0
                    l = math.hypot(ex, ey)
                    if l < 0.3:
                        continue
                    ox, oy = -ey / l, ex / l
                    if ox * (x0 - sx) + oy * (y0 - sy) < 0:  # point away from the face
                        ox, oy = -ox, -oy
                    k = (AMBIENT + DIFFUSE) * 0.82
                    col = pack(tuple(ch * k for ch in STICKER_RGB[letter]))
                    pid = idx * 8 + NORMAL_INDEX[back] + 1
                    self._band(x0, y0, x1, y1, ox, oy, gap, width, col, pid, min(w0, w1) * 0.995)

    def _band(self, x0, y0, x1, y1, ox, oy, gap, width, col, pid, z) -> None:
        """An anti-aliased pill along (x0,y0)-(x1,y1), offset outward along (ox,oy),
        blended over whatever is behind it (but never over the cube itself)."""
        color, depth, pick = self._buf
        W, H = self.w, self.h
        ex, ey = x1 - x0, y1 - y0
        length = math.hypot(ex, ey)
        ux, uy = ex / length, ey / length
        hl, hw = length / 2, width / 2
        mx = (x0 + x1) / 2 + ox * (gap + hw)
        my = (y0 + y1) / 2 + oy * (gap + hw)
        rad = min(hl, hw) * 0.9
        cl, cw = hl - rad, hw - rad
        reach = hl + hw + 1
        cr, cg, cb = col >> 16, (col >> 8) & 255, col & 255
        aa = self.antialias
        for py in range(max(0, int(my - reach)), min(H, int(my + reach) + 1)):
            dy = py + 0.5 - my
            row = py * W
            for px in range(max(0, int(mx - reach)), min(W, int(mx + reach) + 1)):
                dx = px + 0.5 - mx
                qx = abs(dx * ux + dy * uy) - cl
                qy = abs(dx * ox + dy * oy) - cw
                if qx > 0 and qy > 0:
                    sdf = math.sqrt(qx * qx + qy * qy) - rad
                else:
                    sdf = (qx if qx > qy else qy) - rad
                a = 0.5 - sdf if aa else (1.0 if sdf <= 0 else 0.0)
                if a <= 0:
                    continue
                i = row + px
                if depth[i] >= z:
                    continue  # the cube is in front here
                if a >= 1:
                    color[i] = col
                else:
                    o = color[i]
                    r_, g_, b_ = o >> 16, (o >> 8) & 255, o & 255
                    color[i] = ((int(r_ + (cr - r_) * a) << 16) | (int(g_ + (cg - g_) * a) << 8)
                                | int(b_ + (cb - b_) * a))
                if a > 0.5:
                    pick[i] = pid

    def _tri(self, color, depth, pick, p0, p1, p2,
             u0, v0, u1, v1, u2, v2, palette, plastic, pid) -> None:
        W, H = self.w, self.h
        x0, y0, w0 = p0
        x1, y1, w1 = p1
        x2, y2, w2 = p2
        dx1, dy1, dx2, dy2 = x1 - x0, y1 - y0, x2 - x0, y2 - y0
        det = dx1 * dy2 - dx2 * dy1
        if -1e-9 < det < 1e-9:
            return
        inv = 1.0 / det
        # screen-space gradients of each attribute (1/z is affine in screen space)
        dudx = ((u1 - u0) * dy2 - (u2 - u0) * dy1) * inv
        dudy = ((u2 - u0) * dx1 - (u1 - u0) * dx2) * inv
        dvdx = ((v1 - v0) * dy2 - (v2 - v0) * dy1) * inv
        dvdy = ((v2 - v0) * dx1 - (v1 - v0) * dx2) * inv
        dwdx = ((w1 - w0) * dy2 - (w2 - w0) * dy1) * inv
        dwdy = ((w2 - w0) * dx1 - (w1 - w0) * dx2) * inv
        # pixels per uv unit, for anti-aliasing sticker edges
        px_uv = max(math.hypot(dudx, dvdx), math.hypot(dudy, dvdy), 1e-6)
        aa = 1.0 / px_uv if self.antialias else 1e9
        core, rad = STICKER_CORE, STICKER_RADIUS
        levels = AA_LEVELS

        ymin = max(0, math.ceil(min(y0, y1, y2) - 0.5))
        ymax = min(H - 1, math.floor(max(y0, y1, y2) - 0.5))
        edges = ((x0, y0, x1, y1), (x1, y1, x2, y2), (x2, y2, x0, y0))
        for py in range(ymin, ymax + 1):
            y = py + 0.5
            xl, xr = 1e9, -1e9
            for ax, ay, bx, by in edges:
                if (ay <= y <= by) or (by <= y <= ay):
                    if ay == by:
                        xa, xb = (ax, bx) if ax < bx else (bx, ax)
                    else:
                        xa = xb = ax + (y - ay) * (bx - ax) / (by - ay)
                    if xa < xl:
                        xl = xa
                    if xb > xr:
                        xr = xb
            if xl > xr:
                continue
            px0 = max(0, math.ceil(xl - 0.5))
            px1 = min(W - 1, math.floor(xr - 0.5))
            if px0 > px1:
                continue
            ox, oy = px0 + 0.5 - x0, y - y0
            u = u0 + dudx * ox + dudy * oy
            v = v0 + dvdx * ox + dvdy * oy
            w = w0 + dwdx * ox + dwdy * oy
            base = py * W
            for i in range(base + px0, base + px1 + 1):
                if w > depth[i]:
                    depth[i] = w
                    pick[i] = pid
                    if palette is None:
                        color[i] = plastic
                    else:
                        # signed distance to the rounded sticker rectangle
                        qx = (u - 0.5 if u > 0.5 else 0.5 - u) - core
                        qy = (v - 0.5 if v > 0.5 else 0.5 - v) - core
                        if qx > 0 and qy > 0:
                            dist = math.sqrt(qx * qx + qy * qy) - rad
                        else:
                            dist = (qx if qx > qy else qy) - rad
                        cov = 0.5 - dist * aa
                        if cov >= 1:
                            color[i] = palette[levels]
                        elif cov <= 0:
                            color[i] = plastic
                        else:
                            color[i] = palette[int(cov * levels + 0.5)]
                u += dudx
                v += dvdx
                w += dwdx

    def pick_at(self, x: int, y: int) -> int:
        if 0 <= x < self.w and 0 <= y < self.h and self.pick:
            return self.pick[y * self.w + x]
        return 0

    # ── output ─────────────────────────────────────────────────────────────
    def ansi_rows(self) -> list[str]:
        W, col, cache = self.w, self.color, self._esc
        if len(cache) > 60000:
            cache.clear()
        rows = []
        for r in range(self.h // 2):
            top = 2 * r * W
            bot = top + W
            parts = []
            prev = -1
            for x in range(W):
                t = col[top + x]
                b = col[bot + x]
                key = (t << 24) | b
                if key == prev:
                    parts.append("▀")
                    continue
                prev = key
                e = cache.get(key)
                if e is None:
                    e = cache[key] = (f"\x1b[38;2;{t >> 16};{(t >> 8) & 255};{t & 255};"
                                      f"48;2;{b >> 16};{(b >> 8) & 255};{b & 255}m▀")
                parts.append(e)
            rows.append("".join(parts))
        return rows


# ═════════════════════════════════════════════════════════════════════════════
#  Text UI helpers
# ═════════════════════════════════════════════════════════════════════════════

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
def panel_width() -> int:
    """Wide enough for the flat net: four faces across, 2 columns per sticker."""
    return max(34, 4 * SIZE * (2 if SIZE <= 4 else 1) + 3 + 6)
PANEL_BG = (17, 18, 25)
INK = (205, 208, 220)
DIM = (105, 110, 132)
ACCENT = (120, 170, 255)
GOOD = (90, 220, 130)
WARN = (255, 190, 80)


def fg(rgb) -> str:
    return f"\x1b[38;2;{int(rgb[0])};{int(rgb[1])};{int(rgb[2])}m"


def bg(rgb) -> str:
    return f"\x1b[48;2;{int(rgb[0])};{int(rgb[1])};{int(rgb[2])}m"


BOLD, NOBOLD = "\x1b[1m", "\x1b[22m"


def vis_len(s: str) -> int:
    return len(ANSI_RE.sub("", s))


def fit(s: str, width: int) -> str:
    n = vis_len(s)
    if n <= width:
        return s + " " * (width - n)
    plain = ANSI_RE.sub("", s)
    return plain[: width - 1] + "…"


BIG_DIGITS = {
    "0": ("█▀█", "█ █", "▀▀▀"), "1": ("▀█ ", " █ ", "▀▀▀"),
    "2": ("▀▀█", "█▀▀", "▀▀▀"), "3": ("▀▀█", " ▀█", "▀▀▀"),
    "4": ("█ █", "▀▀█", "  ▀"), "5": ("█▀▀", "▀▀█", "▀▀▀"),
    "6": ("█▀▀", "█▀█", "▀▀▀"), "7": ("▀▀█", "  █", "  ▀"),
    "8": ("█▀█", "█▀█", "▀▀▀"), "9": ("█▀█", "▀▀█", "▀▀▀"),
    ":": ("▄", "▄", " "), ".": (" ", " ", "▀"),
}


def big_text(s: str) -> list[str]:
    return [" ".join(BIG_DIGITS[ch][r] for ch in s) for r in range(3)]


def fmt_time(t: float | None) -> str:
    if t is None:
        return "—"
    m, s = divmod(t, 60)
    return f"{int(m)}:{s:05.2f}"


HELP_LINES = [
    ("TURN", "r u f l d b  (as seen)"),
    ("", "shift = counter-clockwise"),
    ("SLICE", "m e s  (all inner layers)"),
    ("LAYER", "2 r = 2R   w r = Rw"),
    ("ROTATE", "x y z  (whole cube)"),
    ("", ""),
    ("MOUSE", "drag a sticker to turn"),
    ("", "drag background to orbit"),
    ("", "wheel to zoom"),
    ("VIEW", "arrows orbit  0 reset"),
    ("", "+ - zoom"),
    ("", "g snap  p peeks  a aa"),
    ("", ""),
    ("CUBE", "space  scramble"),
    ("", "enter  type moves"),
    ("", "⌫ ^Z  undo    ^Y redo"),
    ("", "^N     reset cube"),
    ("", "[ ]    turn speed"),
    ("", "tab    hide panel"),
    ("", "?      help   q quit"),
]


# ═════════════════════════════════════════════════════════════════════════════
#  Application
# ═════════════════════════════════════════════════════════════════════════════

MOUSE_RE = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
CSI_RE = re.compile(r"\x1b(?:\[[0-9;]*[A-Za-z~]|O[A-Za-z])")
PARTIAL_RE = re.compile(r"\x1b(?:\[[<0-9;]*|O)?$")
ARROWS = {"A": "up", "B": "down", "C": "right", "D": "left"}
ARROW_STEPS = {"left": (1, -1), "right": (1, 1), "up": (0, -1), "down": (0, 1)}  # screen axis, sign


class Job:
    __slots__ = ("move", "kind")

    def __init__(self, move: Move, kind: str):
        self.move, self.kind = move, kind  # kind: user | scramble


def ease_out_back(t: float, s: float = 1.0) -> float:
    t -= 1
    return 1 + (s + 1) * t * t * t + s * t * t


def smoothstep(t: float) -> float:
    return t * t * (3 - 2 * t)


class App:
    def __init__(self):
        self.cube = Cube()
        self.cam = Camera()
        self.ren = Renderer()
        self.queue: deque[Job] = deque()
        self.cur: list | None = None       # [job, t0, duration]
        self.chain_t: float | None = None  # start time for the next queued job
        self.history: list[Move] = []
        self.redo: list[Move] = []
        self.state = "free"                # free | scrambling | ready | running | solved
        self.t_start: float | None = None
        self.t_end: float | None = None
        self.moves = 0
        self.best: float | None = None
        self.solves = 0
        self.speed = 1.0
        self.show_help = False
        self.show_panel = True
        self.snap = False                  # snap the view to 65/35 angles
        self.prefix = ""                   # pending layer prefix: digits and/or "w"
        self.peeks = None                  # None | "edges" (thick stickers) | "faces"
        self.prompt: str | None = None
        self.msg, self.msg_until = "", 0.0
        self.particles: list[list] = []
        self.drag: dict | None = None
        self.view_rows: list[str] = []
        self.view_dirty = True
        self.term = (0, 0)
        self.running = True
        self.inbuf = ""
        self.last_panel_draw = 0.0

    # ── messages / timing ──────────────────────────────────────────────────
    def flash(self, text: str, secs: float = 3.0) -> None:
        self.msg, self.msg_until = text, time.monotonic() + secs

    def elapsed(self) -> float | None:
        if self.state == "running":
            return time.monotonic() - self.t_start
        if self.state == "solved":
            return self.t_end - self.t_start
        return None

    @property
    def busy(self) -> bool:
        return self.cur is not None or bool(self.queue)

    # ── move queue ─────────────────────────────────────────────────────────
    def frame(self) -> list:
        """Cube axes currently pointing right/up/front (where the camera is heading)."""
        return view_frame(self.cam.matrix(target=True))

    def play(self, moves: list[Move]) -> None:
        """Play moves given relative to the view: R is whatever face is on the right."""
        frame = self.frame()
        for m in moves:
            world = remap(m, frame)
            world.view = m
            self.turn(world)

    def turn(self, move: Move, record: bool = True) -> None:
        if self.state == "scrambling":
            self.flash("Hang on, still scrambling…", 1.5)
            return
        if record:
            self.history.append(move)
            self.redo.clear()
        self.queue.append(Job(move, "user"))
        if move.is_rotation:
            return
        if self.state == "ready":
            self.state, self.t_start, self.moves = "running", time.monotonic(), 0
            self.flash("Timer running. Go!", 1.5)
        elif self.state == "solved":
            self.state = "free"
        if self.state == "running":
            self.moves += 1

    def undo(self) -> None:
        if self.state == "scrambling":
            return
        if not self.history:
            self.flash("Nothing to undo", 1.5)
            return
        m = self.history.pop()
        self.redo.append(m)
        self.turn(m.inverse(), record=False)

    def redo_move(self) -> None:
        if not self.redo or self.state == "scrambling":
            self.flash("Nothing to redo", 1.5)
            return
        m = self.redo.pop()
        self.history.append(m)
        self.turn(m, record=False)

    def scramble(self) -> None:
        if self.state == "scrambling":
            return
        moves = random_scramble()
        self.history.clear()
        self.redo.clear()
        self.state, self.moves, self.t_start, self.t_end = "scrambling", 0, None, None
        self.queue.extend(Job(m, "scramble") for m in moves)
        self.last_scramble = " ".join(map(str, moves))
        self.flash("Scramble: " + self.last_scramble, 6)

    def reset_cube(self) -> None:
        self.queue.clear()
        self.cur = None
        self.cube.reset()
        self.history.clear()
        self.redo.clear()
        self.state, self.moves, self.t_start, self.t_end = "free", 0, None, None
        self.view_dirty = True
        self.flash("Cube reset", 1.5)

    def step_anim(self, now: float) -> None:
        while True:
            if self.cur is None:
                if not self.queue:
                    self.chain_t = None
                    return
                job = self.queue.popleft()
                base = (0.07 if job.kind == "scramble" else 0.2) / self.speed
                if abs(job.move.turns) == 2:
                    base *= 1.35
                dur = max(0.03, base / (1 + 0.45 * len(self.queue)))  # catch up on bursts
                self.cur = [job, self.chain_t if self.chain_t is not None else now, dur]
            job, t0, dur = self.cur
            if now - t0 < dur:
                return
            self.cur = None
            self.chain_t = t0 + dur if self.queue else None
            self.commit(job)

    def commit(self, job: Job) -> None:
        self.cube.apply(job.move)
        self.view_dirty = True
        if job.kind == "scramble":
            if not any(j.kind == "scramble" for j in self.queue):
                self.state = "ready"
                self.flash("Scrambled. The timer starts on your first turn.", 4)
            return
        if not self.cube.is_solved():
            return
        if self.state == "running":
            self.state, self.t_end = "solved", time.monotonic()
            t = self.t_end - self.t_start
            self.solves += 1
            record = self.best is None or t < self.best
            if record:
                self.best = t
            self.flash(f"Solved in {fmt_time(t)} with {self.moves} moves"
                       + ("  ★ new best!" if record else ""), 8)
            self.celebrate()
        elif self.state == "free" and self.history and not job.move.is_rotation:
            self.flash("Solved ✓", 2)

    def current_anim(self, now: float):
        if self.cur is None:
            return None
        job, t0, dur = self.cur
        t = max(0.0, min(1.0, (now - t0) / dur))
        e = smoothstep(t) if job.kind == "scramble" else ease_out_back(t, 0.9)
        return job.move.axis, job.move.layers, job.move.quarters * (math.pi / 2) * e

    # ── celebration ────────────────────────────────────────────────────────
    def celebrate(self) -> None:
        self.cam.spin += 360
        W, H = self.ren.w, self.ren.h
        colors = [pack(c) for c in STICKER_RGB.values()]
        for _ in range(220):
            self.particles.append([
                W / 2 + random.uniform(-0.25, 0.25) * W,
                H * random.uniform(0.0, 0.2),
                random.uniform(-0.35, 0.35) * W,           # vx (px/s)
                random.uniform(-0.55, -0.05) * H,          # vy
                random.choice(colors),
                random.uniform(2.0, 3.4),                  # life
                random.uniform(0, 6.28),                   # sparkle phase
            ])

    def step_particles(self, dt: float) -> None:
        if not self.particles:
            return
        g = self.ren.h * 0.9
        alive = []
        for p in self.particles:
            p[0] += p[2] * dt
            p[1] += p[3] * dt
            p[3] += g * dt
            p[2] *= math.exp(-0.8 * dt)
            p[5] -= dt
            p[6] += dt * 14
            if p[5] > 0 and p[1] < self.ren.h:
                alive.append(p)
        self.particles = alive
        self.view_dirty = True

    def particle_pixels(self):
        out = []
        for x, y, _, _, c, life, ph in self.particles:
            k = 0.55 + 0.45 * math.sin(ph)
            if life < 0.6:
                k *= life / 0.6
            r, g_, b = c >> 16, (c >> 8) & 255, c & 255
            out.append((x, y, 0, 0, pack((r * k + 40 * k, g_ * k + 40 * k, b * k + 40 * k))))
        return out

    # ── mouse ──────────────────────────────────────────────────────────────
    def on_mouse(self, b: int, cx: int, cy: int, press: bool) -> None:
        px, py = cx - 1, (cy - 1) * 2
        if b & 64:  # wheel
            self.cam.t_zoom = max(0.45, min(2.2, self.cam.t_zoom * (0.9 if b & 1 else 1.1)))
            return
        motion = bool(b & 32)
        now = time.monotonic()
        if press and not motion:
            pid = self.ren.pick_at(px, py) or self.ren.pick_at(px, py + 1)
            target = None
            if pid and not self.busy:
                cubie = self.cube.cubies[(pid - 1) // 8]
                normal = NORMALS[(pid - 1) % 8]
                if normal in cubie.stickers:
                    target = (cubie.pos, normal)
            self.drag = {"start": (px, py), "last": (px, py), "t": now,
                         "target": target, "done": False, "vel": (0.0, 0.0)}
            self.cam.v_yaw = self.cam.v_pitch = 0.0
        elif press and motion and self.drag:
            d = self.drag
            if d["target"]:
                if not d["done"]:
                    dx, dy = px - d["start"][0], py - d["start"][1]
                    if math.hypot(dx, dy) >= 3:
                        d["done"] = True
                        self.turn(self.drag_move(*d["target"], dx, dy))
            else:
                dx, dy = px - d["last"][0], py - d["last"][1]
                k = 180 / max(40, min(self.ren.w, self.ren.h))  # degrees per pixel
                self.cam.nudge(dx * k, dy * k, instant=True)
                dt = max(1e-3, now - d["t"])
                vy, vp = dx * k / dt, dy * k / dt
                ox, oy = d["vel"]
                d["vel"] = (ox * 0.4 + vy * 0.6, oy * 0.4 + vp * 0.6)
                self.view_dirty = True
            d["last"], d["t"] = (px, py), now
        elif not press:
            d = self.drag
            flick = d and not d["target"] and now - d["t"] < 0.08
            vy, vp = d["vel"] if flick else (0.0, 0.0)
            if self.snap and d and not d["target"]:
                self.cam.nudge(vy * 0.15, vp * 0.15)  # carry the flick a little, then settle
                self.cam.snap()
            elif flick:
                self.cam.v_yaw = max(-900, min(900, vy))
                self.cam.v_pitch = max(-900, min(900, vp))
            self.drag = None

    def drag_move(self, pos: tuple, n: tuple, dx: float, dy: float) -> Move:
        """Pick the layer turn whose motion at the grabbed sticker best matches the drag."""
        s = tuple(pos[i] + 0.5 * n[i] for i in range(3))
        p0 = self.ren.project(s)
        dl = math.hypot(dx, dy)
        best = None
        for axis in range(3):
            if n[axis]:
                continue
            a = tuple(1 if i == axis else 0 for i in range(3))
            vel = (a[1] * s[2] - a[2] * s[1], a[2] * s[0] - a[0] * s[2], a[0] * s[1] - a[1] * s[0])
            p1 = self.ren.project(tuple(s[i] + 0.15 * vel[i] for i in range(3)))
            sx, sy = p1[0] - p0[0], p1[1] - p0[1]
            sl = math.hypot(sx, sy) or 1e-9
            score = (sx * dx + sy * dy) / (sl * dl)
            if best is None or abs(score) > abs(best[0]):
                best = (score, axis)
        score, axis = best
        move = move_for(axis, pos[axis], 1 if score > 0 else -1)
        move.view = remap(move, self.frame(), to_world=False)
        return move

    # ── keyboard ───────────────────────────────────────────────────────────
    def on_key(self, k: str) -> None:
        if self.prompt is not None:
            return self.on_prompt_key(k)
        if len(k) == 1 and k in "23456789w":
            # layer prefix: "2" then r = 2R (2nd layer), "w" then r = Rw, "3w" r = 3Rw
            self.prefix += k
            self.flash(f"{self.prefix} … now a face key", 2)
            return
        prefix, self.prefix = self.prefix, ""
        if k in ("q", "\x03"):
            self.running = False
        elif k == "esc":
            if self.show_help:
                self.show_help = False
        elif k.lower() in "urfdlbmes" and len(k) == 1:
            name = k.upper()
            if prefix:
                digits = "".join(ch for ch in prefix if ch.isdigit())[-1:]
                wide = "w" in prefix
                if wide and digits == "2":
                    digits = ""
                name = f"{digits}{name}{'w' if wide else ''}"
            if name not in MOVE_DEFS:
                self.flash(f"{name} isn't a move on a {SIZE}×{SIZE}", 2)
                return
            self.play([Move(name, 1 if k.islower() else -1)])
        elif k in "xyzXYZ" and len(k) == 1:
            self.play([Move(k.lower(), 1 if k.islower() else -1)])
        elif k == "g":
            self.snap = not self.snap
            if self.snap:
                self.cam.snap()
            self.flash("Snap view " + ("on: arrows step between views" if self.snap else "off"), 2.5)
        elif k == "p":
            self.peeks = PEEK_MODES[(PEEK_MODES.index(self.peeks) + 1) % len(PEEK_MODES)]
            self.flash({None: "Peeks off",
                        "edges": "Edge peeks: the outline shows the hidden stickers behind each edge",
                        "faces": "Face peeks: hidden faces float beside the cube, X-ray style",
                        }[self.peeks], 3)
        elif k == "a":
            self.ren.antialias = not self.ren.antialias
            self.view_dirty = True
            self.flash("Anti-aliasing " + ("on" if self.ren.antialias else "off: crisp pixels"), 2)
        elif k == " ":
            self.scramble()
        elif k in ("\r", "\n"):
            self.prompt = ""
        elif k in ("\x7f", "\x08", "\x1a"):
            self.undo()
        elif k == "\x19":
            self.redo_move()
        elif k == "\x0e":
            self.reset_cube()
        elif k in ("?", "h"):
            self.show_help = not self.show_help
        elif k == "\t":
            self.show_panel = not self.show_panel
            self.term = (0, 0)  # force relayout
        elif k == "0":
            self.cam.reset()
            if self.snap:
                self.cam.snap()
        elif k in ("+", "="):
            self.cam.t_zoom = min(2.2, self.cam.t_zoom * 1.12)
        elif k in ("-", "_"):
            self.cam.t_zoom = max(0.45, self.cam.t_zoom / 1.12)
        elif k == "[":
            self.speed = max(0.25, self.speed / 1.25)
            self.flash(f"Turn speed ×{self.speed:.2f}", 1.5)
        elif k == "]":
            self.speed = min(4.0, self.speed * 1.25)
            self.flash(f"Turn speed ×{self.speed:.2f}", 1.5)
        elif k in ARROW_STEPS:
            axis, sign = ARROW_STEPS[k]
            if self.snap:
                self.cam.step(axis, sign)
            else:
                deg = 20 * sign
                self.cam.nudge(deg if axis == 1 else 0, deg if axis == 0 else 0)

    def on_prompt_key(self, k: str) -> None:
        if k == "esc" or k == "\x03":
            self.prompt = None
        elif k in ("\r", "\n"):
            text, self.prompt = self.prompt, None
            try:
                moves = parse_moves(text)
            except ValueError as e:
                self.flash(f"Couldn't parse: {e}", 4)
                return
            self.play(moves)
        elif k in ("\x7f", "\x08"):
            self.prompt = self.prompt[:-1]
        elif len(k) == 1 and k.isprintable():
            self.prompt += k

    def feed(self, data: str) -> None:
        s = self.inbuf + data
        self.inbuf = ""
        i = 0
        while i < len(s):
            ch = s[i]
            if ch != "\x1b":
                self.on_key(ch)
                i += 1
                continue
            m = MOUSE_RE.match(s, i)
            if m:
                self.on_mouse(int(m[1]), int(m[2]), int(m[3]), m[4] == "M")
                i = m.end()
                continue
            m = CSI_RE.match(s, i)
            if m:
                arrow = ARROWS.get(m.group()[-1])
                if arrow:
                    self.on_key(arrow)
                i = m.end()
                continue
            if i + 1 < len(s) and PARTIAL_RE.match(s, i) and s[i + 1] in "[O":
                self.inbuf = s[i:]  # sequence split across reads
                return
            self.on_key("esc")
            i += 1

    # ── drawing ────────────────────────────────────────────────────────────
    def layout(self) -> tuple[int, int, int]:
        cols, rows = shutil.get_terminal_size((100, 34))
        panel = panel_width() if self.show_panel and cols >= 70 and rows >= 12 else 0
        return cols, rows, panel

    def panel_lines(self, height: int) -> list[str]:
        L: list[str] = []
        add = L.append
        title = "".join(fg(STICKER_RGB[f]) + "■" for f in "RLUDFB")
        add("")
        add(f"  {title}  {BOLD}{fg(INK)}TERMINAL CUBE {SIZE}×{SIZE}{NOBOLD}")
        add(f"  {fg((45, 48, 64))}{'─' * (panel_width() - 4)}")

        t = self.elapsed()
        tcol = {"running": INK, "solved": GOOD}.get(self.state, (70, 74, 92))
        for line in big_text(fmt_time(t if t is not None else 0.0)):
            add(f"  {fg(tcol)}{line}")
        add("")

        tps = f"{self.moves / t:.2f}" if t and t > 0.5 and self.moves else "—"
        add(f"  {fg(DIM)}moves {fg(INK)}{self.moves:<5}{fg(DIM)}  tps {fg(INK)}{tps:<6}")
        add(f"  {fg(DIM)}best  {fg(INK)}{fmt_time(self.best):<8}{fg(DIM)}solves {fg(INK)}{self.solves}")
        add("")
        dot, label = {
            "free": (DIM, "free play · space to scramble"),
            "scrambling": (WARN, "scrambling…"),
            "ready": (ACCENT, "ready · first turn starts timer"),
            "running": (GOOD, "solving…"),
            "solved": (GOOD, "solved!"),
        }[self.state]
        add(f"  {fg(dot)}●{fg(INK)} {label}")
        add("")
        (rk, rs), (uk, us), (fk, fs) = self.frame()

        def swatch(k, s):
            n = tuple(s if i == k else 0 for i in range(3))
            letters = [c.stickers[n] for c in self.cube.cubies if n in c.stickers]
            return fg(STICKER_RGB[max(set(letters), key=letters.count)]) + "██"
        add(f"  {fg(DIM)}front {swatch(fk, fs)}  {fg(DIM)}top {swatch(uk, us)}"
            f"  {fg(DIM)}right {swatch(rk, rs)}")
        on = lambda b: f"{fg(GOOD)}on " if b else f"{fg(DIM)}off"
        peek = f"{fg(GOOD)}{self.peeks}" if self.peeks else f"{fg(DIM)}off"
        add(f"  {fg(DIM)}g {fg(INK)}snap {on(self.snap)}  {fg(DIM)}p {fg(INK)}peek {peek}"
            f"  {fg(DIM)}a {fg(INK)}aa {on(self.ren.antialias)}")
        add("")

        if self.show_help:
            for head, text in HELP_LINES:
                add(f"  {fg(ACCENT)}{BOLD}{head:<7}{NOBOLD}{fg(INK)}{text}")
        else:
            net = self.cube.net()
            layout = (("", "U", "", ""), ("L", "F", "R", "B"), ("", "D", "", ""))
            cell = "██" if SIZE <= 4 else "█"
            for band in layout:
                for row in range(SIZE):
                    cells = []
                    for face in band:
                        if face:
                            cells.append("".join(fg(STICKER_RGB[net[face][row][c]]) + cell
                                                 for c in range(SIZE)))
                        else:
                            cells.append(" " * (len(cell) * SIZE))
                    add("   " + " ".join(cells).rstrip())
            add("")
            add(f"  {fg(DIM)}history")
            hist = " ".join(map(str, self.history)) or "—"
            width = panel_width() - 4
            wrapped = []
            line = ""
            for tok in hist.split():
                if len(line) + len(tok) + 1 > width:
                    wrapped.append(line)
                    line = tok
                else:
                    line = f"{line} {tok}".strip()
            wrapped.append(line)
            room = max(1, height - len(L) - 2)
            for line in wrapped[-min(4, room):]:
                add(f"  {fg(INK)}{line}")

        while len(L) < height - 1:
            add("")
        del L[height - 1:]
        add(f"  {fg(DIM)}? help   space scramble   q quit")
        pb = bg(PANEL_BG)
        return [pb + fit(line, panel_width()) + "\x1b[0m" for line in L]

    def status_line(self, cols: int) -> str:
        sb = bg((12, 12, 17))
        if self.prompt is not None:
            left = (f" {fg(ACCENT)}{BOLD}moves ›{NOBOLD} {fg(INK)}{self.prompt}"
                    f"{fg(ACCENT)}▏{fg(DIM)}   enter to run · esc to cancel")
            return sb + fit(left, cols) + "\x1b[0m"
        now = time.monotonic()
        left = f" {fg(INK)}{self.msg}" if now < self.msg_until else ""
        if not self.show_panel or cols < 70:
            t = self.elapsed()
            left = f" {fg(INK)}{fmt_time(t or 0.0)}  {fg(DIM)}{self.moves} moves  {left}"
        right = f"{fg(DIM)}drag stickers to turn · enter to type moves · ? help "
        space = cols - vis_len(left) - vis_len(right)
        line = left + " " * space + right if space >= 1 else left
        return sb + fit(line, cols) + "\x1b[0m"

    def draw(self, now: float) -> None:
        cols, rows, panel = self.layout()
        vw, vh = cols - panel, (rows - 1) * 2
        if (cols, rows, panel) != self.term:
            self.term = (cols, rows, panel)
            self.ren.w, self.ren.h = vw, vh
            self.view_dirty = True
            sys.stdout.write("\x1b[2J")
        if self.view_dirty:
            self.ren.render(self.cube, self.cam, self.current_anim(now), self.particle_pixels(),
                            peeks=self.peeks)
            self.view_rows = self.ren.ansi_rows()
            self.view_dirty = False
        side = self.panel_lines(rows - 1) if panel else []
        out = ["\x1b[?2026h"]
        for r in range(rows - 1):
            out.append(f"\x1b[{r + 1};1H")
            if r < len(self.view_rows):
                out.append(self.view_rows[r])
            out.append("\x1b[0m")
            if panel:
                out.append(side[r])
        out.append(f"\x1b[{rows};1H")
        out.append(self.status_line(cols))
        out.append("\x1b[?2026l")
        sys.stdout.write("".join(out))
        sys.stdout.flush()

    # ── main loop ──────────────────────────────────────────────────────────
    def run(self) -> None:
        import termios
        import tty

        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1002h\x1b[?1006h")
            self.flash("Welcome! Drag a sticker to turn it, or press space to scramble.", 6)
            last = time.monotonic()
            needs_draw = True
            while self.running:
                now = time.monotonic()
                dt = min(0.1, now - last)
                last = now

                was_anim = self.cur is not None
                self.step_anim(now)
                self.cam.update(dt, dragging=bool(self.drag and not self.drag["target"]))
                fit = PEEK_FIT[self.peeks]
                if abs(self.ren.fit - fit) > 1e-3:
                    self.ren.fit += (fit - self.ren.fit) * (1 - math.exp(-10 * dt))
                    self.view_dirty = True
                self.step_particles(dt)
                animating = self.cur is not None or was_anim or self.cam.moving or self.particles
                if animating:
                    self.view_dirty = True
                ticking = self.state == "running" or now < self.msg_until + 0.2
                if (self.view_dirty or needs_draw
                        or (ticking and now - self.last_panel_draw > 0.05)):
                    self.draw(now)
                    self.last_panel_draw = now
                    needs_draw = False

                spent = time.monotonic() - now
                if animating or self.busy:
                    timeout = max(0.0, 1 / 60 - spent)
                elif ticking:
                    timeout = 0.05
                else:
                    timeout = 0.5
                ready, _, _ = select.select([fd], [], [], timeout)
                if ready:
                    data = os.read(fd, 65536).decode("utf-8", "ignore")
                    if not data:
                        break
                    self.feed(data)
                    needs_draw = True
                if self.layout() != self.term:
                    needs_draw = True
        finally:
            sys.stdout.write("\x1b[?1006l\x1b[?1002l\x1b[?1000l\x1b[0m\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        if self.solves:
            print(f"{self.solves} solve(s), best {fmt_time(self.best)}. Thanks for cubing!")


# ═════════════════════════════════════════════════════════════════════════════
#  Entry points
# ═════════════════════════════════════════════════════════════════════════════


def snapshot(cols: int = 110, rows: int = 36) -> None:
    app = App()
    app.cube.apply_all(random_scramble(rng=random.Random(7)))
    app.ren.w, app.ren.h = cols - panel_width(), (rows - 1) * 2
    app.ren.render(app.cube, app.cam, (0, (OUTER,), -0.45))  # mid-way through an R
    side = app.panel_lines(rows - 1)
    for r, line in enumerate(app.ren.ansi_rows()):
        print(line + "\x1b[0m" + side[r])
    print(app.status_line(cols))


def selftest() -> None:
    size = SIZE
    configure(3)

    def fresh():
        return Cube()

    solved = fresh().signature()
    for name in MOVE_DEFS:
        c = fresh()
        c.apply_all([Move(name)] * 4)
        assert c.signature() == solved, f"{name}^4 != id"
        c.apply(Move(name))
        c.apply(Move(name).inverse())
        assert c.signature() == solved, f"{name} {name}' != id"
        c.apply(Move(name, 2))
        assert not c.is_solved() or name in "xyz", f"{name}2 left cube solved"

    c = fresh()
    c.apply_all(parse_moves("R U R' U'") * 6)
    assert c.is_solved(), "sexy move ×6"

    c = fresh()
    c.apply_all(parse_moves("x y z"))
    assert c.is_solved(), "rotations keep the cube solved"

    # x == R M' L'
    a, b = fresh(), fresh()
    a.apply(Move("x"))
    b.apply_all(parse_moves("R M' L'"))
    assert a.signature() == b.signature(), "x vs R M' L'"
    # r == Rw == R M'
    a, b = fresh(), fresh()
    a.apply_all(parse_moves("r"))
    b.apply_all(parse_moves("R M'"))
    assert a.signature() == b.signature(), "r vs R M'"

    # R moves the F face's right column up onto U: check with the net
    c = fresh()
    c.apply(Move("R"))
    net = c.net()
    assert [net["U"][r][2] for r in range(3)] == ["F"] * 3, "R should bring F to U"
    c = fresh()
    c.apply(Move("U"))
    assert net is not None and c.net()["F"][0] == ["R"] * 3, "U should bring R to F"

    # superflip has order 2
    c = fresh()
    sf = parse_moves("U R2 F B R B2 R U2 L B2 R U' D' R2 F R' L B2 U2 F2")
    c.apply_all(sf * 2)
    assert c.is_solved(), "superflip order"

    assert [str(m) for m in parse_moves("R U2 R' u M' x2 Fw'")] == \
        ["R", "U2", "R'", "Uw", "M'", "x2", "Fw'"]

    # dragging the front-right sticker upward from the default view is an R
    app = App()
    app.ren.w, app.ren.h = 80, 70
    app.ren.render(app.cube, app.cam)
    assert str(app.drag_move((1, 0, 1), (0, 0, 1), 0, -6)) == "R"
    assert str(app.drag_move((1, 0, 1), (0, 0, 1), 0, 6)) == "R'"
    assert str(app.drag_move((0, 1, 1), (0, 0, 1), 6, 0)) == "U'"
    assert str(app.drag_move((-1, 1, 1), (0, 1, 0), 0, 6)) == "L"
    assert str(app.drag_move((0, 0, 1), (0, 0, 1), 6, 0)) == "E"
    # relative controls: from the home view, keys are the standard faces
    app = App()
    app.play(parse_moves("R U' M x2 Rw"))
    assert [j.move.name for j in app.queue] == ["R", "U", "M", "x", "Rw"]
    # turn the cube a quarter to the right: the left face (L) is now in front
    app = App()
    app.cam.nudge(90, 0, instant=True)
    app.play(parse_moves("F R U M S' x"))
    assert [str(Move(j.move.name, j.move.turns)) for j in app.queue] == \
        ["L", "F", "U", "S'", "M'", "z"], [str(Move(j.move.name, j.move.turns)) for j in app.queue]
    assert str(app.queue[0].move) == "F", "history shows the move as the player saw it"
    assert str(app.queue[0].move.inverse()) == "F'"
    # upside down (spun 180° about the screen's x axis): R is still on the right
    app = App()
    app.cam.nudge(0, 180, instant=True)
    app.play(parse_moves("U R"))
    assert [j.move.name for j in app.queue] == ["D", "R"], [j.move.name for j in app.queue]
    # relative <-> world round-trips for every move in every snap view
    for q in SNAP_VIEWS.values():
        fr = view_frame(q_to_mat(q))
        for name in MOVE_DEFS:
            for t in (1, -1, 2):
                m = Move(name, t)
                back = remap(remap(m, fr), fr, to_world=False)
                assert (back.name, back.turns) == (m.name, m.turns), (name, t, fr)
                a, b = fresh(), fresh()
                a.apply(remap(m, fr))
                b.apply(remap(m.inverse(), fr))
                b.apply_all([remap(m, fr)] * 2)
                assert a.signature() == b.signature()
    # snap views: horizontally the front face takes ~65% of the width, the side ~35%
    for key, q in SNAP_VIEWS.items():
        if abs(key[2]) != SNAP_PITCH:
            continue  # the steep tilts look mostly at the top or bottom face
        V = q_to_mat(q)
        front = max(range(3), key=lambda k: abs(V[2][k]))
        side = max((k for k in range(3) if k != front), key=lambda k: abs(V[0][k]))
        share = abs(V[0][side]) / (abs(V[0][side]) + abs(V[0][front]) + 1e-9)
        assert abs(share - 0.65) < 0.01 or abs(share - 0.35) < 0.01, share

    # snap stepping: ↑ tips 45° to peek at the bottom, ↓ tips back; every press
    # is the same 45°; two make a clean quarter roll; any sequence retraces home
    cam = Camera()
    cam.step(0, -1)
    V = q_to_mat(cam.qt)
    assert -V[2][1] > 0.3 and V[2][2] > 0.5, "↑ should show D under F"
    cam.step(0, 1)
    assert q_angle(cam.qt, HOME) < 1e-6
    cam.step(0, -1)
    assert q_angle(cam.qt, SNAP_VIEWS[(nearest_snap(HOME)[0], -1, -SNAP_PITCH)]) < 1e-6, \
        "one ↑ is exactly the home view seen from below"
    cam.step(0, -1)
    assert q_to_mat(cam.qt)[2][1] < -0.7, "two ↑: mostly looking at the bottom (D)"
    for keys in ([(0, -1)] * 8, [(0, 1)] * 3, [(1, 1)] * 3, [(0, -1), (1, 1), (0, -1)],
                 [(0, 1), (0, 1), (0, -1)]):
        cam = Camera()
        prev = cam.qt
        for k in keys:
            cam.step(*k)
            if k[0] == 0:
                assert abs(q_angle(prev, cam.qt) - 45) < 1e-6, "every tip is 45°"
            prev = cam.qt
        for axis, sign in reversed(keys):
            cam.step(axis, -sign)
        assert q_angle(cam.qt, HOME) < 1e-6, keys

    # other sizes
    for n in (2, 4, 5):
        configure(n)
        c = fresh()
        assert len(c.cubies) == n ** 3 and c.is_solved()
        assert sum(len(x.stickers) for x in c.cubies) == 6 * n * n
        for name in MOVE_DEFS:
            c = fresh()
            c.apply_all([Move(name)] * 4)
            assert c.is_solved() and c.signature() == fresh().signature(), f"{n}: {name}^4"
            if name not in "xyz":
                c.apply(Move(name))
                assert not c.is_solved(), f"{n}: {name} did nothing"
        sc = random_scramble(rng=random.Random(n))
        c = fresh()
        c.apply_all(sc)
        assert not c.is_solved()
        c.apply_all(m.inverse() for m in reversed(sc))
        assert c.is_solved(), f"{n}: scramble + inverse"
        for q in SNAP_VIEWS.values():
            fr = view_frame(q_to_mat(q))
            for name in MOVE_DEFS:
                back = remap(remap(Move(name), fr), fr, to_world=False)
                assert (back.name, back.turns) == (name, 1), (n, name)
        net = fresh().net()
        assert all(len(g) == n and all(cell == f for row in g for cell in row) for f, g in net.items())
        app = App()
        app.ren.w, app.ren.h = 80, 70
        for peeks in PEEK_MODES:
            app.ren.render(app.cube, app.cam, (0, (OUTER,), 0.4), peeks=peeks)
        assert len(app.panel_lines(40)) == 40
    configure(4)
    assert [str(m) for m in parse_moves("R 2R r 3Rw' M x2 2L")] == ["R", "2R", "Rw", "3Rw'", "M", "x2", "2L"]
    try:
        parse_moves("3R")
        raise AssertionError("3R should be rejected on a 4x4 (it's 2L)")
    except ValueError:
        pass
    # x == R 2R' 2L' L' on a 4x4 (all layers following R)
    a, b = fresh(), fresh()
    a.apply(Move("x"))
    b.apply_all(parse_moves("R 2R 2L' L'"))
    assert a.signature() == b.signature(), "x on 4x4"
    # dragging an inner sticker up on the front face is 2R
    app = App()
    app.ren.w, app.ren.h = 80, 70
    app.ren.render(app.cube, app.cam)
    assert str(app.drag_move((0.5, -0.5, 1.5), (0, 0, 1), 0, -6)) == "2R"
    app.prefix = ""
    for key in ("2", "r", "w", "U"):
        app.on_key(key)
    assert [str(j.move) for j in app.queue] == ["2R", "Uw'"], [str(j.move) for j in app.queue]

    configure(size)
    print("all tests passed")


def main(default_size: int = 3) -> None:
    args = sys.argv[1:]
    size = default_size
    for i, a in enumerate(args):
        if a.startswith("--size"):
            val = a.split("=", 1)[1] if "=" in a else (args[i + 1] if i + 1 < len(args) else "")
            if not val.isdigit() or not 2 <= int(val) <= 9:
                sys.exit("--size takes a number from 2 to 9")
            size = int(val)
    configure(size)
    if "--selftest" in args:
        return selftest()
    if "--snapshot" in args:
        return snapshot()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("Run me in an interactive terminal (or use --snapshot / --selftest).")
    App().run()


if __name__ == "__main__":
    main()
