#!/usr/bin/env python3
"""Package generated binary STLs into pre-oriented, bed-packed standard 3MF print plates
(unit=millimeter, <=256x256 mm Bambu/Orca/Prusa/Cura compatible, grouped by material)."""

from __future__ import annotations

import math
import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

import numpy as np
from PIL import Image, ImageDraw, ImageFont


BED_SIZE = 256.0
MARGIN = 10.0  # stay within [10 .. 246] mm so purge lines / bed clips are clear


def load_stl_dedup(path: Path, rot_deg: tuple[float, float, float] = (0.0, 0.0, 0.0)) -> tuple[np.ndarray, np.ndarray]:
    """Load binary STL, apply Euler XYZ rotation (deg), shift Zmin->0 & center XY->0, deduplicate vertices."""
    data = path.read_bytes()
    n_tris = struct.unpack_from("<I", data, 80)[0]
    rec = np.frombuffer(data, dtype=np.dtype([
        ("normal", "<f4", (3,)),
        ("verts", "<f4", (3, 3)),
        ("attr", "<u2"),
    ]), count=n_tris, offset=84)
    verts = rec["verts"].astype(np.float64).reshape(-1, 3)

    rx, ry, rz = (math.radians(a) for a in rot_deg)
    if abs(rx) > 1e-9:
        c, s = math.cos(rx), math.sin(rx)
        verts = verts @ np.array([[1, 0, 0], [0, c, s], [0, -s, c]])
    if abs(ry) > 1e-9:
        c, s = math.cos(ry), math.sin(ry)
        verts = verts @ np.array([[c, 0, -s], [0, 1, 0], [s, 0, c]])
    if abs(rz) > 1e-9:
        c, s = math.cos(rz), math.sin(rz)
        verts = verts @ np.array([[c, s, 0], [-s, c, 0], [0, 0, 1]])

    # Snap onto build plate Z=0 and center XY around (0, 0)
    mn = verts.min(axis=0)
    mx = verts.max(axis=0)
    verts[:, 0] -= 0.5 * (mn[0] + mx[0])
    verts[:, 1] -= 0.5 * (mn[1] + mx[1])
    verts[:, 2] -= mn[2]

    # Deduplicate vertices to compact 3MF size while preserving triangle winding
    rounded = np.round(verts * 10000.0).astype(np.int64)
    _, unique_idx, inv = np.unique(rounded, axis=0, return_index=True, return_inverse=True)
    # Sort unique_idx so ordering stays deterministic
    order = np.argsort(unique_idx)
    remap = np.empty_like(order)
    remap[order] = np.arange(len(order))
    uniq_verts = verts[unique_idx[order]]
    tris = remap[inv].reshape(-1, 3)
    return uniq_verts, tris


@dataclass
class PartSpec:
    stl_name: str
    qty: int = 1
    rot_deg: tuple[float, float, float] = (0.0, 0.0, 0.0)


def guillotine_pack(
    items: list[tuple[str, float, float]], gap: float = 10.0
) -> list[tuple[str, float, float, float, float, float]]:
    """2D packing with optional 90-deg Z rotation inside [MARGIN..256-MARGIN] avoiding BBL [0..20, 0..30] cutter zone.
    Returns (key, cx, cy, sx, sy, rot_z_deg)."""
    # Keep entire usable workspace at X >= 20.0 (226x236mm) so no part ever touches P1S/X1C cutter [0..18, 0..28]
    x_min = 20.0
    free: list[tuple[float, float, float, float]] = [
        (x_min, MARGIN, BED_SIZE - MARGIN - x_min, BED_SIZE - 2.0 * MARGIN)
    ]
    placed: list[tuple[str, float, float, float, float, float]] = []

    for key, w0, h0 in items:
        best: tuple[float, int, float, float, float] | None = None
        for idx, (fx, fy, fw, fh) in enumerate(free):
            for rot, (pw, ph) in ((0.0, (w0, h0)), (90.0, (h0, w0))):
                if pw <= fw + 1e-6 and ph <= fh + 1e-6:
                    score = fy * 1000.0 + fx + min(fw - pw, fh - ph) * 0.1
                    if best is None or score < best[0]:
                        best = (score, idx, pw, ph, rot)
        if best is None:
            raise ValueError(f"Plate overflow when placing {key} ({w0:.1f}x{h0:.1f})")

        _, idx, pw, ph, rot = best
        fx, fy, fw, fh = free.pop(idx)
        cx = fx + pw * 0.5
        cy = fy + ph * 0.5
        placed.append((key, cx, cy, pw, ph, rot))

        rw = fw - pw - gap
        rh = fh - ph - gap
        if rw * fh >= fw * rh:
            if rw > 1.0:
                free.append((fx + pw + gap, fy, rw, fh))
            if rh > 1.0:
                free.append((fx, fy + ph + gap, pw, rh))
        else:
            if rh > 1.0:
                free.append((fx, fy + ph + gap, fw, rh))
            if rw > 1.0:
                free.append((fx + pw + gap, fy, rw, ph))

    # Re-center while strictly preserving X >= 20.0 (avoid BBL cutter [0..18, 0..28])
    min_x = min(cx - sx * 0.5 for _, cx, _, sx, _, _ in placed)
    max_x = max(cx + sx * 0.5 for _, cx, _, sx, _, _ in placed)
    min_y = min(cy - sy * 0.5 for _, _, cy, _, sy, _ in placed)
    max_y = max(cy + sy * 0.5 for _, _, cy, _, sy, _ in placed)
    dx = max(20.0 - min_x, BED_SIZE * 0.5 - 0.5 * (min_x + max_x))
    dx = min(dx, BED_SIZE - MARGIN - max_x)
    dy = BED_SIZE * 0.5 - 0.5 * (min_y + max_y)
    return [(k, cx + dx, cy + dy, sx, sy, r) for k, cx, cy, sx, sy, r in placed]


CONTENT_TYPES_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/contenttypes">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
</Types>
"""

RELS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>
"""


def write_plate_3mf(
    out_path: Path,
    specs: list[PartSpec],
    stl_dir: Path,
    title: str,
    manual_layout: dict[str, tuple[float, float, float]] | None = None,
) -> dict:
    """Create a single OPC-compliant .3mf archive with deduplicated meshes and bed-packed build items."""
    loaded: dict[str, tuple[np.ndarray, np.ndarray, float, float, float]] = {}
    pack_input: list[tuple[str, float, float]] = []

    for spec in specs:
        key = f"{spec.stl_name}@{spec.rot_deg}"
        if key not in loaded:
            v, t = load_stl_dedup(stl_dir / spec.stl_name, spec.rot_deg)
            span = v.max(axis=0) - v.min(axis=0)
            loaded[key] = (v, t, float(span[0]), float(span[1]), float(span[2]))
        _, _, sx, sy, _ = loaded[key]
        for _ in range(spec.qty):
            pack_input.append((key, sx, sy))

    if manual_layout is not None:
        placed = []
        for key, sx, sy in pack_input:
            sname = key.split("@")[0]
            cx, cy, rot = manual_layout[sname]
            pw, ph = (sy, sx) if abs(rot - 90.0) < 1e-6 else (sx, sy)
            placed.append((key, cx, cy, pw, ph, rot))
    else:
        # Sort largest area/side descending before packing
        pack_input.sort(key=lambda item: (-max(item[1], item[2]), -item[1] * item[2]))
        placed = guillotine_pack(pack_input, gap=9.0)

    # Assert strict zero XY overlap across every pair of placed parts
    for i in range(len(placed)):
        _, xi, yi, sxi, syi, _ = placed[i]
        assert xi - sxi * 0.5 >= 0.0 and xi + sxi * 0.5 <= BED_SIZE
        assert yi - syi * 0.5 >= 0.0 and yi + syi * 0.5 <= BED_SIZE
        for j in range(i + 1, len(placed)):
            _, xj, yj, sxj, syj, _ = placed[j]
            if abs(xi - xj) < 0.5 * (sxi + sxj) and abs(yi - yj) < 0.5 * (syi + syj):
                raise AssertionError(f"Overlap on {out_path.name}: {placed[i]} vs {placed[j]}")

    # Build 3D/3dmodel.model XML
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<model unit="millimeter" xml:lang="zh-CN" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">',
        f'  <metadata name="Title">{escape(title)}</metadata>',
        '  <metadata name="Application">jiaolong-power pressurized-cooler</metadata>',
        '  <resources>',
    ]
    obj_id_by_key: dict[str, int] = {}
    for oid, (key, (verts, tris, _, _, _)) in enumerate(loaded.items(), start=1):
        obj_id_by_key[key] = oid
        name = Path(key.split("@")[0]).stem
        lines.append(f'    <object id="{oid}" name="{escape(name)}" type="model">')
        lines.append('      <mesh>')
        lines.append('        <vertices>')
        for vx, vy, vz in verts:
            lines.append(f'          <vertex x="{vx:.4f}" y="{vy:.4f}" z="{vz:.4f}"/>')
        lines.append('        </vertices>')
        lines.append('        <triangles>')
        for v1, v2, v3 in tris:
            lines.append(f'          <triangle v1="{int(v1)}" v2="{int(v2)}" v3="{int(v3)}"/>')
        lines.append('        </triangles>')
        lines.append('      </mesh>')
        lines.append('    </object>')

    lines.append('  </resources>')
    lines.append('  <build>')
    for key, cx, cy, _, _, rot in placed:
        oid = obj_id_by_key[key]
        if abs(rot - 90.0) < 1e-6:
            tf = f"0 1 0 -1 0 0 0 0 1 {cx:.3f} {cy:.3f} 0.000"
        else:
            tf = f"1 0 0 0 1 0 0 0 1 {cx:.3f} {cy:.3f} 0.000"
        lines.append(f'    <item objectid="{oid}" transform="{tf}"/>')
    lines.append('  </build>')
    lines.append('</model>')

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", RELS_XML)
        zf.writestr("3D/3dmodel.model", "\n".join(lines).encode("utf-8"))

    # Compute packed span for report
    min_x = min(cx - sx * 0.5 for _, cx, _, sx, _, _ in placed)
    max_x = max(cx + sx * 0.5 for _, cx, _, sx, _, _ in placed)
    min_y = min(cy - sy * 0.5 for _, _, cy, _, sy, _ in placed)
    max_y = max(cy + sy * 0.5 for _, _, cy, _, sy, _ in placed)
    max_z = max(loaded[k][4] for k, *_ in placed)
    return {
        "file": out_path.name,
        "count": len(placed),
        "span_x": max_x - min_x,
        "span_y": max_y - min_y,
        "max_z": max_z,
        "placed": [(k.split("@")[0], cx, cy, sx, sy, loaded[k][0]) for k, cx, cy, sx, sy, _ in placed],
    }


def render_plates_overview(plates_info: list[dict], out_png: Path) -> None:
    """Render clean top-down build-plate footprint preview of all generated 3MF files."""
    cols = 3
    rows = (len(plates_info) + cols - 1) // cols
    cell_w, cell_h = 340, 360
    pad = 16
    W = cols * cell_w + (cols + 1) * pad
    H = rows * cell_h + (rows + 1) * pad + 56
    img = Image.new("RGB", (W, H), (14, 18, 26))
    d = ImageDraw.Draw(img)
    font_path = "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc"
    f_h1 = ImageFont.truetype(font_path, 20)
    f_lbl = ImageFont.truetype(font_path, 14)
    f_sm = ImageFont.truetype(font_path, 12)

    d.text((pad, 14), "3MF 分盘排版总览（每盘 <= 256×256 mm，已全部自动放平 Z=0、无碰撞）", font=f_h1, fill=(248, 250, 252))

    scale = 280.0 / BED_SIZE  # 256 mm -> 280 px
    for idx, info in enumerate(plates_info):
        r, c = divmod(idx, cols)
        ox = pad + c * (cell_w + pad) + 30
        oy = 56 + pad + r * (cell_h + pad) + 36
        # Plate title
        is_tpu = "TPU" in info["file"]
        title_col = (94, 234, 212) if is_tpu else (147, 197, 253)
        d.text((ox - 16, oy - 30), f"{info['file']} ({info['count']}件)", font=f_lbl, fill=title_col)
        # 256x256 bed grid
        bx1, by1 = ox + int(BED_SIZE * scale), oy + int(BED_SIZE * scale)
        d.rectangle([ox, oy, bx1, by1], fill=(24, 31, 44), outline=(71, 85, 105), width=2)
        for mm in (64, 128, 192):
            gx = ox + int(mm * scale)
            gy = oy + int(mm * scale)
            d.line([(gx, oy), (gx, by1)], fill=(38, 48, 66), width=1)
            d.line([(ox, gy), (bx1, gy)], fill=(38, 48, 66), width=1)

        # Draw each packed object's projected XY footprint & vertices silhouette
        for fname, cx, cy, sx, sy, verts in info["placed"]:
            px0 = ox + (cx - sx * 0.5) * scale
            py0 = oy + (BED_SIZE - (cy + sy * 0.5)) * scale
            px1 = ox + (cx + sx * 0.5) * scale
            py1 = oy + (BED_SIZE - (cy - sy * 0.5)) * scale
            fill_c = (15, 118, 110) if is_tpu else (37, 99, 235)
            edge_c = (94, 234, 212) if is_tpu else (191, 219, 254)
            d.rectangle([px0, py0, px1, py1], fill=fill_c, outline=edge_c, width=1)
            short = fname.split("_")[0]
            d.text((px0 + 3, py0 + 2), short, font=f_sm, fill=(248, 250, 252))

        d.text((ox, by1 + 6), f"占用: {info['span_x']:.0f}×{info['span_y']:.0f} mm | 最高 {info['max_z']:.0f} mm", font=f_sm, fill=(148, 163, 184))

    img.save(out_png, quality=95)
    print(f"Saved plate preview -> {out_png}")


def main() -> None:
    here = Path(__file__).resolve().parent
    stl_dir = here / "stl"
    out_dir = here / "3mf"

    # Explicit high-clearance layout for Plate1 avoiding cutter [0..18, 0..28] & giving tree supports >=16mm clearance
    plate1_layout = {
        "04_exhaust_baffle.stl": (132.0, 214.0, 0.0),    # X:[22..242], Y:[186.5..241.5]
        "01_plenum_center.stl": (90.0, 91.0, 90.0),      # X:[19..161], Y:[12..170]
        "02_plenum_wing_left.stl": (193.0, 64.5, 0.0),   # X:[177.1..208.9], Y:[11..118] -> 16.1mm from 01!
        "03_plenum_wing_right.stl": (234.1, 119.5, 0.0), # X:[218.2..250.0], Y:[66..173] -> +55mm Y stagger & C-pocket facing +X!
    }

    plates: list[tuple[str, str, list[PartSpec], dict | None]] = [
        (
            "Plate1_PETG_风道与挡板.3mf",
            "蛟龙16 Pro 压风仓与尾风挡板 (PETG, 4墙 25%填充, 无需支撑)",
            [
                PartSpec("01_plenum_center.stl", qty=1, rot_deg=(180.0, 0.0, 0.0)),
                PartSpec("02_plenum_wing_left.stl", qty=1, rot_deg=(0.0, 90.0, 180.0)),   # C-pocket faces -X away from 03!
                PartSpec("03_plenum_wing_right.stl", qty=1, rot_deg=(0.0, -90.0, 180.0)), # C-pocket faces +X away from 02!
                PartSpec("04_exhaust_baffle.stl", qty=1, rot_deg=(90.0, 0.0, 0.0)),
            ],
            plate1_layout,
        ),
        (
            "Plate2A_PETG_12025面板与底座旋钮.3mf",
            "12025轴流扇面板 + 落地底座(14/15) + M4旋钮x10 + 底座x1 (PETG)",
            [
                PartSpec("05_plate_12025_axial.stl", qty=1),
                PartSpec("14_cooler_stand_saddle.stl", qty=1),
                PartSpec("15_cooler_stand_base.stl", qty=1),
                PartSpec("08_pillar_base.stl", qty=1),
                PartSpec("18_m4_thumb_knob.stl", qty=10),
            ],
            None,
        ),
        (
            "Plate2B_PETG_12032面板与底座旋钮.3mf",
            "12032涡轮面板 + 落地底座(14/15) + M4旋钮x10 + 底座x1 (PETG)",
            [
                PartSpec("06_plate_12032_blower.stl", qty=1),
                PartSpec("14_cooler_stand_saddle.stl", qty=1),
                PartSpec("15_cooler_stand_base.stl", qty=1),
                PartSpec("08_pillar_base.stl", qty=1),
                PartSpec("18_m4_thumb_knob.stl", qty=10),
            ],
            None,
        ),
        (
            "Plate2C_PETG_9733面板与底座旋钮.3mf",
            "9733涡轮面板 + 落地底座(14/15) + M4旋钮x10 + 底座x1 (PETG)",
            [
                PartSpec("07_plate_9733_blower.stl", qty=1),
                PartSpec("14_cooler_stand_saddle.stl", qty=1),
                PartSpec("15_cooler_stand_base.stl", qty=1),
                PartSpec("08_pillar_base.stl", qty=1),
                PartSpec("18_m4_thumb_knob.stl", qty=10),
            ],
            None,
        ),
        (
            "Plate3_PETG_三柱与丝杆.3mf",
            "三根可调支撑柱其余件 (08x2, 09x4, 10x4, 11x3; 09螺杆开Brim)",
            [
                PartSpec("08_pillar_base.stl", qty=2),
                PartSpec("09_pillar_screw_shaft.stl", qty=4),
                PartSpec("10_pillar_lock_nut.stl", qty=4),
                PartSpec("11_pillar_cradle.stl", qty=3),
            ],
            None,
        ),
        (
            "Plate4_TPU_全套防滑垫.3mf",
            "全套TPU软胶防滑垫与弧底摇摆桌脚 (TPU 95A/85A; 无TPU可跳过改粘2mm硅胶垫)",
            [
                PartSpec("12_pillar_cradle_pad_tpu.stl", qty=3),
                PartSpec("13_pillar_base_foot_pad_tpu.stl", qty=3),
                PartSpec("16_cooler_stand_foot_pad_tpu.stl", qty=1),
                PartSpec("17_desk_rocker_foot_tpu.stl", qty=2, rot_deg=(180.0, 0.0, 0.0)),  # flat face down!
            ],
            None,
        ),
        (
            "Plate5_PETG_18cm加高套件.3mf",
            "0-18cm 串联加高套件：兼容现有08/09/10/11/14/15/17，4柱通用 (19x4 + 20x12 + 21x4)",
            [
                PartSpec("19_pillar_ext_28mm.stl", qty=4),
                PartSpec("20_pillar_ext_56mm.stl", qty=12),
                PartSpec("21_pillar_screw_shaft_72mm.stl", qty=4),
            ],
            None,
        ),
    ]

    print(f"Exporting 3MF plates into {out_dir}:")
    infos = []
    for fname, title, specs, m_layout in plates:
        info = write_plate_3mf(out_dir / fname, specs, stl_dir, title, m_layout)
        infos.append(info)
        sz_kb = (out_dir / fname).stat().st_size / 1024.0
        print(f"  {fname:<36} {info['count']:2d} items | {info['span_x']:5.1f} x {info['span_y']:5.1f} x {info['max_z']:5.1f} mm | {sz_kb:6.1f} KB | OK")

    render_plates_overview(infos, Path("/home/NekoMiao/.gemini/antigravity/brain/0523c005-e3f1-40de-adae-6a7673cbf217/plates_3mf_preview_v2.png"))


if __name__ == "__main__":
    main()
