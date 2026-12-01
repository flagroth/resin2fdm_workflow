"""
Assemble an OrcaSlicer-ready 3MF from exported STL parts.

The paid Resin2FDM add-on can export a 3MF with slicer settings already inside
it. The free one exports two plain STLs and nothing else — no project settings,
no per-object overrides — so the supports would print at the miniature's layer
height and the plate would open with whatever profile the slicer happened to
have selected.

This module closes that gap: given the miniature and supports as STLs plus a
complete project config, it writes the 3MF that the paid add-on would have. It
is also the fallback whenever the enhanced export is unavailable for any other
reason, so every route through the tool ends at the same kind of file.

Only the simple 3MF layout is written — both objects inline in one model part,
no production extension — which is what a slicer produces when it is not
splitting objects across files, and what every 3MF reader handles.
"""

import os
import struct
import xml.sax.saxutils as saxutils
import zipfile

CORE_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
REL_TYPE = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"

# What Resin2FDM's own 3MF puts on the supports object. Supports are scaffolding:
# thick layers, two walls, and one flat speed so the slicer does not slow down
# for quality it does not need. The layer height is filled in per run.
SUPPORT_OVERRIDES = {
    "wall_loops": "2",
    "sparse_infill_speed": "50",
    "inner_wall_speed": "50",
    "outer_wall_speed": "50",
    "gap_infill_speed": "50",
    "internal_solid_infill_speed": "50",
    "top_surface_speed": "50",
    "support_speed": "50",
    "support_interface_speed": "50",
    "minimum_sparse_infill_area": "0",
}

IDENTITY = "1 0 0 0 1 0 0 0 1 0 0 0"


class BuildError(Exception):
    """Raised when a 3MF cannot be assembled."""


# ---------------------------------------------------------------------------
# STL reading
# ---------------------------------------------------------------------------

def _is_ascii_stl(path):
    with open(path, "rb") as fh:
        head = fh.read(5)
    if head[:5] != b"solid":
        return False
    # A binary STL may still begin with "solid" in its header, so confirm with
    # the size the triangle count implies.
    with open(path, "rb") as fh:
        fh.seek(80)
        raw = fh.read(4)
    if len(raw) < 4:
        return True
    count = struct.unpack("<I", raw)[0]
    return os.path.getsize(path) != 84 + count * 50


def read_stl(path):
    """Return (vertices, triangles) with vertices deduplicated.

    vertices is a flat list of (x, y, z) tuples; triangles a list of index
    triples.
    """
    if not os.path.isfile(path):
        raise BuildError(f"Missing exported part: {path}")

    vertices = []
    triangles = []
    index_of = {}

    def add(point):
        key = point
        found = index_of.get(key)
        if found is None:
            found = len(vertices)
            index_of[key] = found
            vertices.append(point)
        return found

    if _is_ascii_stl(path):
        current = []
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) == 4 and parts[0] == "vertex":
                    current.append(add((float(parts[1]), float(parts[2]), float(parts[3]))))
                    if len(current) == 3:
                        triangles.append(tuple(current))
                        current = []
    else:
        with open(path, "rb") as fh:
            fh.seek(80)
            count = struct.unpack("<I", fh.read(4))[0]
            payload = fh.read(count * 50)
            if len(payload) < count * 50:
                raise BuildError(f"{os.path.basename(path)} is truncated.")
            unpack = struct.Struct("<12fH").unpack_from
            for i in range(count):
                values = unpack(payload, i * 50)
                triangles.append((
                    add((values[3], values[4], values[5])),
                    add((values[6], values[7], values[8])),
                    add((values[9], values[10], values[11])),
                ))

    if not triangles:
        raise BuildError(f"{os.path.basename(path)} contains no triangles.")
    return vertices, triangles


# ---------------------------------------------------------------------------
# 3MF writing
# ---------------------------------------------------------------------------

def _number(value):
    """Compact decimal — 3MF wants plain notation, not 1e-05."""
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def _mesh_chunks(vertices, triangles):
    """Yield the XML for one mesh in pieces, so a big model never sits in RAM."""
    yield "<mesh><vertices>"
    batch = []
    for x, y, z in vertices:
        batch.append(f'<vertex x="{_number(x)}" y="{_number(y)}" z="{_number(z)}"/>')
        if len(batch) >= 4096:
            yield "".join(batch)
            batch = []
    if batch:
        yield "".join(batch)

    yield "</vertices><triangles>"
    batch = []
    for a, b, c in triangles:
        batch.append(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>')
        if len(batch) >= 4096:
            yield "".join(batch)
            batch = []
    if batch:
        yield "".join(batch)
    yield "</triangles></mesh>"


def _model_settings(parts):
    """The per-object override block Orca reads back as object settings."""
    out = ["<?xml version='1.0' encoding='utf-8'?>", "<config>"]
    for index, part in enumerate(parts, start=1):
        name = saxutils.quoteattr(part["name"])
        out.append(f'<object id="{index}">')
        out.append(f'<metadata key="name" value={name}/>')
        out.append('<metadata key="extruder" value="1"/>')
        for key, value in (part.get("overrides") or {}).items():
            out.append(f'<metadata key="{key}" value={saxutils.quoteattr(str(value))}/>')
        out.append(f'<part id="{index}" subtype="normal_part">')
        out.append(f'<metadata key="name" value={name}/>')
        out.append(f'<metadata key="matrix" value="{IDENTITY}"/>')
        out.append("</part></object>")

    out.append('<plate><metadata key="plater_id" value="1"/>'
               '<metadata key="plater_name" value=""/>'
               '<metadata key="locked" value="false"/>')
    for index in range(1, len(parts) + 1):
        out.append(f'<model_instance><metadata key="object_id" value="{index}"/>'
                   f'<metadata key="instance_id" value="0"/>'
                   f'<metadata key="identify_id" value="{index}"/></model_instance>')
    out.append("</plate></config>")
    return "".join(out)


def build(output_path, parts, project_settings, title=None):
    """Write a 3MF containing *parts*, with *project_settings* embedded.

    parts is a list of dicts: ``{"name": str, "stl": path, "overrides": dict}``.
    The order is the object order in the slicer.
    """
    import json

    if not parts:
        raise BuildError("Nothing to put in the 3MF.")

    meshes = [read_stl(part["stl"]) for part in parts]
    title = title or parts[0]["name"]

    os.makedirs(os.path.dirname(os.path.abspath(output_path)) or ".", exist_ok=True)
    temp_path = output_path + ".tmp"

    try:
        with zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            archive.writestr("[Content_Types].xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
                '<Default Extension="png" ContentType="image/png"/>'
                '<Default Extension="config" ContentType="application/xml"/>'
                "</Types>")

            archive.writestr("_rels/.rels",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rel0" Target="/3D/3dmodel.model" Type="{REL_TYPE}"/>'
                "</Relationships>")

            # The model part is streamed: a detailed miniature runs to tens of
            # megabytes of XML, which there is no reason to hold in memory.
            info = zipfile.ZipInfo("3D/3dmodel.model")
            info.compress_type = zipfile.ZIP_DEFLATED
            with archive.open(info, "w") as stream:
                def write(text):
                    stream.write(text.encode("utf-8"))

                write('<?xml version="1.0" encoding="UTF-8"?>'
                      f'<model unit="millimeter" xml:lang="en-US" xmlns="{CORE_NS}">'
                      '<metadata name="Application">Resin2FDM Workflow</metadata>'
                      f'<metadata name="Title">{saxutils.escape(title)}</metadata>'
                      "<resources>")
                for index, (vertices, triangles) in enumerate(meshes, start=1):
                    write(f'<object id="{index}" type="model">')
                    for chunk in _mesh_chunks(vertices, triangles):
                        write(chunk)
                    write("</object>")
                write("</resources><build>")
                for index in range(1, len(parts) + 1):
                    write(f'<item objectid="{index}" transform="{IDENTITY}" printable="1"/>')
                write("</build></model>")

            archive.writestr("Metadata/model_settings.config", _model_settings(parts))
            archive.writestr(
                "Metadata/project_settings.config",
                json.dumps(project_settings, indent=4, ensure_ascii=False))

        os.replace(temp_path, output_path)
    except Exception as exc:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        if isinstance(exc, BuildError):
            raise
        raise BuildError(f"Could not write {os.path.basename(output_path)}: {exc}") from exc

    return output_path


def support_overrides(layer_height):
    """Per-object settings for the supports object at a given layer height."""
    overrides = dict(SUPPORT_OVERRIDES)
    if layer_height:
        overrides["layer_height"] = str(layer_height)
    return overrides
