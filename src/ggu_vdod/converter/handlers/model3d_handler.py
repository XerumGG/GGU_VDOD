"""3D model format handler: lazy trimesh, pure-Python Blockbench .bbmodel->.obj, optional assimp CLI."""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from ggu_vdod.converter.handlers.base import BaseFormatHandler
from ggu_vdod.converter.models import ConversionContext, ConversionEdge

_TRIMESH_FORMATS = ("stl", "obj", "ply", "glb", "gltf", "3mf", "dae")
_ASSIMP_TARGETS = ("obj", "stl", "ply", "glb", "gltf", "dae")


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


def _bbmodel_to_obj(src_path: Path, dst_path: Path) -> Path:
    """Convert Blockbench .bbmodel JSON cuboids into a Wavefront .obj mesh."""
    data: dict[str, Any] = json.loads(src_path.read_text(encoding="utf-8-sig"))
    elements = data.get("elements") or []
    if not isinstance(elements, list):
        raise RuntimeError("Invalid .bbmodel: 'elements' must be a list")

    lines: list[str] = [f"# Exported from {src_path.name} (Blockbench bbmodel)"]
    v_offset = 1
    face_quads = (
        (0, 1, 2, 3),  # bottom (-Y)
        (4, 5, 6, 7),  # top (+Y)
        (0, 1, 5, 4),  # front (-Z)
        (2, 3, 7, 6),  # back (+Z)
        (0, 3, 7, 4),  # left (-X)
        (1, 2, 6, 5),  # right (+X)
    )

    for idx, elem in enumerate(elements):
        if not isinstance(elem, dict):
            continue
        p_from = elem.get("from")
        p_to = elem.get("to")
        if not (isinstance(p_from, list) and len(p_from) == 3 and isinstance(p_to, list) and len(p_to) == 3):
            continue

        x1, y1, z1 = (float(v) for v in p_from)
        x2, y2, z2 = (float(v) for v in p_to)
        origin_raw = elem.get("origin") or [0.0, 0.0, 0.0]
        rot_raw = elem.get("rotation") or [0.0, 0.0, 0.0]
        origin = (float(origin_raw[0]), float(origin_raw[1]), float(origin_raw[2]))
        rot = (float(rot_raw[0]), float(rot_raw[1]), float(rot_raw[2]))

        name = str(elem.get("name") or f"element_{idx}").replace(" ", "_")
        lines.append(f"o {name}")

        corners = [
            (x1, y1, z1),
            (x2, y1, z1),
            (x2, y1, z2),
            (x1, y1, z2),
            (x1, y2, z1),
            (x2, y2, z1),
            (x2, y2, z2),
            (x1, y2, z2),
        ]
        for c in corners:
            rx, ry, rz = _rotate_point(c, origin, rot)
            lines.append(f"v {rx:.6f} {ry:.6f} {rz:.6f}")

        for a, b, c, d in face_quads:
            lines.append(f"f {v_offset + a} {v_offset + b} {v_offset + c} {v_offset + d}")
        v_offset += 8

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    dst_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dst_path


class Model3DHandler(BaseFormatHandler):
    """3D mesh converter using lazy trimesh, pure-Python .bbmodel->.obj, and optional assimp CLI."""

    id: str = "model3d"
    priority: int = 50

    def is_available(self) -> bool:
        return True  # .bbmodel -> .obj is pure Python and always available.

    def discover_edges(self, registry) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = [
            ConversionEdge(src="bbmodel", dst="obj", handler_id=self.id, cost=1.0),
        ]
        if _has_module("trimesh"):
            for src in _TRIMESH_FORMATS:
                for dst in _TRIMESH_FORMATS:
                    if src != dst:
                        edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=1.1))
        if shutil.which("assimp"):
            for ext in _ASSIMP_TARGETS:
                edges.append(ConversionEdge(src="fbx", dst=ext, handler_id=self.id, cost=1.3))
                edges.append(ConversionEdge(src=ext, dst="fbx", handler_id=self.id, cost=1.3))
        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        src_ext = _norm(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = _norm(ctx.dst_ext or ctx.dst_path.suffix)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        if src_ext == "bbmodel" and dst_ext == "obj":
            out = _bbmodel_to_obj(ctx.src_path, ctx.dst_path)
            if ctx.progress_cb is not None:
                ctx.progress_cb(100)
            return out

        if src_ext == "fbx" or dst_ext == "fbx":
            assimp_exe = ctx.options.get("assimp_path") or shutil.which("assimp")
            if not assimp_exe:
                raise RuntimeError("assimp CLI is not available for .fbx conversion")
            return self._convert_assimp(str(assimp_exe), ctx)

        if src_ext in _TRIMESH_FORMATS and dst_ext in _TRIMESH_FORMATS:
            if not _has_module("trimesh"):
                raise RuntimeError("trimesh is not installed")
            return self._convert_trimesh(ctx, src_ext, dst_ext)

        raise RuntimeError(f"Unsupported 3D model conversion: {src_ext} -> {dst_ext}")

    def _convert_trimesh(self, ctx: ConversionContext, src_ext: str, dst_ext: str) -> Path:
        import trimesh

        mesh = trimesh.load(str(ctx.src_path), file_type=src_ext)
        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
            raise RuntimeError("Conversion cancelled")
        mesh.export(str(ctx.dst_path), file_type=dst_ext)
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path

    def _convert_assimp(self, assimp_exe: str, ctx: ConversionContext) -> Path:
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            [assimp_exe, "export", str(ctx.src_path), str(ctx.dst_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )
        stdout, stderr = proc.communicate(timeout=120.0)
        if proc.returncode != 0:
            detail = (stderr or stdout or f"exit code {proc.returncode}").strip()
            raise RuntimeError(f"assimp failed: {detail}")
        if ctx.progress_cb is not None:
            ctx.progress_cb(100)
        return ctx.dst_path
