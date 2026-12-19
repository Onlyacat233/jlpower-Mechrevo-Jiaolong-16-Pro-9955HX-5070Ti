#!/usr/bin/env python3
"""Render assembled & exploded 3D views directly from generated binary STL files."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont


# ---------------------------------------------------------------------------
# Fast binary STL loader + 3D transforms
# ---------------------------------------------------------------------------

def load_binary_stl(path: Path) -> np.ndarray:
    """Return float32 array of shape (N, 3, 3) vertex positions for N triangles."""
    data = path.read_bytes()
    if len(data) < 84:
        raise ValueError(f"Invalid STL: {path}")
    n_tris = struct.unpack_from("<I", data, 80)[0]
    rec = np.frombuffer(data, dtype=np.dtype([
        ("normal", "<f4", (3,)),
        ("verts", "<f4", (3, 3)),
        ("attr", "<u2"),
    ]), count=n_tris, offset=84)
    return rec["verts"].astype(np.float64, copy=True)


def make_box_tris(x0: float, x1: float, y0: float, y1: float, z0: float, z1: float) -> np.ndarray:
    """Create 12 outward-facing triangles for an axis-aligned box."""
    p = [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]
    quads = [
        (0, 3, 2, 1), (4, 5, 6, 7),
        (0, 1, 5, 4), (2, 3, 7, 6),
        (0, 4, 7, 3), (1, 2, 6, 5),
    ]
    tris = []
    for a, b, c, d in quads:
        tris.append([p[a], p[b], p[c]])
        tris.append([p[a], p[c], p[d]])
    return np.array(tris, dtype=np.float64)


def transform_tris(tris: np.ndarray, mat4: np.ndarray) -> np.ndarray:
    """Apply 4x4 homogeneous matrix to (N, 3, 3) triangles."""
    flat = tris.reshape(-1, 3)
    hom = np.concatenate([flat, np.ones((len(flat), 1), dtype=np.float64)], axis=1)
    out = (hom @ mat4.T)[:, :3]
    return out.reshape(-1, 3, 3)


def mat_translate(dx: float, dy: float, dz: float) -> np.ndarray:
    m = np.eye(4)
    m[:3, 3] = [dx, dy, dz]
    return m


def mat_rot_x(deg: float) -> np.ndarray:
    r = np.deg2rad(deg)
    c, s = np.cos(r), np.sin(r)
    return np.array([[1, 0, 0, 0], [0, c, -s, 0], [0, s, c, 0], [0, 0, 0, 1]], dtype=np.float64)


def mat_rot_y(deg: float) -> np.ndarray:
    r = np.deg2rad(deg)
    c, s = np.cos(r), np.sin(r)
    return np.array([[c, 0, s, 0], [0, 1, 0, 0], [-s, 0, c, 0], [0, 0, 0, 1]], dtype=np.float64)


def mat_rot_z(deg: float) -> np.ndarray:
    r = np.deg2rad(deg)
    c, s = np.cos(r), np.sin(r)
    return np.array([[c, -s, 0, 0], [s, c, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]], dtype=np.float64)


# ---------------------------------------------------------------------------
# Vectorized Software Z-Buffer Renderer (Phong + Edge Accent Shading)
# ---------------------------------------------------------------------------

def render_scene(
    parts: list[tuple[np.ndarray, tuple[int, int, int], float]],
    width: int,
    height: int,
    azim_deg: float,
    elev_deg: float,
    bg_top: tuple[int, int, int] = (22, 27, 38),
    bg_bot: tuple[int, int, int] = (13, 17, 24),
    fov_scale: float = 0.86,
) -> Image.Image:
    """Render list of (tris, rgb_color, alpha) onto an RGBA/RGB image via Z-buffer."""
    # Camera view rotation: map world (X,Y,Z up) -> camera space (cx right, cy up, cz depth away)
    az = np.deg2rad(azim_deg)
    el = np.deg2rad(elev_deg)
    # Right vector in XY plane, forward vector toward viewer
    fwd = np.array([np.cos(el) * np.cos(az), np.cos(el) * np.sin(az), np.sin(el)])
    right = np.array([-np.sin(az), np.cos(az), 0.0])
    up = np.cross(fwd, right)
    up /= np.linalg.norm(up)
    R = np.stack([right, up, -fwd], axis=0)  # rows: +x right, +y up, +z depth away from camera

    all_pts = np.concatenate([t.reshape(-1, 3) for t, _, _ in parts], axis=0)
    cam_all = all_pts @ R.T
    min_xy = cam_all[:, :2].min(axis=0)
    max_xy = cam_all[:, :2].max(axis=0)
    center_xy = (min_xy + max_xy) * 0.5
    span_xy = max(max_xy[0] - min_xy[0], max_xy[1] - min_xy[1] * (width / height), 1e-6)
    scale = (min(width, height) * fov_scale) / max(
        (max_xy[0] - min_xy[0]) / (width / min(width, height)),
        (max_xy[1] - min_xy[1]) / (height / min(width, height)),
        1e-6,
    )

    # Background vertical gradient
    yy = np.linspace(0.0, 1.0, height)[:, None, None]
    bg = (np.array(bg_top, dtype=np.float64) * (1.0 - yy) + np.array(bg_bot, dtype=np.float64) * yy)
    color_buf = np.broadcast_to(bg, (height, width, 3)).copy()
    z_buf = np.full((height, width), np.inf, dtype=np.float64)

    # Two studio lights in camera coords
    l1 = np.array([-0.42, 0.58, -0.70])
    l1 /= np.linalg.norm(l1)
    l2 = np.array([0.65, -0.25, -0.71])
    l2 /= np.linalg.norm(l2)
    view_dir = np.array([0.0, 0.0, -1.0])

    def _raster_opaque(tris: np.ndarray, base_rgb: tuple[int, int, int], alpha: float) -> None:
        # Compute normals & back-face culling (disabled only for double-sided thin look; enable for closed manifold!)
        v0 = tris[:, 0]
        v1 = tris[:, 1]
        v2 = tris[:, 2]
        n = np.cross(v1 - v0, v2 - v0)
        n_len = np.linalg.norm(n, axis=1, keepdims=True)
        valid = n_len[:, 0] > 1e-10
        if not np.any(valid):
            return
        n = n[valid] / n_len[valid]
        t_cam = tris[valid].reshape(-1, 3) @ R.T
        t_cam = t_cam.reshape(-1, 3, 3)
        n_cam = n @ R.T

        # Backface cull for closed solids (alpha == 1.0)
        if alpha >= 0.99:
            front = n_cam[:, 2] < 0.0
            if not np.any(front):
                return
            t_cam = t_cam[front]
            n_cam = n_cam[front]

        # Screen projection
        sx = width * 0.5 + (t_cam[:, :, 0] - center_xy[0]) * scale
        sy = height * 0.5 - (t_cam[:, :, 1] - center_xy[1]) * scale
        sz = t_cam[:, :, 2]

        # Two-sided shading intensity per triangle
        dot1 = np.maximum(0.0, np.sum(n_cam * l1, axis=1))
        dot2 = np.maximum(0.0, np.sum(n_cam * l2, axis=1))
        # Subtle Blinn-Phong specular highlight
        h_vec = l1 + view_dir
        h_vec /= np.linalg.norm(h_vec)
        spec = np.maximum(0.0, np.sum(n_cam * h_vec, axis=1)) ** 24
        # Rim/silhouette pop when normal perpendicular to view
        rim = (1.0 - np.abs(n_cam[:, 2])) ** 2 * 0.14

        shade = 0.28 + 0.58 * dot1 + 0.20 * dot2 + rim
        rgb_tri = np.clip(
            np.array(base_rgb, dtype=np.float64)[None, :] * shade[:, None] + spec[:, None] * 42.0,
            0.0, 255.0,
        )

        # Bounding boxes clamped to viewport
        x0 = np.maximum(0, np.floor(sx.min(axis=1)).astype(np.int32))
        x1 = np.minimum(width - 1, np.ceil(sx.max(axis=1)).astype(np.int32))
        y0 = np.maximum(0, np.floor(sy.min(axis=1)).astype(np.int32))
        y1 = np.minimum(height - 1, np.ceil(sy.max(axis=1)).astype(np.int32))

        keep = (x1 >= x0) & (y1 >= y0)
        if not np.any(keep):
            return
        sx, sy, sz = sx[keep], sy[keep], sz[keep]
        rgb_tri = rgb_tri[keep]
        x0, x1, y0, y1 = x0[keep], x1[keep], y0[keep], y1[keep]

        # Vectorized rasterization across pixel grid chunks for large tris, compact loop for small tris
        ax, ay, bx, by, cx, cy = sx[:, 0], sy[:, 0], sx[:, 1], sy[:, 1], sx[:, 2], sy[:, 2]
        az_v, bz_v, cz_v = sz[:, 0], sz[:, 1], sz[:, 2]
        area = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)
        nz_area = np.abs(area) > 1e-6
        if not np.any(nz_area):
            return

        idxs = np.flatnonzero(nz_area)
        # Sort roughly front-to-back? Helps nothing unless early-Z, python loop with small slices is fast!
        px_grid = np.arange(width, dtype=np.float64) + 0.5
        py_grid = np.arange(height, dtype=np.float64) + 0.5

        for i in idxs:
            xa, xb, ya, yb = int(x0[i]), int(x1[i]) + 1, int(y0[i]), int(y1[i]) + 1
            ar = area[i]
            xs = px_grid[xa:xb][None, :]
            ys = py_grid[ya:yb][:, None]
            # Barycentric weights
            w0 = ((bx[i] - xs) * (cy[i] - ys) - (by[i] - ys) * (cx[i] - xs)) / ar
            w1 = ((cx[i] - xs) * (ay[i] - ys) - (cy[i] - ys) * (ax[i] - xs)) / ar
            w2 = 1.0 - w0 - w1
            inside = (w0 >= -1e-4) & (w1 >= -1e-4) & (w2 >= -1e-4)
            if not np.any(inside):
                continue
            z_interp = w0 * az_v[i] + w1 * bz_v[i] + w2 * cz_v[i]
            sub_z = z_buf[ya:yb, xa:xb]
            vis = inside & (z_interp < sub_z)
            if not np.any(vis):
                continue
            if alpha >= 0.99:
                sub_z[vis] = z_interp[vis]
                color_buf[ya:yb, xa:xb][vis] = rgb_tri[i]
            else:
                # Translucent overlay against already-rendered opaque geometry
                sub_c = color_buf[ya:yb, xa:xb]
                sub_c[vis] = sub_c[vis] * (1.0 - alpha) + rgb_tri[i] * alpha

    # Render opaque parts first, translucent reference meshes second
    for tris, rgb, alpha in parts:
        if alpha >= 0.99:
            _raster_opaque(tris, rgb, alpha)
    for tris, rgb, alpha in parts:
        if alpha < 0.99:
            _raster_opaque(tris, rgb, alpha)

    return Image.fromarray(np.clip(color_buf, 0, 255).astype(np.uint8), mode="RGB")


# ---------------------------------------------------------------------------
# Build Assembled CAD Scenes from Exact Config & STLs
# ---------------------------------------------------------------------------

def build_pillar_tris(
    stls: dict[str, np.ndarray],
    cfg: dict,
    screw_ext_mm: float = 14.0,
    explode_step_mm: float = 0.0,
) -> list[tuple[np.ndarray, tuple[int, int, int], float]]:
    """Return stacked (or exploded) triangles for one complete pillar."""
    pl = cfg["pillars"]
    bh = pl["base_h_mm"]
    travel = pl["shaft_travel_mm"]
    z0 = 0.0
    z_base = 2.0 + explode_step_mm * 1.0
    z_nut = z_base + bh + explode_step_mm * 1.0
    z_shaft = z_base + screw_ext_mm + explode_step_mm * 2.2
    z_cradle = z_shaft + (travel + 14.0) - 8.2 + explode_step_mm * 1.6
    z_pad = z_cradle + 11.5 + explode_step_mm * 1.3

    return [
        (transform_tris(stls["13_pillar_base_foot_pad_tpu.stl"], mat_translate(0, 0, z0)), (45, 212, 191), 1.0),
        (transform_tris(stls["08_pillar_base.stl"], mat_translate(0, 0, z_base)), (71, 85, 105), 1.0),
        (transform_tris(stls["10_pillar_lock_nut.stl"], mat_translate(0, 0, z_nut)), (245, 158, 11), 1.0),
        (transform_tris(stls["09_pillar_screw_shaft.stl"], mat_translate(0, 0, z_shaft)), (203, 213, 225), 1.0),
        (transform_tris(stls["11_pillar_cradle.stl"], mat_translate(0, 0, z_cradle)), (96, 165, 250), 1.0),
        (transform_tris(stls["12_pillar_cradle_pad_tpu.stl"], mat_translate(0, 0, z_pad)), (45, 212, 191), 1.0),
    ]


def build_cooler_stand_tris(
    stls: dict[str, np.ndarray],
    cfg: dict,
    screw_ext_mm: float = 14.0,
    explode_step_mm: float = 0.0,
) -> list[tuple[np.ndarray, tuple[int, int, int], float]]:
    """Return stacked triangles for cooler desk pedestal (16 -> 15 -> 10 -> 09 -> 14)."""
    pl = cfg["pillars"]
    bh = pl["base_h_mm"]
    travel = pl["shaft_travel_mm"]
    z_base = 2.0 + explode_step_mm
    z_nut = z_base + bh + explode_step_mm
    z_shaft = z_base + screw_ext_mm + explode_step_mm * 2.2
    z_saddle = z_shaft + (travel + 14.0) - 8.2 + explode_step_mm * 1.6
    return [
        (stls["16_cooler_stand_foot_pad_tpu.stl"], (45, 212, 191), 1.0),
        (transform_tris(stls["15_cooler_stand_base.stl"], mat_translate(0, 0, z_base)), (71, 85, 105), 1.0),
        (transform_tris(stls["10_pillar_lock_nut.stl"], mat_translate(0, 0, z_nut)), (245, 158, 11), 1.0),
        (transform_tris(stls["09_pillar_screw_shaft.stl"], mat_translate(0, 0, z_shaft)), (203, 213, 225), 1.0),
        (transform_tris(stls["14_cooler_stand_saddle.stl"], mat_translate(0, 0, z_saddle)), (96, 165, 250), 1.0),
    ]


def build_cooler_tris(
    stls: dict[str, np.ndarray],
    cfg: dict,
    plate_name: str = "07_plate_9733_blower.stl",
    explode_mm: float = 0.0,
) -> list[tuple[np.ndarray, tuple[int, int, int], float]]:
    """Assemble 01 + 02 + 03 + 04 + selected fan plate in plenum-local coordinates."""
    p = cfg["plenum"]
    pw = p["plate_interface_w_mm"] * 0.5   # 67.0
    ph = p["plate_interface_h_mm"]         # 134.0
    cd = p["cavity_depth_mm"]              # 24.0
    pt = p["plate_t_mm"]                   # 4.0

    return [
        (stls["01_plenum_center.stl"], (226, 232, 240), 1.0),
        (transform_tris(stls["02_plenum_wing_left.stl"], mat_translate(-pw - explode_mm, 0, 0)), (147, 197, 253), 1.0),
        (transform_tris(stls["03_plenum_wing_right.stl"], mat_translate(pw + explode_mm, 0, 0)), (147, 197, 253), 1.0),
        (transform_tris(stls["04_exhaust_baffle.stl"], mat_translate(0, -explode_mm * 0.6, 0)), (251, 146, 60), 1.0),
        (transform_tris(stls[plate_name], mat_translate(0, ph * 0.5, cd + pt + explode_mm)), (56, 189, 248), 1.0),
    ]


def main() -> None:
    here = Path(__file__).resolve().parent
    cfg = json.loads((here / "config.json").read_text(encoding="utf-8"))
    stl_dir = here / "stl"

    needed = [
        "01_plenum_center.stl",
        "02_plenum_wing_left.stl",
        "03_plenum_wing_right.stl",
        "04_exhaust_baffle.stl",
        "05_plate_12025_axial.stl",
        "06_plate_12032_blower.stl",
        "07_plate_9733_blower.stl",
        "08_pillar_base.stl",
        "09_pillar_screw_shaft.stl",
        "10_pillar_lock_nut.stl",
        "11_pillar_cradle.stl",
        "12_pillar_cradle_pad_tpu.stl",
        "13_pillar_base_foot_pad_tpu.stl",
        "14_cooler_stand_saddle.stl",
        "15_cooler_stand_base.stl",
        "16_cooler_stand_foot_pad_tpu.stl",
        "17_desk_rocker_foot_tpu.stl",
        "18_m4_thumb_knob.stl",
    ]
    stls = {name: load_binary_stl(stl_dir / name) for name in needed}

    # --- Common params ---
    lap = cfg["laptop"]
    p = cfg["plenum"]
    bw = lap["body_width_mm"]              # 356.68
    bd = lap["body_depth_mm"]              # 253.8
    bt = lap["edge_thickness_mm"]          # 23.0
    em = lap["exhaust_margin_bottom_mm"]   # 35.0
    pw = p["plate_interface_w_mm"] * 0.5   # 67.0
    cd = p["cavity_depth_mm"]              # 24.0
    pl = cfg["pillars"]
    screw_ext = 14.0
    z_deck_bot = 2.0 + screw_ext + (pl["shaft_travel_mm"] + 14.0) - 8.2 + 11.5 + 2.0  # 73.3 mm

    def build_front_on_desk_scene(ext_mm: float, plate_name: str, laptop_alpha: float = 0.34) -> list[tuple[np.ndarray, tuple[int, int, int], float]]:
        """Assemble cooler + adjustable 08/09/10/17 rear screw legs with laptop front edge touching desk Z=0."""
        y_front = bd - em            # 218.8 mm (palmrest front bottom edge)
        y_rail = 42.0                # center of C-pocket on 02 & 03 wings
        z_foot_bot = 81.8 + ext_mm   # curved rocker foot bottom point touching desk tangent
        th_rad = float(np.arctan(z_foot_bot / (y_front - y_rail)))
        th_deg = float(np.rad2deg(th_rad))

        # Transform cooler coords (Xp, Yp, Zp) -> World (Xw, Yw, Zw=0 desk with front edge (Yp=y_front, Zp=0) at Zw=0!):
        # 1) flip Y,Z -> (-Xp, y_front - Yp, -Zp) has det=+1? Wait: mat_rot_y(180) maps (x,y,z)->(-x,y,-z).
        # Let's translate Yp by -y_front FIRST -> front edge is at (0, 0, 0)!
        # Then mat_rot_y(180) maps (+Yp_rel = Yp - y_front <= 0) and (+Zp downward -> -Zp upward?)
        # Wait: in mat_rot_y(180): (x, y, z) -> (-x, y, -z). So Yp <= y_front has y <= 0 (rear is negative Y!).
        # For rear (y < 0) to rise UP (+Zw) and Zp > 0 to go DOWN (-Zw), rotate by mat_rot_x(-th_deg)!
        # Check: at (y = -(y_front - y_rail), z = -z_foot_bot):
        #   z_new = -y*sin(-th) + z*cos(-th) = (y_front - y_rail)*sin(th) - z_foot_bot*cos(th) = 0!!
        m_w = mat_rot_x(-th_deg) @ mat_rot_y(180.0) @ mat_translate(0.0, -y_front, 0.0)

        parts_local = build_cooler_tris(stls, cfg, plate_name=plate_name, explode_mm=0.0)
        for sx in (-1.0, 1.0):
            rx = sx * (pw + 52.0)
            m08 = mat_translate(rx, y_rail, cd) @ mat_rot_z(90.0)
            m10 = mat_translate(rx, y_rail, cd + pl["base_h_mm"] + ext_mm * 0.5)
            m09 = mat_translate(rx, y_rail, cd + ext_mm)
            m17 = mat_translate(rx, y_rail, z_foot_bot) @ mat_rot_x(180.0)
            parts_local.extend([
                (transform_tris(stls["08_pillar_base.stl"], m08), (71, 85, 105), 1.0),
                (transform_tris(stls["10_pillar_lock_nut.stl"], m10), (245, 158, 11), 1.0),
                (transform_tris(stls["09_pillar_screw_shaft.stl"], m09), (203, 213, 225), 1.0),
                (transform_tris(stls["17_desk_rocker_foot_tpu.stl"], m17), (45, 212, 191), 1.0),
            ])

        scene: list[tuple[np.ndarray, tuple[int, int, int], float]] = []
        scene.append((make_box_tris(-240, 240, -255, 65, -3.5, 0.0), (28, 39, 56), 1.0))
        for tris, col, al in parts_local:
            scene.append((transform_tris(tris, m_w), col, al))

        deck_l = make_box_tris(-bw * 0.5, bw * 0.5, -em, y_front, -bt, 0.0)
        scene.append((transform_tris(deck_l, m_w), (241, 245, 249), laptop_alpha))
        lid_l = transform_tris(
            make_box_tris(-bw * 0.5, bw * 0.5, 0.0, bd * 0.92, -7.0, 0.0),
            mat_translate(0.0, -em, -bt) @ mat_rot_x(-110.0),
        )
        scene.append((transform_tris(lid_l, m_w), (148, 163, 184), laptop_alpha + 0.04))
        return scene

    # --- Panel 1 (Top-Left): Mode A 3D View with actual 06_plate_12032_blower + 120x120x32 blower ---
    s_desk3d = build_front_on_desk_scene(ext_mm=24.0, plate_name="06_plate_12032_blower.stl")
    # Add translucent 120x120x32 blower silhouette slotted into 06 elbow shroud
    th_rad = float(np.arctan((81.8 + 24.0) / (bd - em - 42.0)))
    m_w3d = mat_rot_x(-float(np.rad2deg(th_rad))) @ mat_rot_y(180.0) @ mat_translate(0.0, -(bd - em), 0.0)
    blower_mock = make_box_tris(-28.0, 92.0, 1.0, 121.0, 32.0, 64.0)
    s_desk3d.append((transform_tris(blower_mock, m_w3d), (244, 63, 94), 0.45))
    img_desk_3d = render_scene(s_desk3d, 820, 440, azim_deg=-152.0, elev_deg=14.0, fov_scale=0.86)

    # --- Panel 2 (Top-Right): Side Elevation showing Low (ext=0, 9733) vs High (ext=24, 12032 elbow) ---
    img_side_lo = render_scene(
        build_front_on_desk_scene(ext_mm=0.0, plate_name="07_plate_9733_blower.stl", laptop_alpha=0.45),
        405, 440, azim_deg=180.0, elev_deg=2.0, fov_scale=0.84,
    )
    s_hi = build_front_on_desk_scene(ext_mm=24.0, plate_name="06_plate_12032_blower.stl", laptop_alpha=0.45)
    s_hi.append((transform_tris(blower_mock, m_w3d), (244, 63, 94), 0.48))
    img_side_hi = render_scene(s_hi, 405, 440, azim_deg=180.0, elev_deg=2.0, fov_scale=0.84)

    # --- Panel 3 (Bottom-Left): Mode B Upright 120° Side-Standing Setup ---
    scene_vert: list[tuple[np.ndarray, tuple[int, int, int], float]] = []
    scene_vert.append((make_box_tris(-240, 310, -160, 240, -3.5, 0.0), (28, 39, 56), 1.0))
    p_base = build_pillar_tris(stls, cfg, screw_ext_mm=screw_ext, explode_step_mm=0.0)
    for px in (158.0, 232.0):
        m = mat_translate(px, 0.0, 0.0) @ mat_rot_z(90.0)
        for tris, col, al in p_base:
            scene_vert.append((transform_tris(tris, m), col, al))
    ang_lid = np.deg2rad(120.0)
    m_lid_p = mat_translate(175.0 * np.cos(ang_lid), 175.0 * np.sin(ang_lid), 0.0) @ mat_rot_z(120.0 + 90.0)
    for tris, col, al in p_base:
        scene_vert.append((transform_tris(tris, m_lid_p), col, al))
    wing_h = lap["intake_h_mm"] + 2.0 * p["flange_pad_mm"]
    c_stand = build_cooler_stand_tris(stls, cfg, screw_ext_mm=screw_ext, explode_step_mm=0.0)
    m_cstand = mat_translate(em + wing_h * 0.5, -bt * 0.5 - 26.0, 0.0) @ mat_rot_z(180.0)
    for tris, col, al in c_stand:
        scene_vert.append((transform_tris(tris, m_cstand), col, al))
    m_p2w = np.array([
        [0.0, 1.0, 0.0, em],
        [0.0, 0.0, -1.0, -bt * 0.5],
        [1.0, 0.0, 0.0, z_deck_bot + bw * 0.5],
        [0.0, 0.0, 0.0, 1.0],
    ], dtype=np.float64)
    for tris, col, al in build_cooler_tris(stls, cfg, plate_name="06_plate_12032_blower.stl", explode_mm=0.0):
        scene_vert.append((transform_tris(tris, m_p2w), col, al))
    scene_vert.append((transform_tris(blower_mock, m_p2w), (244, 63, 94), 0.45))
    scene_vert.append((make_box_tris(0.0, bd, -bt * 0.5, bt * 0.5, z_deck_bot, z_deck_bot + bw), (241, 245, 249), 0.34))
    lid_vert = transform_tris(make_box_tris(0.0, bd * 0.92, -3.5, 3.5, z_deck_bot + 3.0, z_deck_bot + bw - 3.0), mat_rot_z(120.0))
    scene_vert.append((lid_vert, (148, 163, 184), 0.40))
    img_vert = render_scene(scene_vert, 820, 420, azim_deg=-132.0, elev_deg=22.0, fov_scale=0.86)

    # --- Panel 4 (Bottom-Right): 12032 Elbow Shroud Close-up + Pack-Flat ---
    s_elbow = build_cooler_tris(stls, cfg, plate_name="06_plate_12032_blower.stl", explode_mm=0.0)
    s_elbow.append((blower_mock, (244, 63, 94), 0.45))
    img_pack = render_scene(s_elbow, 820, 420, azim_deg=48.0, elev_deg=28.0, fov_scale=0.84)

    # --- Compose 2x2 Showcase Sheet (saved under fresh filename v3) ---
    pad = 14
    W = 820 + 820 + pad * 3  # 1682
    H = 440 + 420 + 86       # 946
    sheet = Image.new("RGB", (W, H), (10, 14, 21))
    sheet.paste(img_desk_3d, (pad, 62))
    sheet.paste(img_side_lo, (pad * 2 + 820, 62))
    sheet.paste(img_side_hi, (pad * 2 + 820 + 415, 62))
    sheet.paste(img_vert, (pad, 62 + 440 + 10))
    sheet.paste(img_pack, (pad * 2 + 820, 62 + 440 + 10))

    d = ImageDraw.Draw(sheet)
    font_path = "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc"
    f_h1 = ImageFont.truetype(font_path, 22)
    f_sub = ImageFont.truetype(font_path, 15)
    f_tag = ImageFont.truetype(font_path, 14)

    d.text((pad, 14), "蛟龙16 Pro 定制 12032 蜗牛弯头面板 (60×32出风口 / 3角105×105孔) 实装渲染", font=f_h1, fill=(248, 250, 252))
    d.text((pad, 41), "红框为 120×120×32 涡轮风机本体：水平贴背安装 + 52°自支撑直角导风弯头，不挡 C 型卡座也不撞挡板", font=f_sub, fill=(148, 163, 184))

    def tag(x: int, y: int, text: str, col: tuple[int, int, int] = (226, 232, 240)) -> None:
        bbox = d.textbbox((0, 0), text, font=f_tag)
        d.rounded_rectangle([x, y, x + bbox[2] - bbox[0] + 16, y + bbox[3] - bbox[1] + 10], radius=5, fill=(15, 23, 42), outline=(51, 65, 85), width=1)
        d.text((x + 8 - bbox[0], y + 5 - bbox[1]), text, font=f_tag, fill=col)

    tag(pad + 12, 74, "桌面斜放 3D（高挡 ~30.8°：前缘贴桌，12032 与弯头稳稳悬空）", (186, 230, 253))
    tag(pad * 2 + 820 + 8, 74, "9733 低挡参考 ~24.8°", (253, 224, 71))
    tag(pad * 2 + 820 + 423, 74, "实配 12032 弯头高挡 ~30.8°", (167, 243, 208))
    tag(pad + 12, 524, "120° 侧立模式：12032 贴背总厚仅 ~64mm，重心稳踩落地底座 14+15", (186, 230, 253))
    tag(pad * 2 + 820 + 12, 524, "实装特写：60×32出风口直插弯头 + 3颗M4锁孔，完全避开右翼C槽", (254, 205, 211))

    out_art = Path("/home/NekoMiao/.gemini/antigravity/brain/0523c005-e3f1-40de-adae-6a7673cbf217/assembled_render_v3.png")
    sheet.save(out_art, quality=95)
    sheet.save(here / "assembled_render_v3.png", quality=95)
    print(f"Saved render -> {out_art}")
    print(f"Saved render -> {here / 'assembled_render_v3.png'}")


if __name__ == "__main__":
    main()
