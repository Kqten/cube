#!/usr/bin/env python3
"""Terminal Rubik's Cube — chunky 3D view, silhouette peeks, face-tied tips."""

from __future__ import annotations

import math
import random
import re
import shutil
import sys
import termios
import tty
from dataclasses import dataclass

U, R, F, D, L, B = range(6)
FACE_NAMES = "URFDLB"

COLORS = {
    U: (245, 245, 245),
    R: (220, 50, 50),
    F: (50, 170, 70),
    D: (240, 210, 40),
    L: (255, 140, 30),
    B: (50, 100, 220),
}

FACE_NORMALS = {
    U: (0.0, 1.0, 0.0),
    D: (0.0, -1.0, 0.0),
    R: (1.0, 0.0, 0.0),
    L: (-1.0, 0.0, 0.0),
    F: (0.0, 0.0, 1.0),
    B: (0.0, 0.0, -1.0),
}

MOVE_CYCLES: dict[int, tuple[tuple[int, ...], ...]] = {
    U: (
        (0, 2, 8, 6), (1, 5, 7, 3),
        (9, 18, 36, 45), (10, 19, 37, 46), (11, 20, 38, 47),
    ),
    R: (
        (9, 11, 17, 15), (10, 14, 16, 12),
        (2, 51, 29, 20), (5, 48, 32, 23), (8, 45, 35, 26),
    ),
    F: (
        (18, 20, 26, 24), (19, 23, 25, 21),
        (6, 9, 29, 44), (7, 12, 28, 41), (8, 15, 27, 38),
    ),
    D: (
        (27, 29, 35, 33), (28, 32, 34, 30),
        (15, 51, 42, 24), (16, 52, 43, 25), (17, 53, 44, 26),
    ),
    L: (
        (36, 38, 44, 42), (37, 41, 43, 39),
        (0, 18, 27, 53), (3, 21, 30, 50), (6, 24, 33, 47),
    ),
    B: (
        (45, 47, 53, 51), (46, 50, 52, 48),
        (0, 42, 35, 11), (1, 39, 34, 14), (2, 36, 33, 17),
    ),
}


def _build_perm(cycles: tuple[tuple[int, ...], ...]) -> list[int]:
    perm = list(range(54))
    for cyc in cycles:
        n = len(cyc)
        for i in range(n):
            perm[cyc[(i + 1) % n]] = cyc[i]
    return perm


MOVE_PERMS = {face: _build_perm(cycles) for face, cycles in MOVE_CYCLES.items()}

RESET = "\033[0m"
HIDE_CURSOR = "\033[?25l"
SHOW_CURSOR = "\033[?25h"
BORDER = (22, 22, 22)
# Softer than full black so 1px grooves read as fine cracks, not fat bars
GROOVE = (40, 40, 40)

# Default: slightly off pure isometric so F faces you a bit more than R
DEFAULT_YAW = math.radians(-22)
DEFAULT_PITCH = math.radians(28)
# Arrow keys tip about view axes (not free trackball). 45° = a few more poses than 90°.
TIP_STEP = math.pi / 4
Vec3 = tuple[float, float, float]


def rgb(c: tuple[int, int, int], text: str) -> str:
    r, g, b = c
    return f"\033[38;2;{r};{g};{b}m{text}{RESET}"


def shade(c: tuple[int, int, int], factor: float) -> tuple[int, int, int]:
    if factor >= 1:
        t = min(factor - 1.0, 1.0)
        return tuple(max(0, min(255, int(v + (255 - v) * t * 0.4))) for v in c)  # type: ignore[return-value]
    return tuple(max(0, min(255, int(v * factor))) for v in c)  # type: ignore[return-value]


def _add(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _sub(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _scale(a: Vec3, s: float) -> Vec3:
    return (a[0] * s, a[1] * s, a[2] * s)


def _dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm(a: Vec3) -> Vec3:
    m = math.sqrt(_dot(a, a)) or 1.0
    return _scale(a, 1.0 / m)


Mat3 = tuple[Vec3, Vec3, Vec3]


def _mat_mul(a: Mat3, b: Mat3) -> Mat3:
    return tuple(
        tuple(sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3))
        for i in range(3)
    )  # type: ignore[return-value]


def _mat_vec(m: Mat3, v: Vec3) -> Vec3:
    return (
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    )


def _rx(a: float) -> Mat3:
    c, s = math.cos(a), math.sin(a)
    return ((1.0, 0.0, 0.0), (0.0, c, -s), (0.0, s, c))


def _ry(a: float) -> Mat3:
    c, s = math.cos(a), math.sin(a)
    return ((c, 0.0, s), (0.0, 1.0, 0.0), (-s, 0.0, c))


def _yaw_pitch_matrix(yaw: float, pitch: float) -> Mat3:
    """Match the old yaw-then-pitch camera (cube → view)."""
    return _mat_mul(_rx(pitch), _ry(yaw))


def _axis_angle(axis: Vec3, angle: float) -> Mat3:
    """Rodrigues rotation matrix: cube-space rotation about `axis`."""
    x, y, z = _norm(axis)
    c, s, t = math.cos(angle), math.sin(angle), 1.0 - math.cos(angle)
    return (
        (t * x * x + c, t * x * y - s * z, t * x * z + s * y),
        (t * x * y + s * z, t * y * y + c, t * y * z - s * x),
        (t * x * z - s * y, t * y * z + s * x, t * z * z + c),
    )


class Cube:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.stickers = [face for face in range(6) for _ in range(9)]

    @property
    def faces(self) -> list[list[int]]:
        return [self.stickers[f * 9 : (f + 1) * 9] for f in range(6)]

    def is_solved(self) -> bool:
        return all(self.stickers[i] == i // 9 for i in range(54))

    def move(self, face: int, times: int = 1) -> None:
        times %= 4
        if not times:
            return
        perm = MOVE_PERMS[face]
        for _ in range(times):
            old = self.stickers
            self.stickers = [old[perm[i]] for i in range(54)]

    def apply(self, notation: str) -> None:
        for tok in notation.replace(",", " ").split():
            face = FACE_NAMES.index(tok[0].upper())
            rest = tok[1:]
            times = 1 if rest == "" else 3 if rest in ("'", "’") else 2 if rest.startswith("2") else 1
            if rest not in ("", "'", "’", "2", "2'", "2’"):
                raise ValueError(f"Unknown move: {tok}")
            self.move(face, times)

    def scramble(self, n: int = 25) -> str:
        moves, last = [], None
        for _ in range(n):
            face = random.choice([f for f in range(6) if f != last])
            times = random.choice([1, 2, 3])
            self.move(face, times)
            moves.append(FACE_NAMES[face] + {1: "", 2: "2", 3: "'"}[times])
            last = face
        return " ".join(moves)


@dataclass
class Camera:
    """Tips about the cube's current relative axes (view-slot faces), not paint colors."""

    # cube → view. Starts at the isometric default.
    orient: Mat3 = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.orient is None:
            self.orient = _yaw_pitch_matrix(DEFAULT_YAW, DEFAULT_PITCH)

    def rotate(self, v: Vec3) -> Vec3:
        return _mat_vec(self.orient, v)

    def tip(self, right: int = 0, up: int = 0) -> None:
        """Rotate the cube about the axes of the faces currently in the view slots.

        ←→ spin about the current *up* face's axis (screen-top center).
        ↑↓ tip about the current *right* face's axis (screen-right center).
        Right-multiply: the cube turns around those cubie axes, not the camera.
        """
        slots = view_face_map(self)
        if right:
            # About current U (screen-up) so the cube yaws in front of you
            axis = FACE_NORMALS[slots[U]]
            self.orient = _mat_mul(self.orient, _axis_angle(axis, -right * TIP_STEP))
        if up:
            # About current R (screen-right) so the cube pitches toward / away
            axis = FACE_NORMALS[slots[R]]
            self.orient = _mat_mul(self.orient, _axis_angle(axis, -up * TIP_STEP))


def face_axes(face: int) -> tuple[Vec3, Vec3, Vec3]:
    n = FACE_NORMALS[face]
    origin = _scale(n, 1.5)
    if face == U:
        right, down = (1.0, 0.0, 0.0), (0.0, 0.0, 1.0)
    elif face == D:
        right, down = (1.0, 0.0, 0.0), (0.0, 0.0, -1.0)
    elif face == F:
        right, down = (1.0, 0.0, 0.0), (0.0, -1.0, 0.0)
    elif face == B:
        right, down = (-1.0, 0.0, 0.0), (0.0, -1.0, 0.0)
    elif face == R:
        right, down = (0.0, 0.0, -1.0), (0.0, -1.0, 0.0)
    else:
        right, down = (0.0, 0.0, 1.0), (0.0, -1.0, 0.0)
    return origin, right, down


def sticker_quad(face: int, row: int, col: int) -> list[Vec3]:
    origin, right, down = face_axes(face)
    u0, u1 = col - 1.5, col - 0.5
    v0, v1 = row - 1.5, row - 0.5
    return [
        _add(origin, _add(_scale(right, u0), _scale(down, v0))),
        _add(origin, _add(_scale(right, u1), _scale(down, v0))),
        _add(origin, _add(_scale(right, u1), _scale(down, v1))),
        _add(origin, _add(_scale(right, u0), _scale(down, v1))),
    ]


# Shared cube edges: (face_a visible candidate, face_b peek candidate,
#  3 stickers on B along edge, 3 stickers on A along edge)
def _edges() -> list[tuple[int, int, list[tuple[int, int]], list[tuple[int, int]]]]:
    return [
        (U, B, [(0, 2), (0, 1), (0, 0)], [(0, 0), (0, 1), (0, 2)]),
        (U, F, [(0, 0), (0, 1), (0, 2)], [(2, 0), (2, 1), (2, 2)]),
        (U, L, [(0, 0), (0, 1), (0, 2)], [(0, 0), (1, 0), (2, 0)]),
        (U, R, [(0, 2), (0, 1), (0, 0)], [(0, 2), (1, 2), (2, 2)]),
        (D, F, [(2, 0), (2, 1), (2, 2)], [(0, 0), (0, 1), (0, 2)]),
        (D, B, [(2, 2), (2, 1), (2, 0)], [(2, 0), (2, 1), (2, 2)]),
        # L bottom runs B→F in col order; D left col runs F→B in row order → reverse L
        (D, L, [(2, 2), (2, 1), (2, 0)], [(0, 0), (1, 0), (2, 0)]),
        # R bottom runs F→B in col order; D right col runs F→B in row order
        (D, R, [(2, 0), (2, 1), (2, 2)], [(0, 2), (1, 2), (2, 2)]),
        (F, L, [(0, 2), (1, 2), (2, 2)], [(0, 0), (1, 0), (2, 0)]),
        (F, R, [(0, 0), (1, 0), (2, 0)], [(0, 2), (1, 2), (2, 2)]),
        (B, R, [(0, 2), (1, 2), (2, 2)], [(0, 0), (1, 0), (2, 0)]),
        (B, L, [(0, 0), (1, 0), (2, 0)], [(0, 2), (1, 2), (2, 2)]),
    ]


EDGES = _edges()


class Canvas:
    def __init__(self, w: int, h: int) -> None:
        self.w, self.h = w, h
        self.ch = [[" "] * w for _ in range(h)]
        self.fg: list[list[tuple[int, int, int] | None]] = [[None] * w for _ in range(h)]
        self.z = [[-1e9] * w for _ in range(h)]

    def put(self, x: int, y: int, ch: str, fg: tuple[int, int, int] | None, z: float) -> None:
        if 0 <= x < self.w and 0 <= y < self.h and z >= self.z[y][x]:
            self.z[y][x] = z
            self.ch[y][x] = ch
            self.fg[y][x] = fg

    def render(self) -> str:
        lines = []
        for y in range(self.h):
            parts = []
            for x in range(self.w):
                ch, fg = self.ch[y][x], self.fg[y][x]
                if fg is None:
                    parts.append(ch)
                else:
                    r, g, b = fg
                    parts.append(f"\033[38;2;{r};{g};{b}m{ch}{RESET}")
            lines.append("".join(parts).rstrip())
        while lines and not lines[-1].strip():
            lines.pop()
        while lines and not lines[0].strip():
            lines.pop(0)
        return "\n".join(lines)


def _inset(pts: list[tuple[float, float]], f: float = 0.12) -> list[tuple[float, float]]:
    cx = sum(p[0] for p in pts) / len(pts)
    cy = sum(p[1] for p in pts) / len(pts)
    return [(cx + (x - cx) * (1 - f), cy + (y - cy) * (1 - f)) for x, y in pts]


def _expand(pts: list[tuple[float, float]], f: float = 0.02) -> list[tuple[float, float]]:
    """Slightly expand a quad to close hairline gaps between neighbors."""
    return _inset(pts, -f)


def _line(
    canvas: Canvas,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    color: tuple[int, int, int],
    z: float,
    *,
    only_empty: bool = False,
    sparse: bool = False,
) -> None:
    steps = int(max(abs(x1 - x0), abs(y1 - y0), 1)) + 1
    for s in range(steps + 1):
        if sparse and s % 2 == 1:
            continue  # dashed hairline — as thin as a char grid allows
        t = s / steps
        x = int(round(x0 + t * (x1 - x0)))
        y = int(round(y0 + t * (y1 - y0)))
        if only_empty and 0 <= y < canvas.h and 0 <= x < canvas.w and canvas.ch[y][x] != " ":
            continue
        canvas.put(x, y, "█", color, z)


def _outline(
    canvas: Canvas,
    pts: list[tuple[float, float]],
    color: tuple[int, int, int],
    z: float,
    *,
    only_empty: bool = False,
) -> None:
    n = len(pts)
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        _line(canvas, x0, y0, x1, y1, color, z, only_empty=only_empty)


def _fill(
    canvas: Canvas,
    pts: list[tuple[float, float]],
    color: tuple[int, int, int],
    z: float,
    *,
    only_empty: bool = False,
    over_border: bool = False,
) -> None:
    ys = [p[1] for p in pts]
    for y in range(int(min(ys)), int(max(ys)) + 1):
        xs: list[float] = []
        n = len(pts)
        for i in range(n):
            x0, y0 = pts[i]
            x1, y1 = pts[(i + 1) % n]
            if y0 == y1:
                continue
            lo, hi = (y0, y1) if y0 < y1 else (y1, y0)
            if y < lo or y >= hi:
                continue
            t = (y - y0) / (y1 - y0)
            xs.append(x0 + t * (x1 - x0))
        if len(xs) < 2:
            continue
        xs.sort()
        for i in range(0, len(xs) - 1, 2):
            for x in range(int(round(xs[i])), int(round(xs[i + 1])) + 1):
                if 0 <= y < canvas.h and 0 <= x < canvas.w:
                    if only_empty and canvas.ch[y][x] != " ":
                        continue
                    if over_border and canvas.ch[y][x] != " " and canvas.fg[y][x] != BORDER:
                        continue
                canvas.put(x, y, "█", color, z)


def project(p: Vec3, cam: Camera, ox: float, oy: float, sx: float, sy: float) -> tuple[float, float, float]:
    r = cam.rotate(p)
    return (ox + r[0] * sx, oy - r[1] * sy, r[2])


def face_vis(face: int, cam: Camera) -> float:
    return cam.rotate(FACE_NORMALS[face])[2]


def view_face_map(cam: Camera) -> list[int]:
    """Map screen slots U,R,F,D,L,B → physical faces for the current camera."""
    # After cam.rotate(normal): +Z faces camera (front), +Y is up, +X is right
    scored = [(face, cam.rotate(FACE_NORMALS[face])) for face in range(6)]
    front = max(scored, key=lambda t: t[1][2])[0]
    back = min(scored, key=lambda t: t[1][2])[0]
    up = max(scored, key=lambda t: t[1][1])[0]
    down = min(scored, key=lambda t: t[1][1])[0]
    right = max(scored, key=lambda t: t[1][0])[0]
    left = min(scored, key=lambda t: t[1][0])[0]
    slot = [0] * 6
    slot[U], slot[R], slot[F], slot[D], slot[L], slot[B] = up, right, front, down, left, back
    return slot


def render_cube(
    cube: Cube,
    cam: Camera | None = None,
    *,
    max_cols: int | None = None,
    max_rows: int | None = None,
) -> str:
    cam = cam or Camera()
    # Base scale — may shrink to fit the terminal so pitch-down doesn't clip D
    sx, sy = 14.0, 7.2
    peek_px = 1.7  # thin silhouette peeks
    face_thresh = 0.28  # below this → silhouette peek, not a flat face
    extent = 1.5 + 0.25

    corners = [(x, y, z) for x in (-extent, extent) for y in (-extent, extent) for z in (-extent, extent)]
    raw0 = [cam.rotate(c) for c in corners]
    span_x = max(p[0] for p in raw0) - min(p[0] for p in raw0)
    span_y = max(p[1] for p in raw0) - min(p[1] for p in raw0)
    if max_cols and span_x > 0:
        sx = min(sx, max(6.0, (max_cols - 4) / span_x))
    if max_rows and span_y > 0:
        sy = min(sy, max(3.5, (max_rows - 2) / span_y))

    raw = [project(c, cam, 0, 0, sx, sy) for c in corners]
    min_x, max_x = min(p[0] for p in raw), max(p[0] for p in raw)
    min_y, max_y = min(p[1] for p in raw), max(p[1] for p in raw)
    pad = 2
    width = int(math.ceil(max_x - min_x)) + pad * 2
    height = int(math.ceil(max_y - min_y)) + pad * 2
    ox, oy = -min_x + pad, -min_y + pad
    canvas = Canvas(width, height)
    faces = cube.faces

    def proj_quad(q: list[Vec3]) -> tuple[list[tuple[float, float]], float]:
        pts, zacc = [], 0.0
        for p in q:
            x, y, z = project(p, cam, ox, oy, sx, sy)
            pts.append((x, y))
            zacc += z
        return pts, zacc / 4

    def face_corners(face: int) -> list[Vec3]:
        return [
            sticker_quad(face, 0, 0)[0],
            sticker_quad(face, 0, 2)[1],
            sticker_quad(face, 2, 2)[2],
            sticker_quad(face, 2, 0)[3],
        ]

    def face_screen_size(face: int) -> tuple[float, float]:
        fpts, _ = proj_quad(face_corners(face))
        f_w = max(p[0] for p in fpts) - min(p[0] for p in fpts)
        f_h = max(p[1] for p in fpts) - min(p[1] for p in fpts)
        return f_w, f_h

    visible = []
    for f in range(6):
        if face_vis(f, cam) <= face_thresh:
            continue
        fw, fh = face_screen_size(f)
        if fw >= 7 and fh >= 5:
            visible.append(f)
    visible.sort(key=lambda f: face_vis(f, cam))  # far → near

    # --- Visible faces: fat stickers + hairline groove grid on top ---
    for face in visible:
        lit = 0.58 + 0.48 * max(0.0, min(1.0, face_vis(face, cam)))
        fw, fh = face_screen_size(face)
        sticker_zs: list[float] = []
        for row in range(3):
            for col in range(3):
                pts, z = proj_quad(sticker_quad(face, row, col))
                sticker_zs.append(z)
                color = shade(COLORS[faces[face][row * 3 + col]], lit)
                # Fatter stickers; sparse grooves carve a sub-character hairline feel
                _fill(canvas, _expand(pts, 0.07), color, z)

        z_g = max(sticker_zs) + 0.12
        origin, right, down = face_axes(face)
        # Internal hairlines only if the face has room; outer rim always
        do_internal = fw >= 16 and fh >= 14
        for i in range(4):
            if i in (1, 2) and not do_internal:
                continue
            a = _add(origin, _add(_scale(right, i - 1.5), _scale(down, -1.5)))
            b = _add(origin, _add(_scale(right, i - 1.5), _scale(down, 1.5)))
            pa, pb = project(a, cam, ox, oy, sx, sy), project(b, cam, ox, oy, sx, sy)
            _line(canvas, pa[0], pa[1], pb[0], pb[1], GROOVE, z_g)
            c = _add(origin, _add(_scale(right, -1.5), _scale(down, i - 1.5)))
            d = _add(origin, _add(_scale(right, 1.5), _scale(down, i - 1.5)))
            pc, pd = project(c, cam, ox, oy, sx, sy), project(d, cam, ox, oy, sx, sy)
            _line(canvas, pc[0], pc[1], pd[0], pd[1], GROOVE, z_g)

    # --- Silhouette peeks: thin strips wherever a hidden face meets a front edge ---
    for face_a, face_b, b_stickers, a_stickers in EDGES:
        va, vb = face_vis(face_a, cam), face_vis(face_b, cam)
        # Anchor = more camera-facing side (even if too thin to draw as a face)
        if va >= vb:
            shown, peek, shown_st, peek_st = face_a, face_b, a_stickers, b_stickers
            v_shown, v_peek = va, vb
        else:
            shown, peek, shown_st, peek_st = face_b, face_a, b_stickers, a_stickers
            v_shown, v_peek = vb, va
        if peek in visible:
            continue  # peek face already drawn flat
        if v_shown < 0.05:
            continue  # edge not on the near silhouette
        if v_peek > v_shown - 0.02:
            continue  # nearly edge-on pair, skip

        peek_n = FACE_NORMALS[peek]
        scx, scy, _ = project(face_axes(shown)[0], cam, ox, oy, sx, sy)

        for (sr, sc), (pr, pc) in zip(shown_st, peek_st):
            sq = sticker_quad(shown, sr, sc)
            ranked = sorted(sq, key=lambda p: _dot(p, peek_n), reverse=True)
            e0, e1 = ranked[0], ranked[1]
            mid = _scale(_add(e0, e1), 0.5)
            # Larger shrink → visible groove between the three peek tiles
            e0s = _add(e0, _scale(_sub(mid, e0), 0.18))
            e1s = _add(e1, _scale(_sub(mid, e1), 0.18))
            x0, y0, z0 = project(e0s, cam, ox, oy, sx, sy)
            x1, y1, z1 = project(e1s, cam, ox, oy, sx, sy)
            mx, my = (x0 + x1) / 2, (y0 + y1) / 2
            ox_s, oy_s = mx - scx, my - scy
            mag = math.hypot(ox_s, oy_s) or 1.0
            nx, ny = ox_s / mag, oy_s / mag
            pts2 = [
                (x0, y0),
                (x1, y1),
                (x1 + nx * peek_px, y1 + ny * peek_px),
                (x0 + nx * peek_px, y0 + ny * peek_px),
            ]
            z_edge = (z0 + z1) / 2 + 0.35
            color = shade(COLORS[faces[peek][pr * 3 + pc]], 0.85)
            _fill(canvas, pts2, color, z_edge, only_empty=True)
            # Outer rim only (skip shared edge) — keeps peeks slim
            _line(canvas, pts2[2][0], pts2[2][1], pts2[3][0], pts2[3][1], BORDER, z_edge + 0.1, only_empty=True)

    return canvas.render()


def render_net(cube: Cube) -> str:
    faces = cube.faces

    def cell(c: int) -> str:
        return rgb(COLORS[c], "██")

    def row(face: int, r: int) -> str:
        b = r * 3
        return " ".join(cell(faces[face][b + k]) for k in range(3))

    blank = " " * 9
    return "\n".join(
        [
            f"{blank}{row(U, 0)}",
            f"{blank}{row(U, 1)}   U",
            f"{blank}{row(U, 2)}",
            "",
            f"{row(L, 0)}  {row(F, 0)}  {row(R, 0)}  {row(B, 0)}",
            f"{row(L, 1)}  {row(F, 1)}  {row(R, 1)}  {row(B, 1)}   L  F  R  B",
            f"{row(L, 2)}  {row(F, 2)}  {row(R, 2)}  {row(B, 2)}",
            "",
            f"{blank}{row(D, 0)}",
            f"{blank}{row(D, 1)}   D",
            f"{blank}{row(D, 2)}",
        ]
    )


def render_legend() -> str:
    """Compact swatches for the status line (no dedicated row)."""
    return " ".join(rgb(COLORS[f], "▀") + FACE_NAMES[f] for f in range(6))


def center_block(text: str, cols: int, rows: int, reserved_bottom: int = 10) -> str:
    """Center in the space above the footer. If too tall, keep the middle (not just the top)."""
    lines = text.splitlines() or [""]
    ansi = re.compile(r"\033\[[0-9;]*m")
    cw = max((len(ansi.sub("", ln)) for ln in lines), default=0)
    ch = len(lines)
    avail = max(1, rows - reserved_bottom)
    if ch > avail:
        start = max(0, (ch - avail) // 2)
        lines = lines[start : start + avail]
        ch = len(lines)
    pad_l = max(0, (cols - cw) // 2)
    pad_t = max(0, (avail - ch) // 2)
    left = " " * pad_l
    return "\n".join([" " * cols] * pad_t + [left + ln for ln in lines])


HELP = """
  u/U  U/U'      s scramble      ←→  spin about the face that's up
  r/R  R/R'      n reset         ↑↓  tip about the face that's right
  f/F  F/F'      m type moves    0   reset view
  d/D  D/D'      2 then face=180 v   toggle net
  l/L  L/L'      h help          q   quit
  b/B  B/B'      (moves follow the face you're looking at)
"""


def clear_screen() -> None:
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()


def read_key() -> str:
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch == "\x1b":
            if sys.stdin.read(1) == "[":
                return {"A": "up", "B": "down", "C": "right", "D": "left"}.get(sys.stdin.read(1), "")
            return ""
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def read_line(prompt: str) -> str:
    sys.stdout.write(prompt)
    sys.stdout.flush()
    return sys.stdin.readline().strip()


def verify_moves() -> None:
    c = Cube()
    for _ in range(6):
        c.apply("R U R' U'")
    assert c.is_solved()
    c.reset()
    t = "R U R' U' R' F R2 U' R' U' R U R' F'"
    c.apply(t)
    c.apply(t)
    assert c.is_solved()
    for face in range(6):
        c.reset()
        for _ in range(4):
            c.move(face, 1)
        assert c.is_solved()


def main() -> None:
    if not sys.stdin.isatty():
        print("Need an interactive TTY.", file=sys.stderr)
        sys.exit(1)

    verify_moves()
    cube = Cube()
    cam = Camera()
    mode = "cube"
    show_help = False
    status = "solved — arrows tip cube 45° · s scramble"
    pending_half = False
    history: list[str] = []
    move_map = {
        "u": (U, 1), "U": (U, 3),
        "r": (R, 1), "R": (R, 3),
        "f": (F, 1), "F": (F, 3),
        "d": (D, 1), "D": (D, 3),
        "l": (L, 1), "L": (L, 3),
        "b": (B, 1), "B": (B, 3),
    }

    sys.stdout.write(HIDE_CURSOR)
    try:
        while True:
            cols, rows = shutil.get_terminal_size((80, 24))
            clear_screen()
            # Footer: 1 status (+ optional moves) (+ optional help). Legend is inline.
            reserved = 10 if show_help else (3 if not history else 4)
            if mode == "cube":
                body = render_cube(cube, cam, max_cols=cols - 2, max_rows=max(8, rows - reserved))
            else:
                body = render_net(cube)
            print(center_block(body, cols, rows, reserved_bottom=reserved))
            state = rgb((80, 220, 120), "SOLVED") if cube.is_solved() else rgb((220, 180, 80), "scrambled")
            hint = "h help" if not show_help else "h hide help"
            print(f"  {render_legend()}  {state}  {status}  · {hint}")
            if history:
                print(f"  moves: {' '.join(history[-12:])}")
            if show_help:
                print(HELP)

            try:
                key = read_key()
            except KeyboardInterrupt:
                break
            if not key:
                continue
            if key in ("q", "Q", "\x04"):
                break
            if key == "left":
                cam.tip(right=+1)
                status = "turn"
                continue
            if key == "right":
                cam.tip(right=-1)
                status = "turn"
                continue
            if key == "up":
                cam.tip(up=+1)
                status = "tip away"
                continue
            if key == "down":
                cam.tip(up=-1)
                status = "tip toward you"
                continue
            if key == "0":
                cam = Camera()
                status = "view reset"
                continue
            if key == "h":
                show_help = not show_help
                status = "help" if show_help else "help hidden"
                continue
            if key == "v":
                mode = "net" if mode == "cube" else "cube"
                status = f"mode: {mode}"
                continue
            if key == "n":
                cube.reset()
                history.clear()
                pending_half = False
                status = "reset to solved"
                continue
            if key == "s":
                cube.reset()
                history.clear()
                scramble = cube.scramble(25)
                history.extend(scramble.split())
                pending_half = False
                status = f"scramble: {scramble}"
                continue
            if key == "m":
                clear_screen()
                sys.stdout.write(SHOW_CURSOR)
                try:
                    line = read_line("moves relative to view (e.g. R U R' U'): ")
                    if line:
                        slot = view_face_map(cam)
                        tokens = line.replace(",", " ").split()
                        applied = []
                        for tok in tokens:
                            screen = FACE_NAMES.index(tok[0].upper())
                            rest = tok[1:]
                            times = 1 if rest == "" else 3 if rest in ("'", "’") else 2
                            phys = slot[screen]
                            cube.move(phys, times)
                            applied.append(FACE_NAMES[screen] + {1: "", 2: "2", 3: "'"}[times])
                        history.extend(applied)
                        status = "SOLVED!" if cube.is_solved() else f"applied: {' '.join(applied)}"
                except (ValueError, IndexError) as e:
                    status = str(e)
                finally:
                    sys.stdout.write(HIDE_CURSOR)
                pending_half = False
                continue
            if key == "2":
                pending_half = True
                status = "next face = 180°"
                continue
            if key in move_map:
                screen_face, times = move_map[key]
                if pending_half:
                    times = 2
                    pending_half = False
                phys = view_face_map(cam)[screen_face]
                cube.move(phys, times)
                token = FACE_NAMES[screen_face] + {1: "", 2: "2", 3: "'"}[times]
                history.append(token)
                status = f"{token} — SOLVED!" if cube.is_solved() else token
                continue
            pending_half = False
            status = f"unknown key {key!r}"
    finally:
        sys.stdout.write(SHOW_CURSOR)
        clear_screen()
        print("bye")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--test":
        verify_moves()
        print("ok\n")
        cam = Camera()
        print(render_cube(Cube(), cam))
        print()
        c = Cube()
        c.apply("R U F")
        print("after R U F:")
        print(render_cube(c, cam))
        sys.exit(0)
    main()
