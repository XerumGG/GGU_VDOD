"""3D model format handler: pure-Python OBJ/STL/PLY/OFF/GLTF/GLB/BBMODEL/XYZ mesh engine + optional trimesh & assimp CLI."""

from __future__ import annotations

import base64
import importlib.util
import json
import math
from pathlib import Path
import shutil
import struct
from typing import Any

from ggu_vdod.converter.handlers.base import BaseFormatHandler, run_cancellable_cli
from ggu_vdod.converter.models import ConversionContext, ConversionEdge, ConversionError

_PURE_MESH_FORMATS = ("obj", "stl", "ply", "off", "gltf", "glb")
_TRIMESH_EXTRA_FORMATS = ("3mf", "dae")
_TRIMESH_ALL_FORMATS = _PURE_MESH_FORMATS + _TRIMESH_EXTRA_FORMATS
_ASSIMP_TARGETS = ("obj", "stl", "ply", "glb", "gltf", "dae", "off")


def _norm(ext: str) -> str:
    return ext.strip().lstrip(".").lower()


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _rotate_point(
    pt: tuple[float, float, float],
    origin: tuple[float, float, float],
    rot_deg: tuple[float, float, float],
) -> tuple[float, float, float]:
    rx, ry, rz = (math.radians(a) for a in rot_deg)
    x, y, z = pt[0] - origin[0], pt[1] - origin[1], pt[2] - origin[2]

    if rx:
        cx, sx = math.cos(rx), math.sin(rx)
        y, z = y * cx - z * sx, y * sx + z * cx
    if ry:
        cy, sy = math.cos(ry), math.sin(ry)
        x, z = x * cy + z * sy, -x * sy + z * cy
    if rz:
        cz, sz = math.cos(rz), math.sin(rz)
        x, y = x * cz - y * sz, x * sz + y * cz

    return (x + origin[0], y + origin[1], z + origin[2])


def _face_normal(
    v0: tuple[float, float, float],
    v1: tuple[float, float, float],
    v2: tuple[float, float, float],
) -> tuple[float, float, float]:
    ux, uy, uz = v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2]
    vx, vy, vz = v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2]
    nx = uy * vz - uz * vy
    ny = uz * vx - ux * vz
    nz = ux * vy - uy * vx
    mag = math.sqrt(nx * nx + ny * ny + nz * nz)
    if mag > 1e-12:
        return (nx / mag, ny / mag, nz / mag)
    return (0.0, 0.0, 1.0)


def _triangulate(face: list[int]) -> list[tuple[int, int, int]]:
    if len(face) < 3:
        return []
    return [(face[0], face[i], face[i + 1]) for i in range(1, len(face) - 1)]


# ---------------------------------------------------------------------------
# Pure-Python Mesh Readers -> (vertices: list[tuple3], triangles: list[tuple3])
# ---------------------------------------------------------------------------


def _read_obj(path: Path) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    verts: list[tuple[float, float, float]] = []
    tris: list[tuple[int, int, int]] = []
    for raw_ln in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        s = raw_ln.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if parts[0] == "v" and len(parts) >= 4:
            verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
        elif parts[0] == "f" and len(parts) >= 4:
            idxs: list[int] = []
            for tok in parts[1:]:
                vi = int(tok.split("/")[0])
                idxs.append(vi - 1 if vi > 0 else len(verts) + vi)
            tris.extend(_triangulate(idxs))
    return verts, tris


def _read_stl(path: Path) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    raw = path.read_bytes()
    is_binary = False
    if len(raw) >= 84:
        tri_count = struct.unpack("<I", raw[80:84])[0]
        if 84 + tri_count * 50 == len(raw):
            is_binary = True

    verts: list[tuple[float, float, float]] = []
    vert_map: dict[tuple[float, float, float], int] = {}
    tris: list[tuple[int, int, int]] = []

    def _add_v(pt: tuple[float, float, float]) -> int:
        key = (round(pt[0], 6), round(pt[1], 6), round(pt[2], 6))
        idx = vert_map.get(key)
        if idx is None:
            idx = len(verts)
            vert_map[key] = idx
            verts.append(pt)
        return idx

    if is_binary:
        tri_count = struct.unpack("<I", raw[80:84])[0]
        for i in range(tri_count):
            off = 84 + i * 50
            vals = struct.unpack("<12f", raw[off : off + 48])
            a = _add_v((vals[3], vals[4], vals[5]))
            b = _add_v((vals[6], vals[7], vals[8]))
            c = _add_v((vals[9], vals[10], vals[11]))
            tris.append((a, b, c))
        return verts, tris

    # ASCII STL
    cur_tri: list[int] = []
    for ln in raw.decode("utf-8", errors="replace").splitlines():
        s = ln.strip()
        if s.lower().startswith("vertex "):
            parts = s.split()
            if len(parts) >= 4:
                cur_tri.append(_add_v((float(parts[1]), float(parts[2]), float(parts[3]))))
                if len(cur_tri) == 3:
                    tris.append((cur_tri[0], cur_tri[1], cur_tri[2]))
                    cur_tri = []
    return verts, tris


def _read_off(path: Path) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    lines = [
        ln.strip()
        for ln in path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    if not lines:
        return [], []
    idx = 0
    if lines[0].upper().startswith("OFF"):
        rest = lines[0][3:].strip()
        if rest:
            counts = rest.split()
            idx = 1
        else:
            counts = lines[1].split()
            idx = 2
    else:
        counts = lines[0].split()
        idx = 1
    n_verts, n_faces = int(counts[0]), int(counts[1])
    verts: list[tuple[float, float, float]] = []
    for _ in range(n_verts):
        parts = lines[idx].split()
        verts.append((float(parts[0]), float(parts[1]), float(parts[2])))
        idx += 1
    tris: list[tuple[int, int, int]] = []
    for _ in range(n_faces):
        parts = lines[idx].split()
        cnt = int(parts[0])
        face = [int(parts[1 + k]) for k in range(cnt)]
        tris.extend(_triangulate(face))
        idx += 1
    return verts, tris


def _read_ply(path: Path) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    raw = path.read_bytes()
    marker = b"end_header\n"
    pos = raw.find(marker)
    if pos < 0:
        marker = b"end_header\r\n"
        pos = raw.find(marker)
    if pos < 0:
        raise RuntimeError("Invalid PLY: missing end_header")

    header_lines = raw[:pos].decode("ascii", errors="replace").splitlines()
    body = raw[pos + len(marker) :]
    fmt = "ascii"
    n_verts = 0
    n_faces = 0
    current_elem = ""
    vert_props: list[tuple[str, str]] = []
    face_count_type = "uchar"
    face_idx_type = "int"

    for ln in header_lines:
        parts = ln.strip().split()
        if not parts:
            continue
        if parts[0] == "format" and len(parts) >= 2:
            fmt = parts[1]
        elif parts[0] == "element" and len(parts) >= 3:
            current_elem = parts[1]
            if current_elem == "vertex":
                n_verts = int(parts[2])
            elif current_elem == "face":
                n_faces = int(parts[2])
        elif parts[0] == "property":
            if current_elem == "vertex" and len(parts) >= 3:
                vert_props.append((parts[1], parts[2]))
            elif current_elem == "face" and len(parts) >= 5 and parts[1] == "list":
                face_count_type = parts[2]
                face_idx_type = parts[3]

    verts: list[tuple[float, float, float]] = []
    tris: list[tuple[int, int, int]] = []

    if fmt == "ascii":
        body_lines = [ln.strip() for ln in body.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        prop_names = [name for _, name in vert_props]
        xi = prop_names.index("x") if "x" in prop_names else 0
        yi = prop_names.index("y") if "y" in prop_names else 1
        zi = prop_names.index("z") if "z" in prop_names else 2
        for i in range(min(n_verts, len(body_lines))):
            p = body_lines[i].split()
            verts.append((float(p[xi]), float(p[yi]), float(p[zi])))
        for i in range(n_verts, min(n_verts + n_faces, len(body_lines))):
            p = body_lines[i].split()
            cnt = int(p[0])
            face = [int(p[1 + k]) for k in range(cnt)]
            tris.extend(_triangulate(face))
        return verts, tris

    # Binary PLY (little or big endian)
    endian = "<" if "little" in fmt else ">"
    ply_types = {
        "char": ("b", 1), "int8": ("b", 1),
        "uchar": ("B", 1), "uint8": ("B", 1),
        "short": ("h", 2), "int16": ("h", 2),
        "ushort": ("H", 2), "uint16": ("H", 2),
        "int": ("i", 4), "int32": ("i", 4),
        "uint": ("I", 4), "uint32": ("I", 4),
        "float": ("f", 4), "float32": ("f", 4),
        "double": ("d", 8), "float64": ("d", 8),
    }
    v_fmt = endian + "".join(ply_types.get(t, ("f", 4))[0] for t, _ in vert_props)
    v_size = struct.calcsize(v_fmt)
    prop_names = [name for _, name in vert_props]
    xi = prop_names.index("x") if "x" in prop_names else 0
    yi = prop_names.index("y") if "y" in prop_names else 1
    zi = prop_names.index("z") if "z" in prop_names else 2

    off = 0
    for _ in range(n_verts):
        vals = struct.unpack_from(v_fmt, body, off)
        verts.append((float(vals[xi]), float(vals[yi]), float(vals[zi])))
        off += v_size

    cnt_code, cnt_sz = ply_types.get(face_count_type, ("B", 1))
    idx_code, idx_sz = ply_types.get(face_idx_type, ("i", 4))
    for _ in range(n_faces):
        cnt = struct.unpack_from(endian + cnt_code, body, off)[0]
        off += cnt_sz
        face = list(struct.unpack_from(f"{endian}{cnt}{idx_code}", body, off))
        off += cnt * idx_sz
        tris.extend(_triangulate(face))
    return verts, tris


def _read_gltf_or_glb(path: Path, ext: str) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    buffers_data: list[bytes] = []
    if ext == "glb":
        raw = path.read_bytes()
        if len(raw) < 20 or raw[:4] != b"glTF":
            raise RuntimeError("Invalid GLB magic header")
        json_len, json_type = struct.unpack("<II", raw[12:20])
        if json_type != 0x4E4F534A:
            raise RuntimeError("Invalid GLB JSON chunk")
        gltf = json.loads(raw[20 : 20 + json_len].decode("utf-8"))
        bin_pos = 20 + json_len
        if bin_pos + 8 <= len(raw):
            bin_len, bin_type = struct.unpack("<II", raw[bin_pos : bin_pos + 8])
            if bin_type == 0x004E4942:
                buffers_data.append(raw[bin_pos + 8 : bin_pos + 8 + bin_len])
    else:
        gltf = json.loads(path.read_text(encoding="utf-8-sig"))
        for buf in gltf.get("buffers") or []:
            uri = str(buf.get("uri") or "")
            if uri.startswith("data:") and "," in uri:
                buffers_data.append(base64.b64decode(uri.split(",", 1)[1]))
            elif uri:
                ref = path.parent / uri
                buffers_data.append(ref.read_bytes() if ref.is_file() else b"")
            else:
                buffers_data.append(b"")

    views = gltf.get("bufferViews") or []
    accessors = gltf.get("accessors") or []
    comp_map = {5120: ("b", 1), 5121: ("B", 1), 5122: ("h", 2), 5123: ("H", 2), 5125: ("I", 4), 5126: ("f", 4)}
    type_counts = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}

    def _read_accessor(acc_idx: int) -> list[Any]:
        acc = accessors[acc_idx]
        bv = views[acc["bufferView"]]
        blob = buffers_data[bv.get("buffer", 0)]
        base_off = int(bv.get("byteOffset", 0)) + int(acc.get("byteOffset", 0))
        code, c_sz = comp_map[acc["componentType"]]
        n_comp = type_counts[acc["type"]]
        stride = int(bv.get("byteStride") or (c_sz * n_comp))
        count = int(acc["count"])
        out: list[Any] = []
        for i in range(count):
            vals = struct.unpack_from(f"<{n_comp}{code}", blob, base_off + i * stride)
            out.append(vals[0] if n_comp == 1 else vals)
        return out

    verts: list[tuple[float, float, float]] = []
    tris: list[tuple[int, int, int]] = []
    for mesh in gltf.get("meshes") or []:
        for prim in mesh.get("primitives") or []:
            pos_acc = (prim.get("attributes") or {}).get("POSITION")
            if pos_acc is None:
                continue
            v_off = len(verts)
            pos_vals = _read_accessor(int(pos_acc))
            verts.extend((float(p[0]), float(p[1]), float(p[2])) for p in pos_vals)
            if "indices" in prim:
                idxs = [int(x) + v_off for x in _read_accessor(int(prim["indices"]))]
            else:
                idxs = list(range(v_off, v_off + len(pos_vals)))
            for i in range(0, len(idxs) - 2, 3):
                tris.append((idxs[i], idxs[i + 1], idxs[i + 2]))
    return verts, tris


def _read_bbmodel(path: Path) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8-sig"))
    elements = data.get("elements") or []
    if not isinstance(elements, list):
        raise RuntimeError("Invalid .bbmodel: 'elements' must be a list")

    verts: list[tuple[float, float, float]] = []
    tris: list[tuple[int, int, int]] = []
    face_quads = (
        (0, 1, 2, 3), (4, 5, 6, 7), (0, 1, 5, 4),
        (2, 3, 7, 6), (0, 3, 7, 4), (1, 2, 6, 5),
    )
    for elem in elements:
        if not isinstance(elem, dict):
            continue
        p_from, p_to = elem.get("from"), elem.get("to")
        if not (isinstance(p_from, list) and len(p_from) == 3 and isinstance(p_to, list) and len(p_to) == 3):
            continue
        x1, y1, z1 = (float(v) for v in p_from)
        x2, y2, z2 = (float(v) for v in p_to)
        origin_raw = elem.get("origin") or [0.0, 0.0, 0.0]
        rot_raw = elem.get("rotation") or [0.0, 0.0, 0.0]
        origin = (float(origin_raw[0]), float(origin_raw[1]), float(origin_raw[2]))
        rot = (float(rot_raw[0]), float(rot_raw[1]), float(rot_raw[2]))
        v_off = len(verts)
        corners = [
            (x1, y1, z1), (x2, y1, z1), (x2, y1, z2), (x1, y1, z2),
            (x1, y2, z1), (x2, y2, z1), (x2, y2, z2), (x1, y2, z2),
        ]
        for c in corners:
            verts.append(_rotate_point(c, origin, rot))
        for a, b, c, d in face_quads:
            tris.append((v_off + a, v_off + b, v_off + c))
            tris.append((v_off + a, v_off + c, v_off + d))
    return verts, tris


def _read_xyz(path: Path) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    verts: list[tuple[float, float, float]] = []
    for ln in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        parts = ln.strip().split()
        if len(parts) >= 3:
            try:
                verts.append((float(parts[0]), float(parts[1]), float(parts[2])))
            except ValueError:
                continue
    return verts, []


# ---------------------------------------------------------------------------
# Pure-Python Mesh Writers
# ---------------------------------------------------------------------------


def _write_obj(dst: Path, verts: list[tuple[float, float, float]], tris: list[tuple[int, int, int]]) -> Path:
    lines = ["# Exported by AMEBA Universal Converter"]
    for x, y, z in verts:
        lines.append(f"v {x:.6f} {y:.6f} {z:.6f}")
    for a, b, c in tris:
        lines.append(f"f {a + 1} {b + 1} {c + 1}")
    dst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dst


def _write_stl_binary(dst: Path, verts: list[tuple[float, float, float]], tris: list[tuple[int, int, int]]) -> Path:
    if not tris:
        dst.unlink(missing_ok=True)
        raise ConversionError(
            "Point-cloud input contains 0 faces/triangles and cannot be exported directly to a triangle-mesh STL without surface reconstruction."
        )
    header = b"AMEBA Universal Converter Binary STL".ljust(80, b"\x00")
    buf = bytearray(header)
    buf.extend(struct.pack("<I", len(tris)))
    for a, b, c in tris:
        v0, v1, v2 = verts[a], verts[b], verts[c]
        n = _face_normal(v0, v1, v2)
        buf.extend(struct.pack("<12fH", n[0], n[1], n[2], v0[0], v0[1], v0[2], v1[0], v1[1], v1[2], v2[0], v2[1], v2[2], 0))
    dst.write_bytes(bytes(buf))
    return dst


def _write_ply_ascii(dst: Path, verts: list[tuple[float, float, float]], tris: list[tuple[int, int, int]]) -> Path:
    lines = [
        "ply",
        "format ascii 1.0",
        f"element vertex {len(verts)}",
        "property float x",
        "property float y",
        "property float z",
        f"element face {len(tris)}",
        "property list uchar int vertex_indices",
        "end_header",
    ]
    for x, y, z in verts:
        lines.append(f"{x:.6f} {y:.6f} {z:.6f}")
    for a, b, c in tris:
        lines.append(f"3 {a} {b} {c}")
    dst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dst


def _write_off(dst: Path, verts: list[tuple[float, float, float]], tris: list[tuple[int, int, int]]) -> Path:
    lines = ["OFF", f"{len(verts)} {len(tris)} 0"]
    for x, y, z in verts:
        lines.append(f"{x:.6f} {y:.6f} {z:.6f}")
    for a, b, c in tris:
        lines.append(f"3 {a} {b} {c}")
    dst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dst


def _build_gltf_payload(
    verts: list[tuple[float, float, float]],
    tris: list[tuple[int, int, int]],
) -> tuple[dict[str, Any], bytes]:
    pos_bytes = bytearray()
    for x, y, z in verts:
        pos_bytes.extend(struct.pack("<3f", x, y, z))
    idx_bytes = bytearray()
    for a, b, c in tris:
        idx_bytes.extend(struct.pack("<3I", a, b, c))
    while len(pos_bytes) % 4:
        pos_bytes.append(0)
    idx_offset = len(pos_bytes)
    bin_blob = bytes(pos_bytes) + bytes(idx_bytes)
    while len(bin_blob) % 4:
        bin_blob += b"\x00"

    if verts:
        xs = [v[0] for v in verts]
        ys = [v[1] for v in verts]
        zs = [v[2] for v in verts]
        vmin, vmax = [min(xs), min(ys), min(zs)], [max(xs), max(ys), max(zs)]
    else:
        vmin, vmax = [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]

    gltf: dict[str, Any] = {
        "asset": {"version": "2.0", "generator": "AMEBA Universal Converter"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1, "mode": 4}]}],
        "buffers": [{"byteLength": len(bin_blob)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(verts) * 12, "target": 34962},
            {"buffer": 0, "byteOffset": idx_offset, "byteLength": len(tris) * 12, "target": 34963},
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": len(verts),
                "type": "VEC3",
                "min": vmin,
                "max": vmax,
            },
            {
                "bufferView": 1,
                "componentType": 5125,
                "count": len(tris) * 3,
                "type": "SCALAR",
            },
        ],
    }
    return gltf, bin_blob


def _write_gltf(dst: Path, verts: list[tuple[float, float, float]], tris: list[tuple[int, int, int]]) -> Path:
    gltf, bin_blob = _build_gltf_payload(verts, tris)
    gltf["buffers"][0]["uri"] = "data:application/octet-stream;base64," + base64.b64encode(bin_blob).decode("ascii")
    dst.write_text(json.dumps(gltf, indent=2) + "\n", encoding="utf-8")
    return dst


def _write_glb(dst: Path, verts: list[tuple[float, float, float]], tris: list[tuple[int, int, int]]) -> Path:
    gltf, bin_blob = _build_gltf_payload(verts, tris)
    json_bytes = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
    while len(json_bytes) % 4:
        json_bytes += b" "
    total_len = 12 + 8 + len(json_bytes) + 8 + len(bin_blob)
    header = struct.pack("<4sII", b"glTF", 2, total_len)
    json_chunk = struct.pack("<II", len(json_bytes), 0x4E4F534A) + json_bytes
    bin_chunk = struct.pack("<II", len(bin_blob), 0x004E4942) + bin_blob
    dst.write_bytes(header + json_chunk + bin_chunk)
    return dst


class Model3DHandler(BaseFormatHandler):
    """3D mesh converter: pure-Python OBJ/STL/PLY/OFF/GLTF/GLB/BBMODEL/XYZ + optional trimesh & assimp CLI."""

    id: str = "model3d"
    priority: int = 50

    def is_available(self) -> bool:
        return True

    def discover_edges(self, registry) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        seen: set[tuple[str, str]] = set()

        def _add(src: str, dst: str, cost: float, *, is_lossless: bool = False) -> None:
            if src == dst or (src, dst) in seen:
                return
            seen.add((src, dst))
            edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=cost, is_lossless=is_lossless))

        # Pure-Python mesh matrix works 100% out of the box!
        for src in _PURE_MESH_FORMATS:
            for dst in _PURE_MESH_FORMATS:
                _add(src, dst, 1.1)
        for dst in _PURE_MESH_FORMATS:
            _add("bbmodel", dst, 1.0)
        for dst in ("ply", "obj"):
            _add("xyz", dst, 1.1)

        if _has_module("trimesh"):
            for src in _TRIMESH_ALL_FORMATS:
                for dst in _TRIMESH_ALL_FORMATS:
                    _add(src, dst, 1.05)

        if shutil.which("assimp"):
            for ext in _ASSIMP_TARGETS:
                _add("fbx", ext, 1.3)
                _add(ext, "fbx", 1.3)
                for other in _ASSIMP_TARGETS:
                    _add(ext, other, 1.4)

        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        if src_ext == "fbx" or dst_ext == "fbx":
            assimp_exe = ctx.options.get("assimp_path") or shutil.which("assimp")
            if not assimp_exe:
                raise RuntimeError("assimp CLI is not available for .fbx conversion")
            return self._convert_assimp(str(assimp_exe), ctx)

        if (src_ext in _TRIMESH_EXTRA_FORMATS or dst_ext in _TRIMESH_EXTRA_FORMATS) and _has_module("trimesh"):
            return self._convert_trimesh(ctx, src_ext, dst_ext)

        if src_ext in (_PURE_MESH_FORMATS + ("bbmodel", "xyz")) and dst_ext in _PURE_MESH_FORMATS:
            if src_ext in _PURE_MESH_FORMATS and _has_module("trimesh") and src_ext not in ("off",) and dst_ext not in ("off",):
                try:
                    return self._convert_trimesh(ctx, src_ext, dst_ext)
                except Exception:
                    pass
            return self._convert_pure_python(ctx, src_ext, dst_ext)

        assimp_exe = ctx.options.get("assimp_path") or shutil.which("assimp")
        if assimp_exe:
            return self._convert_assimp(str(assimp_exe), ctx)

        raise RuntimeError(f"Unsupported 3D model conversion: {src_ext} -> {dst_ext}")

    def _convert_pure_python(self, ctx: ConversionContext, src_ext: str, dst_ext: str) -> Path:
        if src_ext == "obj":
            verts, tris = _read_obj(ctx.src_path)
        elif src_ext == "stl":
            verts, tris = _read_stl(ctx.src_path)
        elif src_ext == "ply":
            verts, tris = _read_ply(ctx.src_path)
        elif src_ext == "off":
            verts, tris = _read_off(ctx.src_path)
        elif src_ext in ("gltf", "glb"):
            verts, tris = _read_gltf_or_glb(ctx.src_path, src_ext)
        elif src_ext == "bbmodel":
            verts, tris = _read_bbmodel(ctx.src_path)
        elif src_ext == "xyz":
            verts, tris = _read_xyz(ctx.src_path)
        else:
            raise RuntimeError(f"Unsupported 3D mesh input: {src_ext}")

        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
            raise RuntimeError("Conversion cancelled")

        if dst_ext == "obj":
            out = _write_obj(ctx.dst_path, verts, tris)
        elif dst_ext == "stl":
            out = _write_stl_binary(ctx.dst_path, verts, tris)
        elif dst_ext == "ply":
            out = _write_ply_ascii(ctx.dst_path, verts, tris)
        elif dst_ext == "off":
            out = _write_off(ctx.dst_path, verts, tris)
        elif dst_ext == "gltf":
            out = _write_gltf(ctx.dst_path, verts, tris)
        elif dst_ext == "glb":
            out = _write_glb(ctx.dst_path, verts, tris)
        else:
            raise RuntimeError(f"Unsupported 3D mesh output: {dst_ext}")

        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return out

    def _convert_trimesh(self, ctx: ConversionContext, src_ext: str, dst_ext: str) -> Path:
        import trimesh

        mesh = trimesh.load(str(ctx.src_path), file_type=src_ext)
        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
            raise RuntimeError("Conversion cancelled")
        if dst_ext == "stl":
            faces = getattr(mesh, "faces", None)
            if faces is None or len(faces) == 0:
                ctx.dst_path.unlink(missing_ok=True)
                raise ConversionError(
                    "Point-cloud input contains 0 faces/triangles and cannot be exported directly to a triangle-mesh STL without surface reconstruction."
                )
        mesh.export(str(ctx.dst_path), file_type=dst_ext)
        if dst_ext == "stl" and ctx.dst_path.is_file():
            raw = ctx.dst_path.read_bytes()
            if len(raw) >= 84 and struct.unpack("<I", raw[80:84])[0] == 0:
                ctx.dst_path.unlink(missing_ok=True)
                raise ConversionError("Exported STL contains 0 triangles.")
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path

    def _convert_assimp(self, assimp_exe: str, ctx: ConversionContext) -> Path:
        opts = ctx.options or {}
        run_cancellable_cli(
            [assimp_exe, "export", str(ctx.src_path), str(ctx.dst_path)],
            cancel_event=ctx.cancel_event,
            timeout=120.0,
            error_prefix="assimp failed",
            register_process=opts.get("_register_process"),
            unregister_process=opts.get("_unregister_process"),
        )
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path
