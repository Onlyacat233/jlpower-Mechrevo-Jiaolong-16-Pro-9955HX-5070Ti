#!/usr/bin/env python3
"""Parametric watertight binary STL generator for the MECHREVO Jiaolong 16 Pro
pressurized cooler + exhaust baffle + detachable height-adjustable pillars.

Every output STL is verified to be a strictly closed 2-manifold with positive
volume and zero non-manifold edges, ready for Bambu Studio slicing.
"""

from __future__ import annotations

import argparse
import json
import math
import struct
from collections import Counter
from pathlib import Path

import numpy as np


# ---------------------------------------------------------------------------
# Watertight Mesh container & verifier
# ---------------------------------------------------------------------------

class Mesh:
    """Mutable triangle soup with quantized vertex welding & manifold checks."""

    def __init__(self) -> None:
        self.verts: list[tuple[float, float, float]] = []
        self.tris: list[tuple[int, int, int]] = []
        self._vmap: dict[tuple[int, int, int], int] = {}

    def add_v(self, x: float, y: float, z: float) -> int:
        key = (round(x * 10000), round(y * 10000), round(z * 10000))
        idx = self._vmap.get(key)
        if idx is None:
            idx = len(self.verts)
            self.verts.append((float(x), float(y), float(z)))
            self._vmap[key] = idx
        return idx

    def add_tri(self, a: int, b: int, c: int) -> None:
        if a == b or b == c or a == c:
            return
        self.tris.append((a, b, c))

    def add_quad(self, a: int, b: int, c: int, d: int) -> None:
        self.add_tri(a, b, c)
        self.add_tri(a, c, d)

    def merge(self, other: "Mesh", dx: float = 0.0, dy: float = 0.0, dz: float = 0.0) -> None:
        remap = [self.add_v(x + dx, y + dy, z + dz) for x, y, z in other.verts]
        for a, b, c in other.tris:
            self.add_tri(remap[a], remap[b], remap[c])

    def verify(self, name: str) -> dict[str, float | int]:
        v = np.asarray(self.verts, dtype=np.float64)
        t = np.asarray(self.tris, dtype=np.int64)
        if len(t) == 0:
            raise ValueError(f"{name}: empty mesh")
        edges: Counter[tuple[int, int]] = Counter()
        directed: Counter[tuple[int, int]] = Counter()
        for a, b, c in t:
            for u, w in ((a, b), (b, c), (c, a)):
                directed[(u, w)] += 1
                edges[(min(u, w), max(u, w))] += 1
        bad_undir = sum(1 for cnt in edges.values() if cnt != 2)
        bad_dir = sum(1 for (u, w), cnt in directed.items() if cnt != 1 or directed.get((w, u), 0) != 1)
        if bad_undir or bad_dir:
            raise ValueError(f"{name}: non-manifold mesh (undir_bad={bad_undir}, dir_bad={bad_dir})")
        p0, p1, p2 = v[t[:, 0]], v[t[:, 1]], v[t[:, 2]]
        vol = float(np.sum(np.einsum("ij,ij->i", p0, np.cross(p1, p2))) / 6.0)
        if vol <= 0:
            raise ValueError(f"{name}: non-positive volume ({vol:.3f})")
        mn, mx = v.min(axis=0), v.max(axis=0)
        sz = mx - mn
        return {
            "tris": int(len(t)),
            "vol_cm3": round(vol / 1000.0, 2),
            "sx": round(float(sz[0]), 2),
            "sy": round(float(sz[1]), 2),
            "sz": round(float(sz[2]), 2),
        }

    def write_binary_stl(self, path: Path) -> dict[str, float | int]:
        stats = self.verify(path.name)
        v = np.asarray(self.verts, dtype=np.float32)
        t = np.asarray(self.tris, dtype=np.int32)
        p0, p1, p2 = v[t[:, 0]], v[t[:, 1]], v[t[:, 2]]
        norms = np.cross(p1 - p0, p2 - p0)
        lens = np.linalg.norm(norms, axis=1, keepdims=True)
        lens[lens == 0] = 1.0
        norms = (norms / lens).astype(np.float32)

        path.parent.mkdir(parents=True, exist_ok=True)
        header = f"jiaolong-power pressurized-cooler {path.name}".encode("ascii", errors="ignore")[:80].ljust(80, b"\0")
        rec_dtype = np.dtype([
            ("n", "<f4", (3,)),
            ("v0", "<f4", (3,)),
            ("v1", "<f4", (3,)),
            ("v2", "<f4", (3,)),
            ("attr", "<u2"),
        ])
        buf = np.empty(len(t), dtype=rec_dtype)
        buf["n"] = norms
        buf["v0"] = p0
        buf["v1"] = p1
        buf["v2"] = p2
        buf["attr"] = 0
        with open(path, "wb") as fh:
            fh.write(header)
            fh.write(struct.pack("<I", len(t)))
            fh.write(buf.tobytes())
        return stats


# ---------------------------------------------------------------------------
# Builder 1: Non-uniform 3D conformal grid (for ducts, grooves, baffles, cradles)
# ---------------------------------------------------------------------------

class Grid3D:
    """Non-uniform 3D cell grid that emits strictly closed 2-manifold boundary faces."""

    def __init__(self, xs: list[float], ys: list[float], zs: list[float]) -> None:
        self.xs = [float(x) for x in xs]
        self.ys = [float(y) for y in ys]
        self.zs = [float(z) for z in zs]
        self.nx = len(xs) - 1
        self.ny = len(ys) - 1
        self.nz = len(zs) - 1
        self.occ = np.zeros((self.nx, self.ny, self.nz), dtype=bool)

    def _range(self, coords: list[float], v0: float, v1: float) -> tuple[int, int]:
        i0 = min(range(len(coords)), key=lambda i: abs(coords[i] - v0))
        i1 = min(range(len(coords)), key=lambda i: abs(coords[i] - v1))
        if abs(coords[i0] - v0) > 1e-4 or abs(coords[i1] - v1) > 1e-4:
            raise ValueError(f"Coordinate mismatch: ({v0}, {v1}) not in {coords}")
        return min(i0, i1), max(i0, i1)

    def fill(self, x0: float, x1: float, y0: float, y1: float, z0: float, z1: float, val: bool = True) -> None:
        ix0, ix1 = self._range(self.xs, x0, x1)
        iy0, iy1 = self._range(self.ys, y0, y1)
        iz0, iz1 = self._range(self.zs, z0, z1)
        self.occ[ix0:ix1, iy0:iy1, iz0:iz1] = val

    def punch_hole_box(self, cx: float, cy: float, half_w: float, z0: float, z1: float) -> None:
        self.fill(cx - half_w, cx + half_w, cy - half_w, cy + half_w, z0, z1, False)

    def build(self) -> Mesh:
        m = Mesh()
        xs, ys, zs, occ = self.xs, self.ys, self.zs, self.occ
        nx, ny, nz = self.nx, self.ny, self.nz

        def solid(ix: int, iy: int, iz: int) -> bool:
            return 0 <= ix < nx and 0 <= iy < ny and 0 <= iz < nz and bool(occ[ix, iy, iz])

        for ix in range(nx):
            x0, x1 = xs[ix], xs[ix + 1]
            for iy in range(ny):
                y0, y1 = ys[iy], ys[iy + 1]
                for iz in range(nz):
                    if not occ[ix, iy, iz]:
                        continue
                    z0, z1 = zs[iz], zs[iz + 1]
                    if not solid(ix - 1, iy, iz):
                        m.add_quad(m.add_v(x0, y0, z0), m.add_v(x0, y0, z1), m.add_v(x0, y1, z1), m.add_v(x0, y1, z0))
                    if not solid(ix + 1, iy, iz):
                        m.add_quad(m.add_v(x1, y0, z0), m.add_v(x1, y1, z0), m.add_v(x1, y1, z1), m.add_v(x1, y0, z1))
                    if not solid(ix, iy - 1, iz):
                        m.add_quad(m.add_v(x0, y0, z0), m.add_v(x1, y0, z0), m.add_v(x1, y0, z1), m.add_v(x0, y0, z1))
                    if not solid(ix, iy + 1, iz):
                        m.add_quad(m.add_v(x0, y1, z0), m.add_v(x0, y1, z1), m.add_v(x1, y1, z1), m.add_v(x1, y1, z0))
                    if not solid(ix, iy, iz - 1):
                        m.add_quad(m.add_v(x0, y0, z0), m.add_v(x0, y1, z0), m.add_v(x1, y1, z0), m.add_v(x1, y0, z0))
                    if not solid(ix, iy, iz + 1):
                        m.add_quad(m.add_v(x0, y0, z1), m.add_v(x1, y0, z1), m.add_v(x1, y1, z1), m.add_v(x0, y1, z1))
        return m


def _sorted_uniq(vals: list[float]) -> list[float]:
    out: list[float] = []
    for v in sorted(vals):
        if not out or abs(v - out[-1]) > 1e-5:
            out.append(round(v, 4))
    return out


# ---------------------------------------------------------------------------
# Builder 2: Conformal 2D zoned plate (circular & rectangular holes)
# ---------------------------------------------------------------------------

def _rect_border_point(cx: float, cy: float, hw: float, hh: float, theta: float) -> tuple[float, float]:
    ct, st = math.cos(theta), math.sin(theta)
    tx = (hw / abs(ct)) if abs(ct) > 1e-12 else 1e18
    ty = (hh / abs(st)) if abs(st) > 1e-12 else 1e18
    t = min(tx, ty)
    return (cx + ct * t, cy + st * t)


def _seg_pts(ax: float, ay: float, bx: float, by: float, cnt: int) -> list[tuple[float, float]]:
    return [(ax + (bx - ax) * (i / cnt), ay + (by - ay) * (i / cnt)) for i in range(cnt)]


def _build_corner_quadrant(
    xs: list[float], ys: list[float], z0: float, z1: float, n: int,
    holes: dict[tuple[int, int], tuple[float, float, float]], sx: float, sy: float,
) -> Mesh:
    """2x2 corner grid sharing two inner seams with the central cross polygon."""
    mesh = Mesh()
    cross_x_idx = 0 if sx > 0 else 2
    cross_y_idx = 0 if sy > 0 else 2

    for iy in range(2):
        for ix in range(2):
            x0, x1 = xs[ix], xs[ix + 1]
            y0, y1 = ys[iy], ys[iy + 1]
            outer_pts = (
                _seg_pts(x0, y0, x1, y0, n)
                + _seg_pts(x1, y0, x1, y1, n)
                + _seg_pts(x1, y1, x0, y1, n)
                + _seg_pts(x0, y1, x0, y0, n)
            )
            ob = [mesh.add_v(px, py, z0) for px, py in outer_pts]
            ot = [mesh.add_v(px, py, z1) for px, py in outer_pts]

            if (ix, iy) not in holes:
                gxs = [x0 + (x1 - x0) * (i / n) for i in range(n + 1)]
                gys = [y0 + (y1 - y0) * (j / n) for j in range(n + 1)]
                gb = [[mesh.add_v(x, y, z0) for x in gxs] for y in gys]
                gt = [[mesh.add_v(x, y, z1) for x in gxs] for y in gys]
                for j in range(n):
                    for i in range(n):
                        mesh.add_quad(gb[j][i], gb[j + 1][i], gb[j + 1][i + 1], gb[j][i + 1])
                        mesh.add_quad(gt[j][i], gt[j][i + 1], gt[j + 1][i + 1], gt[j + 1][i])
            else:
                cx, cy, diam = holes[(ix, iy)]
                r = diam * 0.5
                inner_pts = [
                    (cx + r * math.cos(math.atan2(py - cy, px - cx)),
                     cy + r * math.sin(math.atan2(py - cy, px - cx)))
                    for px, py in outer_pts
                ]
                ib = [mesh.add_v(px, py, z0) for px, py in inner_pts]
                it = [mesh.add_v(px, py, z1) for px, py in inner_pts]
                m = len(outer_pts)
                for i in range(m):
                    j = (i + 1) % m
                    mesh.add_quad(ob[i], ib[i], ib[j], ob[j])
                    mesh.add_quad(ot[i], ot[j], it[j], it[i])
                    mesh.add_quad(ib[i], it[i], it[j], ib[j])

            m = 4 * n
            if iy == 0 and cross_y_idx != 0:
                for k in range(0, n):
                    mesh.add_quad(ob[k], ob[k + 1], ot[k + 1], ot[k])
            if ix == 1 and cross_x_idx != 2:
                for k in range(n, 2 * n):
                    mesh.add_quad(ob[k], ob[k + 1], ot[k + 1], ot[k])
            if iy == 1 and cross_y_idx != 2:
                for k in range(2 * n, 3 * n):
                    mesh.add_quad(ob[k], ob[k + 1], ot[k + 1], ot[k])
            if ix == 0 and cross_x_idx != 0:
                for k in range(3 * n, 4 * n):
                    nxt = (k + 1) % m
                    mesh.add_quad(ob[k], ob[nxt], ot[nxt], ot[k])
    return mesh


def build_12032_elbow_plate(cfg: dict) -> Mesh:
    """Custom 90-deg self-supporting 50-deg-ramped elbow shroud + mounting deck matched to the
    user's 120x120x32 mm blower blueprint (60.0x32.0 side outlet + 3-corner 105x105 M4 holes).
    Bolts directly onto 01_plenum_center's 4x M4 (+/-60, +/-60) holes while staying X <= +92 mm
    (< +93.15 mm right wing C-pocket) and clearing 04_exhaust_baffle (Y < 0)."""
    p = cfg["plenum"]
    f = cfg["fans"]["blower_12032"]
    pt = p["plate_t_mm"]             # 4.0 mm base plate
    hw_m4 = 2.3                      # 4.6x4.6 mm M4 square through-hole
    pw_h = p["plate_interface_w_mm"] * 0.5  # 67.0
    ph_h = p["plate_interface_h_mm"] * 0.5  # 67.0
    rb = p["plate_screw_pitch_mm"] * 0.5    # 60.0

    # Blower 120x120 box placed at X in [-28 .. +92], Y in [-66 .. +54] (Z = pt .. pt+32.8)
    bx0, by0 = -28.0, -66.0
    bw, bh = f.get("body_w_mm", 120.0), f.get("body_h_mm", 120.0)
    bx1 = bx0 + bw                   # +92.0 mm (< +93.15 mm C-pocket!)
    # Side outlet (60.0 x 32.0 mm) is on left edge X = bx0, Y_local = [60..120] -> Y_plate in [-6..+54]
    out_span_y = f["outlet_w_mm"]    # 60.0 mm tall along Y
    out_span_z = f["outlet_h_mm"]    # 32.0 mm thick along Z
    oy0 = by0 + (bh - out_span_y) - 0.5  # -6.5 mm (0.5 mm fit margin)
    oy1 = by0 + bh + 0.5                 # +54.5 mm
    hood_y0, hood_y1 = oy0 - 3.2, oy1 + 3.2  # -9.7 .. +57.7 mm

    # Elbow drop chute in X: [-53.0 .. -28.0] (25x61 = 1525 mm2 > 1495 mm2 inner throat)
    hx_in = -53.0
    hx_out = -56.5                   # stays cleanly > -57.7 left M4 bolt hole!
    z_elbow_in = pt + out_span_z + 0.8   # 36.8 mm
    z_elbow_top = z_elbow_in + 3.2       # 40.0 mm
    z_ramp_start = 14.0

    # 3 outer 105x105 corner holes of 12032: (7.5,7.5), (112.5,7.5), (112.5,112.5)
    m_x0, m_x1 = bx0 + 7.5, bx0 + 7.5 + f["mount_x_pitch_mm"]   # -20.5, +84.5
    m_y0, m_y1 = by0 + 7.5, by0 + 7.5 + f["mount_y_pitch_mm"]   # -58.5, +46.5

    xs = _sorted_uniq([
        -pw_h, -rb - hw_m4, -rb + hw_m4, hx_out, hx_in, bx0,
        m_x0 - hw_m4, m_x0 + hw_m4, rb - hw_m4, rb + hw_m4,
        m_x1 - hw_m4, m_x1 + hw_m4, bx1,
    ])
    ys = _sorted_uniq([
        -ph_h, -rb - hw_m4, m_y0 - hw_m4, -rb + hw_m4, m_y0 + hw_m4,
        hood_y0, oy0, m_y1 - hw_m4, m_y1 + hw_m4, oy1, hood_y1,
        rb - hw_m4, rb + hw_m4, ph_h,
    ])
    zs = _sorted_uniq([0.0, pt, z_ramp_start, z_elbow_in, z_elbow_top])

    g = Grid3D(xs, ys, zs)
    # 1. Flat baseplate [-67..+92] x [-67..+67] x [0..4.0]
    g.fill(-pw_h, bx1, -ph_h, ph_h, 0.0, pt, True)
    # Open air drop aperture into 01_plenum_center window [-53..-28] x [-6.5..+54.5]
    g.fill(hx_in, bx0, oy0, oy1, 0.0, pt, False)

    # 2. Elbow shroud hood wrapping X=[-56.5..-28], Y=[-9.7..+57.7], Z=[4.0..40.0]
    g.fill(hx_out, bx0, hood_y0, hood_y1, pt, z_elbow_top, True)
    # Carve hollow chute interior & open right entry at X=bx0 (-28.0) for the 60x32 nozzle!
    g.fill(hx_in, bx0, oy0, oy1, pt, z_elbow_in, False)

    # 3. Punch 4 outer M4 holes for 01_plenum_center (+/-60, +/-60) & 3 M4 holes for 12032 blower
    for sx in (-1.0, 1.0):
        for sy in (-1.0, 1.0):
            g.punch_hole_box(sx * rb, sy * rb, hw_m4, 0.0, pt)
    for mx, my in ((m_x0, m_y0), (m_x1, m_y0), (m_x1, m_y1)):
        g.punch_hole_box(mx, my, hw_m4, 0.0, pt)

    mesh = g.build()
    # 4. Self-supporting ~52-deg deflector ramp: shear X <= hx_in (x in [-56.5, -53.0]) above z_ramp_start
    # inward by +19.0 mm (top inner corner reaches -34.0, leaving a tiny 6 mm top flat bridge -> zero supports!)
    dx_ramp = 19.0
    mesh.verts = [
        (
            x + dx_ramp * ((z - z_ramp_start) / (z_elbow_top - z_ramp_start))
            if (x <= hx_in + 1e-6 and z > z_ramp_start + 1e-6)
            else x,
            y,
            z,
        )
        for x, y, z in mesh.verts
    ]
    mesh._vmap = {(round(x * 10000), round(y * 10000), round(z * 10000)): i for i, (x, y, z) in enumerate(mesh.verts)}
    return mesh


def build_fan_plate(cfg: dict, kind: str) -> Mesh:
    """134x134x4 mm swappable fan plate with 4 outer M4 holes (120x120 pitch) + fan opening/holes."""
    if kind == "blower_12032":
        return build_12032_elbow_plate(cfg)
    p = cfg["plenum"]
    f = cfg["fans"][kind]
    pt = p["plate_t_mm"]
    half_outer = p["plate_interface_w_mm"] * 0.5  # 67.0
    outer_bolt_xy = p["plate_screw_pitch_mm"] * 0.5  # 60.0
    outer_hole_d = p["plate_screw_hole_d_mm"]

    # Choose corner grid splits so both outer bolts (60,60) and fan bolts sit cleanly in cells
    c_mid = 56.0
    c_in = 36.0 if kind == "blower_9733" else 47.5
    n_s, n_big = 8, 16

    cross_pts = (
        _seg_pts(-c_in, -half_outer, c_in, -half_outer, n_big)
        + _seg_pts(c_in, -half_outer, c_in, -c_mid, n_s)
        + _seg_pts(c_in, -c_mid, c_in, -c_in, n_s)
        + _seg_pts(c_in, -c_in, c_mid, -c_in, n_s)
        + _seg_pts(c_mid, -c_in, half_outer, -c_in, n_s)
        + _seg_pts(half_outer, -c_in, half_outer, c_in, n_big)
        + _seg_pts(half_outer, c_in, c_mid, c_in, n_s)
        + _seg_pts(c_mid, c_in, c_in, c_in, n_s)
        + _seg_pts(c_in, c_in, c_in, c_mid, n_s)
        + _seg_pts(c_in, c_mid, c_in, half_outer, n_s)
        + _seg_pts(c_in, half_outer, -c_in, half_outer, n_big)
        + _seg_pts(-c_in, half_outer, -c_in, c_mid, n_s)
        + _seg_pts(-c_in, c_mid, -c_in, c_in, n_s)
        + _seg_pts(-c_in, c_in, -c_mid, c_in, n_s)
        + _seg_pts(-c_mid, c_in, -half_outer, c_in, n_s)
        + _seg_pts(-half_outer, c_in, -half_outer, -c_in, n_big)
        + _seg_pts(-half_outer, -c_in, -c_mid, -c_in, n_s)
        + _seg_pts(-c_mid, -c_in, -c_in, -c_in, n_s)
        + _seg_pts(-c_in, -c_in, -c_in, -c_mid, n_s)
        + _seg_pts(-c_in, -c_mid, -c_in, -half_outer, n_s)
    )

    inner_pts: list[tuple[float, float]] = []
    for px, py in cross_pts:
        th = math.atan2(py, px)
        if kind == "axial_12025":
            r = f["bore_d_mm"] * 0.5
            inner_pts.append((r * math.cos(th), r * math.sin(th)))
        else:
            inner_pts.append(_rect_border_point(0.0, 0.0, f["outlet_w_mm"] * 0.5, f["outlet_h_mm"] * 0.5, th))

    mesh = Mesh()
    ob = [mesh.add_v(px, py, 0.0) for px, py in cross_pts]
    ot = [mesh.add_v(px, py, pt) for px, py in cross_pts]
    ib = [mesh.add_v(px, py, 0.0) for px, py in inner_pts]
    it = [mesh.add_v(px, py, pt) for px, py in inner_pts]
    m = len(cross_pts)
    for i in range(m):
        j = (i + 1) % m
        mesh.add_quad(ob[i], ib[i], ib[j], ob[j])
        mesh.add_quad(ot[i], ot[j], it[j], it[i])
        mesh.add_quad(ib[i], it[i], it[j], ib[j])

    for s_i, e_i in (
        (0, n_big),
        (n_big + 4 * n_s, 2 * n_big + 4 * n_s),
        (2 * n_big + 8 * n_s, 3 * n_big + 8 * n_s),
        (3 * n_big + 12 * n_s, 4 * n_big + 12 * n_s),
    ):
        for i in range(s_i, e_i):
            j = (i + 1) % m
            mesh.add_quad(ob[i], ob[j], ot[j], ot[i])

    for sx in (-1.0, 1.0):
        for sy in (-1.0, 1.0):
            xs_c = sorted([sx * c_in, sx * c_mid, sx * half_outer])
            ys_c = sorted([sy * c_in, sy * c_mid, sy * half_outer])
            ix_out, iy_out = (1 if sx > 0 else 0), (1 if sy > 0 else 0)
            ix_in, iy_in = (0 if sx > 0 else 1), (0 if sy > 0 else 1)

            holes: dict[tuple[int, int], tuple[float, float, float]] = {
                (ix_out, iy_out): (sx * outer_bolt_xy, sy * outer_bolt_xy, outer_hole_d)
            }
            if kind == "axial_12025":
                mx = f["mount_pitch_mm"] * 0.5
                holes[(ix_in, iy_in)] = (sx * mx, sy * mx, f["mount_hole_d_mm"])
            else:
                mx, my = f["mount_x_pitch_mm"] * 0.5, f["mount_y_pitch_mm"] * 0.5
                holes[(ix_in, iy_in)] = (sx * mx, sy * my, f["mount_hole_d_mm"])

            mesh.merge(_build_corner_quadrant(xs_c, ys_c, 0.0, pt, n_s, holes, sx, sy))
    return mesh


# ---------------------------------------------------------------------------
# Builder 3: Helical threads + detachable height-adjustable pillars
# ---------------------------------------------------------------------------

def _thread_profile(phase: float) -> float:
    p = phase % 1.0
    if p < 0.15:
        return 0.0
    if p < 0.40:
        return (p - 0.15) / 0.25
    if p < 0.60:
        return 1.0
    if p < 0.85:
        return 1.0 - (p - 0.60) / 0.25
    return 0.0


def build_threaded_collar(
    r_inner_minor: float, r_inner_major: float, r_outer_fn,
    pitch: float, z0: float, z1: float,
    ang_segs: int = 64, z_steps_per_pitch: int = 16, lead_taper_mm: float = 2.0,
) -> Mesh:
    mesh = Mesh()
    nz = max(8, int(round((z1 - z0) / pitch * z_steps_per_pitch)))
    zs = [z0 + (z1 - z0) * (k / nz) for k in range(nz + 1)]
    in_rings, out_rings = [], []
    for z in zs:
        taper = 1.0
        if z - z0 < lead_taper_mm:
            taper = max(0.0, (z - z0) / lead_taper_mm)
        elif z1 - z < lead_taper_mm:
            taper = max(0.0, (z1 - z) / lead_taper_mm)
        i_row, o_row = [], []
        for s in range(ang_segs):
            th = 2.0 * math.pi * s / ang_segs
            phase = (z - z0) / pitch - s / ang_segs
            ri = r_inner_major - (r_inner_major - r_inner_minor) * (1.0 - _thread_profile(phase)) * taper
            ro = r_outer_fn(th, z)
            i_row.append(mesh.add_v(ri * math.cos(th), ri * math.sin(th), z))
            o_row.append(mesh.add_v(ro * math.cos(th), ro * math.sin(th), z))
        in_rings.append(i_row)
        out_rings.append(o_row)

    for k in range(nz):
        for s in range(ang_segs):
            sn = (s + 1) % ang_segs
            mesh.add_quad(out_rings[k][s], out_rings[k][sn], out_rings[k + 1][sn], out_rings[k + 1][s])
            mesh.add_quad(in_rings[k][s], in_rings[k + 1][s], in_rings[k + 1][sn], in_rings[k][sn])
    for s in range(ang_segs):
        sn = (s + 1) % ang_segs
        mesh.add_quad(out_rings[0][s], in_rings[0][s], in_rings[0][sn], out_rings[0][sn])
        mesh.add_quad(out_rings[-1][s], out_rings[-1][sn], in_rings[-1][sn], in_rings[-1][s])
    return mesh


def _build_threaded_foot_base(cfg: dict, base_w: float, base_d: float) -> Mesh:
    """Shared wide chamfered desk foot + M24x4 female threaded sleeve."""
    pl = cfg["pillars"]
    r_maj = pl["thread_major_d_mm"] * 0.5 + pl["thread_clearance_mm"]
    r_min = r_maj - pl["thread_depth_mm"]
    hw, hd = base_w * 0.5, base_d * 0.5
    boss_r = pl["thread_major_d_mm"] * 0.5 + 5.0
    bh = pl["base_h_mm"]

    def outer_r(th: float, z: float) -> float:
        bx, by = _rect_border_point(0.0, 0.0, hw, hd, th)
        r_foot = math.hypot(bx, by)
        if z <= 4.3:
            return r_foot
        if z < 4.8:
            t = (z - 4.3) / 0.5
            return r_foot * (1.0 - t) + boss_r * t
        return boss_r

    return build_threaded_collar(r_min, r_maj, outer_r, pl["thread_pitch_mm"], 0.0, bh)


def build_pillar_base(cfg: dict) -> Mesh:
    """Wide chamfered foot + M24x4 female threaded sleeve (0.2mm extra XY clearance for C-slot)."""
    pl = cfg["pillars"]
    return _build_threaded_foot_base(cfg, pl["base_w_mm"] - 0.2, pl["base_d_mm"] - 0.2)


def build_cooler_stand_base(cfg: dict) -> Mesh:
    """Wide anti-tip desk foot + M24x4 female sleeve for upright cooler pedestal."""
    return _build_threaded_foot_base(cfg, 88.0, 72.0)


def build_pillar_lock_nut(cfg: dict) -> Mesh:
    """Knurled 8-lobe M24x4 lock collar."""
    pl = cfg["pillars"]
    r_maj = pl["thread_major_d_mm"] * 0.5 + pl["thread_clearance_mm"]
    r_min = r_maj - pl["thread_depth_mm"]
    return build_threaded_collar(
        r_min, r_maj,
        lambda th, z: 18.0 + 1.4 * math.cos(8 * th),
        pl["thread_pitch_mm"], 0.0, 10.0,
    )


def build_pillar_screw_shaft(cfg: dict, travel_mm: float | None = None) -> Mesh:
    """M24x4 male screw shaft + 8-flat grip flange + top Ø15.4mm swivel pivot pin."""
    pl = cfg["pillars"]
    r_maj = pl["thread_major_d_mm"] * 0.5
    r_min = r_maj - pl["thread_depth_mm"]
    travel = float(pl["shaft_travel_mm"] if travel_mm is None else travel_mm)
    pitch = pl["thread_pitch_mm"]
    z_collar = travel + 6.0
    z_top = z_collar + 8.0
    ang_segs = 64

    # Build z slices piecewise: [0..travel] threaded, [travel..z_collar] grip collar, [z_collar..z_top] swivel pin
    zs: list[float] = []
    nz_t = max(8, int(round(travel / pitch * 16)))
    zs += [travel * (k / nz_t) for k in range(nz_t)]
    zs += [travel, travel + 0.8, travel + 5.2, z_collar, z_collar + 0.5, z_top - 1.0, z_top]

    mesh = Mesh()
    rings: list[list[int]] = []
    for z in zs:
        row: list[int] = []
        for s in range(ang_segs):
            th = 2.0 * math.pi * s / ang_segs
            if z <= travel + 1e-6:
                taper = 1.0
                if z < 2.5:
                    taper = max(0.0, z / 2.5)
                elif travel - z < 2.0:
                    taper = max(0.0, (travel - z) / 2.0)
                r = r_min + (r_maj - r_min) * _thread_profile(z / pitch - s / ang_segs) * taper
            elif z <= z_collar + 1e-6:
                r = 14.5 + 1.0 * math.cos(8 * th)
            else:
                r = 7.7 if z < z_top - 0.8 else 7.0
            row.append(mesh.add_v(r * math.cos(th), r * math.sin(th), z))
        rings.append(row)

    for k in range(len(zs) - 1):
        for s in range(ang_segs):
            sn = (s + 1) % ang_segs
            mesh.add_quad(rings[k][s], rings[k][sn], rings[k + 1][sn], rings[k + 1][s])

    c_bot = mesh.add_v(0.0, 0.0, 0.0)
    c_top = mesh.add_v(0.0, 0.0, z_top)
    for s in range(ang_segs):
        sn = (s + 1) % ang_segs
        mesh.add_tri(c_bot, rings[0][sn], rings[0][s])
        mesh.add_tri(c_top, rings[-1][s], rings[-1][sn])
    return mesh


def build_pillar_ext_coupler(cfg: dict, body_h_mm: float, bore_depth_mm: float) -> Mesh:
    """Stackable M24x4 male-to-female extension coupler compatible with 08/09/10/15.

    Bottom 20 mm M24x4 male thread screws into 08/15 or a lower coupler; the rigid fluted
    column adds `body_h_mm` net height; top blind M24x4 female bore (`bore_depth_mm`)
    accepts `09_pillar_screw_shaft` or another coupler. 45-deg flare prints support-free.
    """
    pl = cfg["pillars"]
    pitch = pl["thread_pitch_mm"]
    clr = pl["thread_clearance_mm"]
    depth = pl["thread_depth_mm"]
    r_m_maj = pl["thread_major_d_mm"] * 0.5
    r_m_min = r_m_maj - depth
    r_f_maj = r_m_maj + clr
    r_f_min = r_f_maj - depth

    male_h = 20.0
    flare_h = 5.0
    z_top = male_h + body_h_mm
    z_floor = z_top - bore_depth_mm
    assert z_floor >= male_h + 4.0, "solid waist below bore too thin"

    ang_segs = 64
    nz_m = max(8, int(round(male_h / pitch * 16)))
    zs_out = [male_h * (k / nz_m) for k in range(nz_m)] + [
        male_h, male_h + 1.0, male_h + flare_h, z_top - 1.0, z_top
    ]
    nz_f = max(8, int(round(bore_depth_mm / pitch * 16)))
    zs_in = [z_floor + bore_depth_mm * (k / nz_f) for k in range(nz_f + 1)]

    mesh = Mesh()
    out_rings: list[list[int]] = []
    for z in zs_out:
        row: list[int] = []
        for s in range(ang_segs):
            th = 2.0 * math.pi * s / ang_segs
            if z <= male_h + 1e-6:
                taper = 1.0
                if z < 2.2:
                    taper = max(0.0, z / 2.2)
                elif male_h - z < 1.8:
                    taper = max(0.0, (male_h - z) / 1.8)
                r = r_m_min + (r_m_maj - r_m_min) * _thread_profile(z / pitch - s / ang_segs) * taper
            elif z < male_h + flare_h - 1e-6:
                t = (z - male_h) / flare_h
                r_body = 16.5 + 0.8 * math.cos(8 * th)
                r = r_m_min * (1.0 - t) + r_body * t
            else:
                chamf = 0.7 if z > z_top - 0.5 else 0.0
                r = 16.5 + 0.8 * math.cos(8 * th) - chamf
            row.append(mesh.add_v(r * math.cos(th), r * math.sin(th), z))
        out_rings.append(row)

    in_rings: list[list[int]] = []
    for z in zs_in:
        taper = 1.0
        if z - z_floor < 2.0:
            taper = max(0.0, (z - z_floor) / 2.0)
        elif z_top - z < 2.0:
            taper = max(0.0, (z_top - z) / 2.0)
        row = []
        for s in range(ang_segs):
            th = 2.0 * math.pi * s / ang_segs
            r = r_f_maj - (r_f_maj - r_f_min) * (1.0 - _thread_profile((z - z_floor) / pitch - s / ang_segs)) * taper
            row.append(mesh.add_v(r * math.cos(th), r * math.sin(th), z))
        in_rings.append(row)

    for k in range(len(out_rings) - 1):
        for s in range(ang_segs):
            sn = (s + 1) % ang_segs
            mesh.add_quad(out_rings[k][s], out_rings[k][sn], out_rings[k + 1][sn], out_rings[k + 1][s])

    for k in range(len(in_rings) - 1):
        for s in range(ang_segs):
            sn = (s + 1) % ang_segs
            mesh.add_quad(in_rings[k][s], in_rings[k + 1][s], in_rings[k + 1][sn], in_rings[k][sn])

    c_bot = mesh.add_v(0.0, 0.0, 0.0)
    c_bore_bot = mesh.add_v(0.0, 0.0, z_floor)
    for s in range(ang_segs):
        sn = (s + 1) % ang_segs
        mesh.add_tri(c_bot, out_rings[0][sn], out_rings[0][s])
        mesh.add_tri(c_bore_bot, in_rings[0][s], in_rings[0][sn])
        mesh.add_quad(out_rings[-1][s], out_rings[-1][sn], in_rings[-1][sn], in_rings[-1][s])
    return mesh


def build_pillar_cradle(cfg: dict) -> Mesh:
    """Slip-on U-shaped padded laptop edge cradle with bottom swivel socket (non-rotating!)."""
    lap = cfg["laptop"]
    pl = cfg["pillars"]
    inner_w = lap["edge_thickness_mm"] + 2.0 * pl["cradle_pad_mm"]
    wall = pl["cradle_wall_mm"]
    outer_w = inner_w + 2.0 * wall
    clen = pl["cradle_len_mm"]
    lip_h = pl["cradle_lip_h_mm"]
    sock_half = 8.05  # 16.1 mm square-octagonal slip socket for Ø15.4 mm pivot pin
    base_h = 11.5     # 8.5 mm blind socket + 3.0 mm solid floor under laptop edge

    xs = _sorted_uniq([-outer_w * 0.5, -inner_w * 0.5, -sock_half, sock_half, inner_w * 0.5, outer_w * 0.5])
    ys = _sorted_uniq([-clen * 0.5, -sock_half, sock_half, clen * 0.5])
    zs = _sorted_uniq([0.0, 8.5, base_h, base_h + lip_h])

    g = Grid3D(xs, ys, zs)
    # Bottom floor block [0 .. base_h]
    g.fill(-outer_w * 0.5, outer_w * 0.5, -clen * 0.5, clen * 0.5, 0.0, base_h, True)
    # Blind pivot socket in bottom Z=0..8.5
    g.fill(-sock_half, sock_half, -sock_half, sock_half, 0.0, 8.5, False)
    # Left & right side clamp jaws [base_h .. base_h + lip_h]
    g.fill(-outer_w * 0.5, -inner_w * 0.5, -clen * 0.5, clen * 0.5, base_h, base_h + lip_h, True)
    g.fill(inner_w * 0.5, outer_w * 0.5, -clen * 0.5, clen * 0.5, base_h, base_h + lip_h, True)
    return g.build()


def build_pillar_cradle_pad(cfg: dict) -> Mesh:
    """Drop-in TPU U-liner anti-slip cushion for 11_pillar_cradle (also serves as 1:1 EVA cut template)."""
    lap = cfg["laptop"]
    pl = cfg["pillars"]
    petg_inner_w = lap["edge_thickness_mm"] + 2.0 * pl["cradle_pad_mm"]  # 27.0 mm
    pad_outer_w = petg_inner_w - 0.30   # 26.7 mm (0.15 mm slip fit per side)
    pad_inner_w = lap["edge_thickness_mm"] + 0.30  # 23.3 mm snug cushion cavity for 23.0 mm chassis
    pad_len = pl["cradle_len_mm"] - 0.40           # 41.6 mm
    floor_t = 2.0
    tread_d = 0.4
    top_z = floor_t + pl["cradle_lip_h_mm"] + 0.5  # 0.5 mm proud over jaw top to shield edges

    xs = _sorted_uniq([-pad_outer_w * 0.5, -pad_inner_w * 0.5, pad_inner_w * 0.5, pad_outer_w * 0.5])
    # Add 3 anti-slip rib grooves along Y inside the cradle floor
    ys_list = [-pad_len * 0.5, pad_len * 0.5]
    for gy in (-12.0, -4.0, 4.0, 12.0):
        ys_list.extend([gy - 1.5, gy + 1.5])
    ys = _sorted_uniq(ys_list)
    zs = _sorted_uniq([0.0, floor_t - tread_d, floor_t, top_z])

    g = Grid3D(xs, ys, zs)
    g.fill(-pad_outer_w * 0.5, pad_outer_w * 0.5, -pad_len * 0.5, pad_len * 0.5, 0.0, floor_t, True)
    g.fill(-pad_outer_w * 0.5, -pad_inner_w * 0.5, -pad_len * 0.5, pad_len * 0.5, floor_t, top_z, True)
    g.fill(pad_inner_w * 0.5, pad_outer_w * 0.5, -pad_len * 0.5, pad_len * 0.5, floor_t, top_z, True)
    # Shallow grip channels on bottom contact floor
    for gy in (-12.0, -4.0, 4.0, 12.0):
        g.fill(-pad_inner_w * 0.5, pad_inner_w * 0.5, gy - 1.5, gy + 1.5, floor_t - tread_d, floor_t, False)
    return g.build()


def _build_snap_tpu_foot_pad(base_w: float, base_d: float) -> Mesh:
    """Shared snap-on TPU anti-slip desk shoe wrapping a base foot skirt with cross grip tread."""
    in_hw = base_w * 0.5 + 0.25
    in_hd = base_d * 0.5 + 0.25
    skirt_t = 2.0
    out_hw = in_hw + skirt_t
    out_hd = in_hd + skirt_t
    sole_t = 2.0
    tread_d = 0.6
    lip_top = sole_t + 3.6
    hole_hw = 10.0

    # Symmetrical tread channels outside central cutout and inside skirt cavity
    tread_x = [(-16.0, -13.0), (-5.0, -2.0), (2.0, 5.0), (13.0, 16.0)]
    tread_y = [(-14.0, -11.0), (-5.0, -2.0), (2.0, 5.0), (11.0, 14.0)]
    if in_hw > 35.0:
        tread_x.extend([(-38.0, -34.0), (-26.0, -22.0), (22.0, 26.0), (34.0, 38.0)])
    if in_hd > 30.0:
        tread_y.extend([(-28.0, -24.0), (24.0, 28.0)])

    xs = _sorted_uniq([-out_hw, -in_hw, -hole_hw, hole_hw, in_hw, out_hw] + [v for pair in tread_x for v in pair])
    ys = _sorted_uniq([-out_hd, -in_hd, -hole_hw, hole_hw, in_hd, out_hd] + [v for pair in tread_y for v in pair])
    zs = _sorted_uniq([0.0, tread_d, sole_t, lip_top])

    g = Grid3D(xs, ys, zs)
    g.fill(-out_hw, out_hw, -out_hd, out_hd, 0.0, sole_t, True)
    g.fill(-out_hw, out_hw, -out_hd, out_hd, sole_t, lip_top, True)
    g.fill(-in_hw, in_hw, -in_hd, in_hd, sole_t, lip_top, False)
    g.fill(-hole_hw, hole_hw, -hole_hw, hole_hw, 0.0, sole_t, False)
    for gx0, gx1 in tread_x:
        g.fill(gx0, gx1, -in_hd, in_hd, 0.0, tread_d, False)
    for gy0, gy1 in tread_y:
        g.fill(-in_hw, in_hw, gy0, gy1, 0.0, tread_d, False)
    return g.build()


def build_pillar_base_pad(cfg: dict) -> Mesh:
    """Snap-on TPU anti-slip desk shoe wrapping the bottom skirt of 08_pillar_base."""
    pl = cfg["pillars"]
    return _build_snap_tpu_foot_pad(pl["base_w_mm"], pl["base_d_mm"])


def build_cooler_stand_foot_pad(cfg: dict) -> Mesh:
    """Snap-on TPU anti-slip desk shoe wrapping 15_cooler_stand_base."""
    return _build_snap_tpu_foot_pad(88.0, 72.0)


def build_cooler_stand_saddle(cfg: dict) -> Mesh:
    """Lightweight T-rib desk-stand swivel cradle gripping 02_plenum_wing_left bottom edge."""
    lap = cfg["laptop"]
    p = cfg["plenum"]
    fp = p["flange_pad_mm"]
    wing_h = lap["intake_h_mm"] + 2.0 * fp             # 107.0 mm
    plenum_span = lap["intake_span_w_mm"] + 2.0 * fp  # 349.0 mm
    extra_h = max(0.0, (lap["body_width_mm"] - plenum_span) * 0.5)  # 3.84 mm
    floor_top = 13.5 + extra_h                        # 17.34 mm
    jaw_top = floor_top + 16.0

    hx_in = wing_h * 0.5 + 0.25       # 53.75 mm
    hx_out = hx_in + 3.8              # 57.55 mm -> 115.1 mm total width
    hx_rib = 16.0                     # narrow 32 mm center spine for rear shelf & socket (cuts weight ~60%!)
    sock_half = 8.05
    y_front = -25.0
    y_jaw0 = -22.5
    y_rear0 = -1.6
    y_rear1 = 2.4
    y_back = 30.0

    xs = _sorted_uniq([-hx_out, -hx_in, -hx_rib, -sock_half, sock_half, hx_rib, hx_in, hx_out])
    ys = _sorted_uniq([y_front, y_jaw0, -sock_half, y_rear0, y_rear1, sock_half, y_back])
    zs = _sorted_uniq([0.0, 8.5, floor_top, jaw_top])

    g = Grid3D(xs, ys, zs)
    # 1. Cross-bar floor under plenum wing [y_front .. y_rear1] + narrow center spine back to y_back
    g.fill(-hx_out, hx_out, y_front, y_rear1, 0.0, floor_top, True)
    g.fill(-hx_rib, hx_rib, y_rear1, y_back, 0.0, floor_top, True)
    # Carve weight-saving recesses under wing cross-bar wings [±20..±50]? Keep solid floor cleanly above socket!
    g.fill(-sock_half, sock_half, -sock_half, sock_half, 0.0, 8.5, False)
    # 2. Left/right clamping jaws & rear backstop wall (Z = floor_top .. jaw_top)
    g.fill(-hx_out, -hx_in, y_jaw0, y_rear1, floor_top, jaw_top, True)
    g.fill(hx_in, hx_out, y_jaw0, y_rear1, floor_top, jaw_top, True)
    g.fill(-hx_out, hx_out, y_rear0, y_rear1, floor_top, jaw_top, True)
    return g.build()


def build_desk_rocker_foot(cfg: dict) -> Mesh:
    """Curved TPU rocker foot snapping onto 09_pillar_screw_shaft pivot pin (print x2).
    Lets you tilt the laptop with its front palmrest resting directly on the desk while
    continuously adjusting rear desk height via the M24x4 screw shafts (~21.5 to 30 deg)."""
    # Build via clean Grid3D block [X: -15..15, Y: -18..18, Z: 0..14] with top socket [Z: 5.5..14],
    # then smoothly curve bottom corners upward along Y so it rocks tangent to the desk across 18..32 deg.
    sock_half = 8.05  # 16.1 mm socket for Ø15.4 mm pin
    xs = _sorted_uniq([-15.0, -sock_half, sock_half, 15.0])
    # Fine Y subdivisions near bottom curve for smooth cylindrical rocker profile
    ys = _sorted_uniq([-18.0, -14.0, -10.0, -sock_half, -4.0, 0.0, 4.0, sock_half, 10.0, 14.0, 18.0])
    zs = _sorted_uniq([0.0, 3.5, 5.5, 14.0])  # Z=0 is desk bottom, Z=14 is top face accepting pin

    g = Grid3D(xs, ys, zs)
    g.fill(-15.0, 15.0, -18.0, 18.0, 0.0, 14.0, True)
    g.fill(-sock_half, sock_half, -sock_half, sock_half, 5.5, 14.0, False)
    mesh = g.build()

    # Curve bottom surface (z <= 3.5) smoothly upward toward Y = ±18 (rocker arc R ~ 52 mm -> rise ~3.1 mm at ends)
    new_verts = []
    for x, y, z in mesh.verts:
        if z <= 3.51:
            rise = min(3.4, (y * y) / 100.0)
            # Linearly blend rise at z=0 to 0 at z=3.5 so cell thickness stays strictly positive
            z_curved = z + rise * (1.0 - z / 3.5)
            new_verts.append((x, y, z_curved))
        else:
            new_verts.append((x, y, z))
    mesh.verts = new_verts
    mesh._vmap = {(round(x * 10000), round(y * 10000), round(z * 10000)): i for i, (x, y, z) in enumerate(mesh.verts)}
    return mesh


def build_m4_thumb_knob(_cfg: dict) -> Mesh:
    """Tool-free knurled M4 thumbwheel cap (press-fit M4 nut/hex bolt for backpack disassembly)."""
    h_tot = 8.0
    z_hex = 4.2
    ang_segs = 48  # divisible by 6 for crisp hex socket and 8? Use 48 (divisible by 6 and 8)!
    r_hex = 3.58   # 7.16 mm across-corner? Wait: M4 hex nut across flats = 7.0 -> corner radius = 3.5 / cos30 = 4.04 mm!
    r_flat = 3.60  # 7.20 mm across flats -> snug press-fit for 7.0 mm M4 hex nut/head
    r_bore = 2.20  # Ø4.4 mm through hole

    mesh = Mesh()
    # Hex polygon point distance at angle th
    def _hex_r(th: float) -> float:
        a = (th % (math.pi / 3.0)) - (math.pi / 6.0)
        return r_flat / math.cos(a)

    # Ring profile: z=0..z_hex has hex bore; z=z_hex..h_tot has round Ø4.4 bore
    # Build two separate closed annular solids via stepped ring helper: outer [0..h_tot], inner [0..z_hex | z_hex..h_tot]
    zs = [0.0, 0.8, z_hex, h_tot - 0.8, h_tot]
    out_rings: list[list[int]] = []
    in_rings: list[list[int]] = []
    for k, z in enumerate(zs):
        row_o: list[int] = []
        row_i: list[int] = []
        chamf = 0.5 if (k == 0 or k == len(zs) - 1) else 0.0
        for s in range(ang_segs):
            th = 2.0 * math.pi * s / ang_segs
            ro = 8.2 + 0.9 * math.cos(8 * th) - chamf
            ri = _hex_r(th) if z <= z_hex else r_bore
            if k == 2:  # duplicate z=z_hex step cleanly with inner round bore on upper ring
                pass
            row_o.append(mesh.add_v(ro * math.cos(th), ro * math.sin(th), z))
            row_i.append(mesh.add_v(ri * math.cos(th), ri * math.sin(th), z))
        out_rings.append(row_o)
        in_rings.append(row_i)

    # Add extra inner ring at z=z_hex for clean flat ledge between hex pocket & Ø4.4 bore
    in_ledge: list[int] = []
    for s in range(ang_segs):
        th = 2.0 * math.pi * s / ang_segs
        in_ledge.append(mesh.add_v(r_bore * math.cos(th), r_bore * math.sin(th), z_hex))

    for k in range(len(zs) - 1):
        for s in range(ang_segs):
            sn = (s + 1) % ang_segs
            mesh.add_quad(out_rings[k][s], out_rings[k][sn], out_rings[k + 1][sn], out_rings[k + 1][s])
            if k < 2:
                mesh.add_quad(in_rings[k][s], in_rings[k + 1][s], in_rings[k + 1][sn], in_rings[k][sn])
            elif k == 2:
                mesh.add_quad(in_ledge[s], in_rings[3][s], in_rings[3][sn], in_ledge[sn])
            else:
                mesh.add_quad(in_rings[k][s], in_rings[k + 1][s], in_rings[k + 1][sn], in_rings[k][sn])

    for s in range(ang_segs):
        sn = (s + 1) % ang_segs
        # Bottom cap, hex-to-bore ledge at z=z_hex, and top cap
        mesh.add_quad(out_rings[0][s], in_rings[0][s], in_rings[0][sn], out_rings[0][sn])
        mesh.add_quad(in_rings[2][s], in_ledge[s], in_ledge[sn], in_rings[2][sn])
        mesh.add_quad(out_rings[-1][s], out_rings[-1][sn], in_rings[-1][sn], in_rings[-1][s])
    return mesh


# ---------------------------------------------------------------------------
# Builder 4: Modular 3-piece Pressurized Plenum + Exhaust Baffle
# ---------------------------------------------------------------------------

def build_plenum_center(cfg: dict) -> Mesh:
    """Center fan hub (146 x 136 x 27.2 mm) with front foam groove, rear 134x134 fan mount,
    open left/right air channels to wings, wing M4 flange ears, and bottom baffle rail.
    Coordinate system:
      X: centered [-75 .. +75]
      Y: 0 = hinge-side bottom edge (rubber foot line), +Y extends upward across intake
      Z: 0 = front face pressing onto laptop D-cover (foam groove at Z=0..2.8), +Z toward rear fan plate
    """
    lap = cfg["laptop"]
    p = cfg["plenum"]
    wt = p["wall_t_mm"]          # 3.2
    fp = p["flange_pad_mm"]      # 12.0
    gw = p["foam_groove_w_mm"]   # 8.0
    gd = p["foam_groove_d_mm"]   # 2.8
    ih = lap["intake_h_mm"]      # 78.0
    cd = p["cavity_depth_mm"]    # 24.0
    pt = p["plate_t_mm"]         # 4.0

    # Center box X: [-67 .. +67] (134 mm wide) + 12 mm side joining flanges ([-79 .. +79])
    pw = p["plate_interface_w_mm"] * 0.5  # 67.0
    ph = p["plate_interface_h_mm"]        # 134.0
    h_intake_top = fp + ih                # 90.0
    h_front_top = h_intake_top + fp       # 102.0
    ear_w = 12.0                          # [-79..-67] and [67..79]

    # Foam groove bands on bottom (Y in [2..10]) and top (Y in [92..100]) -> 2mm outer lip + 8mm groove + 2mm inner lip!
    lip = (fp - gw) * 0.5                 # 2.0 mm

    # Bolt positions:
    # Rear plate bolts centered around Y = ph/2 = 67.0 at X = ±60, Y = 67±60 = [7, 127]
    rb_x = p["plate_screw_pitch_mm"] * 0.5  # 60.0
    rb_y0 = ph * 0.5 - rb_x                 # 7.0
    rb_y1 = ph * 0.5 + rb_x                 # 127.0
    # Wing joining ear bolts at X = ±73, Y = [22, 80]
    eb_x = pw + ear_w * 0.5                 # 73.0
    eb_y0, eb_y1 = 24.0, 78.0
    # Baffle bottom rail at Y in [-6..0], bolts at X = ±45
    bb_x = 45.0
    hw_b = 2.3  # 4.6x4.6 mm M4 square through hole

    xs = _sorted_uniq([
        -pw - ear_w, -eb_x - hw_b, -eb_x + hw_b, -pw, -pw + wt,
        -rb_x - hw_b, -rb_x + hw_b, -55.0, -bb_x - hw_b, -bb_x + hw_b,
        bb_x - hw_b, bb_x + hw_b, 55.0, rb_x - hw_b, rb_x + hw_b,
        pw - wt, pw, eb_x - hw_b, eb_x + hw_b, pw + ear_w,
    ])
    ys = _sorted_uniq([
        -8.0, -3.5 - hw_b, -3.5 + hw_b, 0.0,
        lip, rb_y0 - hw_b, rb_y0 + hw_b, lip + gw, fp,
        eb_y0 - hw_b, eb_y0 + hw_b, eb_y1 - hw_b, eb_y1 + hw_b,
        h_intake_top, h_intake_top + lip, h_intake_top + lip + gw, h_front_top,
        122.0, rb_y1 - hw_b, rb_y1 + hw_b, ph,
    ])
    zs = _sorted_uniq([0.0, gd, 6.0, 12.0, cd - 6.0, cd, cd + pt])

    g = Grid3D(xs, ys, zs)
    # 1. Center plenum walls [X: -pw..pw, Y: 0..h_front_top, Z: 0..cd]
    g.fill(-pw, pw, 0.0, h_front_top, 0.0, cd, True)
    # Carve central cavity & open front intake & open left/right air tunnels!
    g.fill(-pw, pw, fp, h_intake_top, 0.0, cd, False)
    # Front foam groove along bottom [lip .. lip+gw] and top [h_intake_top+lip .. h_intake_top+lip+gw]
    g.fill(-pw, pw, lip, lip + gw, 0.0, gd, False)
    g.fill(-pw, pw, h_intake_top + lip, h_intake_top + lip + gw, 0.0, gd, False)

    # 2. Rear fan mounting plate [X: -pw..pw, Y: 0..ph, Z: cd..cd+pt] (extends smoothly up to 134mm)
    g.fill(-pw, pw, 0.0, ph, cd, cd + pt, True)
    # Airflow window at rear plate: [-55..55] x [12..122] (well clear of 4 corner bolt holes)
    g.fill(-55.0, 55.0, fp, 122.0, cd, cd + pt, False)
    # Upper mounting extension transition [Z: cd-6..cd]
    g.fill(-pw, pw, h_front_top, ph, cd - 6.0, cd, True)
    g.fill(-55.0, 55.0, h_intake_top, 122.0, cd - 6.0, cd, False)
    # 4 corner M4 bolt holes on rear plate (keep front 6mm foam seal solid!)
    for sx in (-1.0, 1.0):
        g.punch_hole_box(sx * rb_x, rb_y0, hw_b, 6.0, cd + pt)
        g.punch_hole_box(sx * rb_x, rb_y1, hw_b, cd - 6.0, cd + pt)

    # 3. Left & Right Wing joining flanges at Z = cd .. cd+pt (laps cleanly over Wing rear wall [cd-wt..cd]!)
    for sx in (-1.0, 1.0):
        x_a, x_b = (pw, pw + ear_w) if sx > 0 else (-pw - ear_w, -pw)
        g.fill(x_a, x_b, lip + gw, h_intake_top + lip, cd, cd + pt, True)
        g.punch_hole_box(sx * eb_x, eb_y0, hw_b, cd, cd + pt)
        g.punch_hole_box(sx * eb_x, eb_y1, hw_b, cd, cd + pt)

    # 4. Bottom exhaust baffle mounting lip [X: -pw..pw, Y: -8..0, Z: 0..6.0]
    g.fill(-pw, pw, -8.0, 0.0, 0.0, 6.0, True)
    g.punch_hole_box(-bb_x, -3.5, hw_b, 0.0, 6.0)
    g.punch_hole_box(bb_x, -3.5, hw_b, 0.0, 6.0)
    return g.build()


def build_plenum_wing(cfg: dict, side: str) -> Mesh:
    """Left or Right pressurized intake wing extending from Center Hub over outer honeycomb vent."""
    lap = cfg["laptop"]
    p = cfg["plenum"]
    wt = p["wall_t_mm"]
    fp = p["flange_pad_mm"]
    gw = p["foam_groove_w_mm"]
    gd = p["foam_groove_d_mm"]
    ih = lap["intake_h_mm"]
    cd = p["cavity_depth_mm"]
    pw = p["plate_interface_w_mm"] * 0.5  # 67.0
    wing_w = max(40.0, (lap["intake_span_w_mm"] + 2.0 * fp - p["plate_interface_w_mm"]) * 0.5)  # ~97.0 mm
    h_intake_top = fp + ih
    h_front_top = h_intake_top + fp
    lip = (fp - gw) * 0.5
    ear_w = 12.0
    hw_b = 2.3
    eb_y0, eb_y1 = 24.0, 78.0

    # Build in local X in [0 .. wing_w] (0 = open seam joining Center Hub, wing_w = closed outer end)
    # Rear C-channel slide pocket centered at rx=52.0 accepts 08_pillar_base.stl (48x44x4.5mm skirt) tool-free!
    rx = 52.0
    hw_sk = cfg["pillars"]["base_d_mm"] * 0.5 + 0.25   # 22.25 mm -> 44.5 mm wide cavity for 44 mm side
    lip_in = 3.2                                       # captures skirt edges [29.75..32.95] & [71.05..74.25], clears Ø34 boss
    rail_w = 3.6
    y_stop0, y_stop1 = 14.0, 18.0
    y_open = 18.0 + cfg["pillars"]["base_w_mm"] + 6.0  # 72.0 mm (leaves full 48 mm pocket + 6 mm entry lead-in)
    z_lip0, z_lip1 = cd + 4.9, cd + 7.8

    xs = _sorted_uniq([
        0.0, ear_w * 0.5 - hw_b, ear_w * 0.5 + hw_b, ear_w,
        rx - hw_sk - rail_w, rx - hw_sk, rx - hw_sk + lip_in,
        rx + hw_sk - lip_in, rx + hw_sk, rx + hw_sk + rail_w,
        wing_w - fp, wing_w - lip - gw, wing_w - lip, wing_w,
    ])
    ys = _sorted_uniq([
        0.0, lip, lip + gw, fp, y_stop0, y_stop1,
        eb_y0 - hw_b, eb_y0 + hw_b, eb_y1 - hw_b, eb_y1 + hw_b,
        y_open, eb_y1 + hw_b, h_intake_top, h_intake_top + lip, h_intake_top + lip + gw, h_front_top,
    ])
    zs = _sorted_uniq([0.0, gd, cd - wt, cd, z_lip0, z_lip1])

    g = Grid3D(xs, ys, zs)
    # Main wing housing [0..wing_w] x [0..h_front_top] x [0..cd]
    g.fill(0.0, wing_w, 0.0, h_front_top, 0.0, cd, True)
    # Carve pressurized air chamber (open at X=0 connecting into center hub, and open at Z=0..cd-wt facing laptop D-side!)
    g.fill(0.0, wing_w - fp, fp, h_intake_top, 0.0, cd - wt, False)
    # Front foam seal groove along top, bottom, and outer end [Z: 0..gd]
    g.fill(0.0, wing_w - lip, lip, lip + gw, 0.0, gd, False)
    g.fill(0.0, wing_w - lip, h_intake_top + lip, h_intake_top + lip + gw, 0.0, gd, False)
    g.fill(wing_w - lip - gw, wing_w - lip, lip, h_intake_top + lip + gw, 0.0, gd, False)

    # Wing-to-center M4 bolt holes punched straight through rear wall [Z: cd-wt .. cd] at X = ear_w*0.5 (global ±73mm)
    g.punch_hole_box(ear_w * 0.5, eb_y0, hw_b, cd - wt, cd)
    g.punch_hole_box(ear_w * 0.5, eb_y1, hw_b, cd - wt, cd)

    # Slide-in C-pocket on rear face for 08_pillar_base.stl (insert from Y=72 toward stop at Y=18!)
    g.fill(rx - hw_sk - rail_w, rx + hw_sk + rail_w, y_stop0, y_stop1, cd, z_lip1, True)
    g.fill(rx - hw_sk - rail_w, rx - hw_sk, y_stop1, y_open, cd, z_lip1, True)
    g.fill(rx + hw_sk, rx + hw_sk + rail_w, y_stop1, y_open, cd, z_lip1, True)
    g.fill(rx - hw_sk, rx - hw_sk + lip_in, y_stop1, y_open, z_lip0, z_lip1, True)
    g.fill(rx + hw_sk - lip_in, rx + hw_sk, y_stop1, y_open, z_lip0, z_lip1, True)

    mesh = g.build()
    if side == "left":
        # Mirror across X=0 and reverse triangle winding so normals stay outward
        mir = Mesh()
        mir.verts = [(-x, y, z) for x, y, z in mesh.verts]
        mir.tris = [(a, c, b) for a, b, c in mesh.tris]
        mir._vmap = {(round(x * 10000), round(y * 10000), round(z * 10000)): i for i, (x, y, z) in enumerate(mir.verts)}
        return mir
    return mesh


def build_exhaust_baffle(cfg: dict) -> Mesh:
    """Rear hinge exhaust isolator fin (blocks hot exhaust from curling up to intake)."""
    p = cfg["plenum"]
    bl = p["baffle_length_mm"]  # 55 mm rearward along +Z
    bt = p["baffle_t_mm"]       # 3.2 mm thick in Y
    bw = 220.0                  # spans across both hinge exhaust banks
    bb_x = 45.0
    hw_b = 2.3
    xs = _sorted_uniq([-bw * 0.5, -67.0, -bb_x - hw_b, -bb_x + hw_b, bb_x - hw_b, bb_x + hw_b, 67.0, bw * 0.5])
    ys = _sorted_uniq([-8.0 - bt, -8.0, -3.5 - hw_b, -3.5 + hw_b, 0.0])
    zs = _sorted_uniq([0.0, 6.0, 10.0, bl])
    g = Grid3D(xs, ys, zs)
    g.fill(-bw * 0.5, bw * 0.5, -8.0 - bt, -8.0, 0.0, bl, True)
    g.fill(-67.0, 67.0, -8.0, 0.0, 6.0, 10.0, True)
    g.punch_hole_box(-bb_x, -3.5, hw_b, 6.0, 10.0)
    g.punch_hole_box(bb_x, -3.5, hw_b, 6.0, 10.0)
    return g.build()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def generate_all(cfg_path: Path, out_dir: Path) -> None:
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    parts = [
        ("01_plenum_center.stl", build_plenum_center(cfg)),
        ("02_plenum_wing_left.stl", build_plenum_wing(cfg, "left")),
        ("03_plenum_wing_right.stl", build_plenum_wing(cfg, "right")),
        ("04_exhaust_baffle.stl", build_exhaust_baffle(cfg)),
        ("05_plate_12025_axial.stl", build_fan_plate(cfg, "axial_12025")),
        ("06_plate_12032_blower.stl", build_fan_plate(cfg, "blower_12032")),
        ("07_plate_9733_blower.stl", build_fan_plate(cfg, "blower_9733")),
        ("08_pillar_base.stl", build_pillar_base(cfg)),
        ("09_pillar_screw_shaft.stl", build_pillar_screw_shaft(cfg)),
        ("10_pillar_lock_nut.stl", build_pillar_lock_nut(cfg)),
        ("11_pillar_cradle.stl", build_pillar_cradle(cfg)),
        ("12_pillar_cradle_pad_tpu.stl", build_pillar_cradle_pad(cfg)),
        ("13_pillar_base_foot_pad_tpu.stl", build_pillar_base_pad(cfg)),
        ("14_cooler_stand_saddle.stl", build_cooler_stand_saddle(cfg)),
        ("15_cooler_stand_base.stl", build_cooler_stand_base(cfg)),
        ("16_cooler_stand_foot_pad_tpu.stl", build_cooler_stand_foot_pad(cfg)),
        ("17_desk_rocker_foot_tpu.stl", build_desk_rocker_foot(cfg)),
        ("18_m4_thumb_knob.stl", build_m4_thumb_knob(cfg)),
        ("19_pillar_ext_28mm.stl", build_pillar_ext_coupler(cfg, 28.0, 24.0)),
        ("20_pillar_ext_56mm.stl", build_pillar_ext_coupler(cfg, 56.0, 50.0)),
        ("21_pillar_screw_shaft_72mm.stl", build_pillar_screw_shaft(cfg, 72.0)),
    ]
    print(f"Generating STLs into {out_dir} from {cfg_path.name}:")
    for fname, mesh in parts:
        st = mesh.write_binary_stl(out_dir / fname)
        max_xy = max(st["sx"], st["sy"])
        bed_ok = "OK(<=256)" if max_xy <= 256.0 else "TOO_WIDE"
        print(f"  {fname:<28} {st['sx']:6.1f} x {st['sy']:6.1f} x {st['sz']:5.1f} mm | "
              f"{st['vol_cm3']:6.2f} cm3 | {st['tris']:6d} tris | {bed_ok}")


def main() -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="Generate parametric cooler & pillar STLs")
    ap.add_argument("-c", "--config", type=Path, default=here / "config.json")
    ap.add_argument("-o", "--out", type=Path, default=here / "stl")
    args = ap.parse_args()
    generate_all(args.config, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
