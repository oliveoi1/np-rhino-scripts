#! python 3
"""
Export selected block instances to SketchUp (.skp) files.

One file per distinct product block. Nested Rhino blocks stay nested (as
SketchUp components); geometry is not exploded. Construction helpers and
insertion markers are left out of the file so they do not show in SketchUp.
Setup layers are not turned off for the write (that made SketchUp drop most
nested product geometry).

Materials: Physically Based finishes (NP-Maple, Plywood Edge, …) often keep
their wood maps only on the RenderMaterial / SimulatedMaterial side — classic
Material.FileName is empty even when the Materials panel shows grain. For the
write we extract those maps (child Filename, SimulatedMaterial, SaveAsImage),
stage a JPEG/PNG beside the .skp, and point both the classic bitmap slot and
PBR_BaseColor at that absolute file so Rhino's Export embeds them. Existing
safe JPEG/PNG links are kept. Unsafe formats are re-encoded to PNG when
possible; only truly unusable maps are cleared. Solids stay as a fallback.
Original materials in the Rhino file are restored after the write.

The origin of each file is the product's SKU insertion marker when it has one,
else the block insertion point. If a file with that name already exists, it is
overwritten after the new export succeeds.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile

import Rhino
import rhinoscriptsyntax as rs
import scriptcontext as sc
from System.Drawing import Color

SHARED_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
if SHARED_DIR not in sys.path:
    sys.path.insert(0, SHARED_DIR)

import np_product_export as product


TEMP_SUFFIX = "__npskp__"
TEMP_PATTERN = re.compile(r"__npskp__\d*$")
PARK_SUFFIX = "__nporig__"
INSERTION_MARKERS = set(["skuinsertionpt", "blkinsertionpt"])

# Formats SketchUp/Rhino Export reliably embed.
SAFE_TEXTURE_EXTENSIONS = set([".jpg", ".jpeg", ".png"])
# Formats that previously hard-crashed Rhino 8's SketchUp writer via OpenImageIO.
UNSAFE_TEXTURE_EXTENSIONS = set([".tif", ".tiff", ".hdr", ".exr", ".tx"])

# Packaged NP wood maps (Documents/NP Rhino Scripts/materials after Force Update).
KNOWN_MATERIAL_FILES = (
    (("maple",), "29_maple plywood texture-seamless.jpg"),
    (("plywood", "edge"), "plywood_edge.png"),
    (("plywoodedge",), "plywood_edge.png"),
)


def include_object(obj):
    """Keep nested product blocks and their geometry. Drop only construction
    helpers and insertion markers so SketchUp does not show setup clutter."""
    if isinstance(obj, Rhino.DocObjects.InstanceObject):
        child = obj.InstanceDefinition
        if child is None:
            return False
        name = (child.Name or "").lower()
        if name in INSERTION_MARKERS or name in product.HELPER_BLOCKS:
            return False
        layer = sc.doc.Layers[obj.Attributes.LayerIndex]
        layer_path = layer.FullPath if layer else ""
        parts = layer_path.lower().split("::")
        if any(p.startswith("np-construction") for p in parts):
            return False
        return True
    layer = sc.doc.Layers[obj.Attributes.LayerIndex]
    layer_path = layer.FullPath if layer else ""
    parts = layer_path.lower().split("::")
    return not any(p.startswith("np-construction") for p in parts)


def rename_definition(idef, new_name):
    if not sc.doc.InstanceDefinitions.Modify(idef, new_name, idef.Description or "", True):
        raise RuntimeError("Could not rename block {} to {}".format(idef.Name, new_name))


def texture_types():
    texture_type = Rhino.DocObjects.TextureType
    names = ("Bitmap", "Bump", "Transparency", "Opacity", "PBR_BaseColor",
             "PBR_Bump", "PBR_Displacement", "PBR_Metallic", "PBR_Roughness",
             "PBR_Opacity", "PBR_Emission", "Emap")
    found = []
    for name in names:
        value = getattr(texture_type, name, None)
        if value is not None and value not in found:
            found.append(value)
    return found


def color4f_to_drawing(color4f):
    try:
        return Color.FromArgb(
            max(0, min(255, int(round(color4f.A * 255)))),
            max(0, min(255, int(round(color4f.R * 255)))),
            max(0, min(255, int(round(color4f.G * 255)))),
            max(0, min(255, int(round(color4f.B * 255)))),
        )
    except Exception:
        return None


def material_solid_colour(mat):
    """Best solid colour for SketchUp: PBR base colour, else diffuse, else white."""
    try:
        pbr = mat.PhysicallyBased
        if pbr is not None:
            drawn = color4f_to_drawing(pbr.BaseColor)
            if drawn is not None:
                return drawn
    except Exception:
        pass
    try:
        rm = mat.RenderMaterial
        if rm is not None:
            sim = rm.SimulatedMaterial(Rhino.Render.RenderTexture.TextureGeneration.Allow)
            pbr = sim.PhysicallyBased
            if pbr is not None:
                drawn = color4f_to_drawing(pbr.BaseColor)
                if drawn is not None:
                    return drawn
            return sim.DiffuseColor
    except Exception:
        pass
    try:
        return mat.DiffuseColor
    except Exception:
        return Color.FromArgb(255, 220, 220, 220)


def materials_pack_dir():
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "materials"))


def document_search_dirs():
    dirs = []
    if sc.doc.Path:
        dirs.append(os.path.dirname(sc.doc.Path))
    try:
        working = Rhino.ApplicationSettings.FileSettings.WorkingFolder
        if working:
            dirs.append(working)
    except Exception:
        pass
    try:
        for path in Rhino.ApplicationSettings.FileSettings.GetSearchPaths() or []:
            if path:
                dirs.append(path)
    except Exception:
        pass
    pack = materials_pack_dir()
    if os.path.isdir(pack):
        dirs.append(pack)
    seen = set()
    ordered = []
    for folder in dirs:
        try:
            key = os.path.normcase(os.path.abspath(folder))
        except Exception:
            continue
        if key in seen or not os.path.isdir(folder):
            continue
        seen.add(key)
        ordered.append(folder)
    return ordered


def resolve_texture_path(filename):
    """Turn a Rhino texture link into an absolute file path when possible."""
    filename = (filename or "").strip().strip('"')
    if not filename:
        return None
    candidates = [filename, os.path.expanduser(filename)]
    for folder in document_search_dirs():
        candidates.append(os.path.join(folder, filename))
        candidates.append(os.path.join(folder, os.path.basename(filename)))
    try:
        found = sc.doc.FindFile(filename)
        if found:
            candidates.append(found)
    except Exception:
        pass
    for candidate in candidates:
        try:
            if candidate and os.path.isfile(candidate) and os.path.getsize(candidate) >= 32:
                return os.path.abspath(candidate)
        except OSError:
            continue
    return None


def texture_extension(path):
    return os.path.splitext(path or "")[1].lower()


def is_safe_texture(path):
    return texture_extension(path) in SAFE_TEXTURE_EXTENSIONS


def is_unsafe_texture(path):
    return texture_extension(path) in UNSAFE_TEXTURE_EXTENSIONS


def guess_packaged_texture(mat_name):
    """Map NP material names to the packaged maple / edge images."""
    raw = (mat_name or "").lower()
    compact = re.sub(r"[^a-z0-9]+", "", raw)
    spaced = re.sub(r"[_\-]+", " ", raw)
    pack = materials_pack_dir()
    if not os.path.isdir(pack):
        return None
    for keys, filename in KNOWN_MATERIAL_FILES:
        if len(keys) == 1:
            key = keys[0]
            if key in spaced or key in compact:
                path = os.path.join(pack, filename)
                if os.path.isfile(path):
                    return os.path.abspath(path)
        else:
            if all(k in spaced or k in compact for k in keys):
                path = os.path.join(pack, filename)
                if os.path.isfile(path):
                    return os.path.abspath(path)
    return None


def classic_texture_filename(mat, texture_type):
    try:
        texture = mat.GetTexture(texture_type)
    except Exception:
        texture = None
    if texture is None:
        return ""
    return (getattr(texture, "FileName", None) or "").strip()


def render_texture_filename(rt):
    """Filename from a Rhino.Render.RenderTexture, if it has one."""
    if rt is None:
        return ""
    for attr in ("Filename", "FileName"):
        try:
            value = getattr(rt, attr, None)
            if callable(value):
                value = value()
            value = (value or "").strip() if isinstance(value, str) or value is None else str(value).strip()
            if value:
                return value
        except Exception:
            pass
    try:
        for field in rt.Fields:
            try:
                key = (getattr(field, "Name", None) or "").lower()
            except Exception:
                continue
            if "filename" not in key and key not in ("file", "path"):
                continue
            try:
                value = field.GetValue()
            except Exception:
                continue
            text = (str(value) if value is not None else "").strip()
            if text and text.lower() not in ("none", "null"):
                return text
    except Exception:
        pass
    return ""


def save_render_texture_image(rt, dest_path):
    """Bake a RenderTexture to a PNG via SaveAsImage when no file path exists."""
    if rt is None or not dest_path:
        return None
    try:
        ok = rt.SaveAsImage(dest_path, 1024, 1024, 32)
        if ok and os.path.isfile(dest_path) and os.path.getsize(dest_path) >= 32:
            return dest_path
    except Exception:
        pass
    try:
        ok = rt.SaveAsImage(dest_path, 1024, 1024)
        if ok and os.path.isfile(dest_path) and os.path.getsize(dest_path) >= 32:
            return dest_path
    except Exception:
        pass
    return None


def iter_render_basecolor_textures(rm):
    """Yield RenderTexture objects that look like the colour / wood map."""
    if rm is None:
        return
    slots = getattr(Rhino.Render.RenderMaterial, "StandardChildSlots", None)
    slot_names = ("Diffuse", "PbrBaseColor", "PBR_BaseColor", "BaseColor", "Color")
    if slots is not None:
        for name in slot_names:
            slot = getattr(slots, name, None)
            if slot is None:
                continue
            try:
                child = rm.GetTextureFromUsage(slot)
            except Exception:
                child = None
            if child is not None:
                yield child
    for child_name in (
        "bitmap-texture",
        "pbr-base-color-texture",
        "base-color-texture",
        "diffuse-texture",
        "color-texture",
    ):
        try:
            child = rm.FindChild(child_name)
        except Exception:
            child = None
        if child is not None:
            yield child


def collect_basecolor_sources(mat):
    """Paths / RenderTextures that may hold the wood / colour map for SketchUp.

    Physically Based materials often leave classic Material.FileName empty while
    the map lives on RenderMaterial children or SimulatedMaterial.
    """
    sources = []  # list of ("path"|"render", value)
    seen_paths = set()
    seen_render = set()

    def add_path(path):
        path = (path or "").strip()
        if not path:
            return
        key = os.path.normcase(path)
        if key in seen_paths:
            return
        seen_paths.add(key)
        sources.append(("path", path))

    def add_render(rt):
        if rt is None:
            return
        try:
            key = id(rt)
        except Exception:
            key = rt
        if key in seen_render:
            return
        seen_render.add(key)
        sources.append(("render", rt))
        filename = render_texture_filename(rt)
        if filename:
            add_path(filename)

    tt = Rhino.DocObjects.TextureType
    for type_name in ("Bitmap", "PBR_BaseColor"):
        texture_type = getattr(tt, type_name, None)
        if texture_type is None:
            continue
        add_path(classic_texture_filename(mat, texture_type))

    rm = None
    try:
        rm = mat.RenderMaterial
    except Exception:
        rm = None

    if rm is not None:
        for child in iter_render_basecolor_textures(rm):
            add_render(child)
        try:
            sim = rm.SimulatedMaterial(Rhino.Render.RenderTexture.TextureGeneration.Allow)
        except Exception:
            sim = None
        if sim is not None:
            try:
                bitmap = sim.GetBitmapTexture()
                if bitmap is not None:
                    add_path(getattr(bitmap, "FileName", None) or "")
            except Exception:
                pass
            for type_name in ("Bitmap", "PBR_BaseColor"):
                texture_type = getattr(tt, type_name, None)
                if texture_type is None:
                    continue
                try:
                    texture = sim.GetTexture(texture_type)
                except Exception:
                    texture = None
                if texture is not None:
                    add_path(getattr(texture, "FileName", None) or "")
            try:
                pbr = sim.PhysicallyBased
            except Exception:
                pbr = None
            if pbr is not None:
                for type_name in ("PBR_BaseColor", "Bitmap"):
                    texture_type = getattr(tt, type_name, None)
                    if texture_type is None:
                        continue
                    try:
                        texture = pbr.GetTexture(texture_type)
                    except Exception:
                        texture = None
                    if texture is not None:
                        add_path(getattr(texture, "FileName", None) or "")

    guessed = guess_packaged_texture(getattr(mat, "Name", None))
    if guessed:
        add_path(guessed)

    return sources


def encode_texture_png(source_path, dest_png):
    """Re-encode any openable image to PNG (System.Drawing, then macOS sips)."""
    if not source_path or not dest_png:
        return None
    try:
        from System.Drawing import Bitmap
        from System.Drawing.Imaging import ImageFormat
        bitmap = Bitmap(source_path)
        try:
            if bitmap.Width > 0 and bitmap.Height > 0:
                bitmap.Save(dest_png, ImageFormat.Png)
                if os.path.isfile(dest_png) and os.path.getsize(dest_png) >= 32:
                    return dest_png
        finally:
            bitmap.Dispose()
    except Exception:
        pass

    if sys.platform == "darwin":
        try:
            result = subprocess.call(
                ["sips", "-s", "format", "png", source_path, "--out", dest_png],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result == 0 and os.path.isfile(dest_png) and os.path.getsize(dest_png) >= 32:
                return dest_png
        except Exception:
            pass
    return None


def stage_safe_texture(source_path, stage_dir, mat_index, tag):
    """Copy or re-encode a texture next to the staged .skp as JPEG/PNG."""
    if not source_path or not stage_dir:
        return None
    resolved = resolve_texture_path(source_path) if not os.path.isfile(source_path) else os.path.abspath(source_path)
    if not resolved:
        resolved = resolve_texture_path(source_path)
    if not resolved:
        return None

    ext = texture_extension(resolved)
    if is_safe_texture(resolved):
        dest = os.path.join(stage_dir, "mat{}_{}{}".format(mat_index, tag, ext))
        try:
            shutil.copy2(resolved, dest)
            if os.path.isfile(dest) and os.path.getsize(dest) >= 32:
                return dest
        except Exception:
            pass

    # Unsafe / odd formats — re-encode so OpenImageIO does not abort Export.
    dest_png = os.path.join(stage_dir, "mat{}_{}.png".format(mat_index, tag))
    encoded = encode_texture_png(resolved, dest_png)
    if encoded:
        return encoded
    return None


def stage_from_render_texture(rt, stage_dir, mat_index, tag):
    filename = render_texture_filename(rt)
    if filename:
        staged = stage_safe_texture(filename, stage_dir, mat_index, tag)
        if staged:
            return staged
    dest_png = os.path.join(stage_dir, "mat{}_{}_bake.png".format(mat_index, tag))
    return save_render_texture_image(rt, dest_png)


def extract_basecolor_file(mat, stage_dir, mat_index):
    """Return an absolute JPEG/PNG path for this material's colour map, or None."""
    for kind, value in collect_basecolor_sources(mat):
        if kind == "path":
            staged = stage_safe_texture(value, stage_dir, mat_index, "base")
            if staged:
                return staged
        elif kind == "render":
            staged = stage_from_render_texture(value, stage_dir, mat_index, "base")
            if staged:
                return staged
    return None


def set_material_file_texture(mat, texture_type, path):
    texture = Rhino.DocObjects.Texture()
    if path:
        texture.FileName = path
    try:
        return bool(mat.SetTexture(texture, texture_type))
    except Exception:
        return False


def apply_basecolor_to_sketchup_slots(mat, path):
    """Point classic bitmap + PBR_BaseColor at the staged colour map."""
    ok = False
    try:
        if mat.SetBitmapTexture(path):
            ok = True
    except Exception:
        pass
    pbr_type = getattr(Rhino.DocObjects.TextureType, "PBR_BaseColor", None)
    if pbr_type is not None:
        if set_material_file_texture(mat, pbr_type, path):
            ok = True
    bitmap_type = getattr(Rhino.DocObjects.TextureType, "Bitmap", None)
    if bitmap_type is not None and not ok:
        if set_material_file_texture(mat, bitmap_type, path):
            ok = True
    return ok


def snapshot_material(mat):
    """Capture diffuse + every file texture so we can restore after the write."""
    textures = []
    for texture_type in texture_types():
        filename = classic_texture_filename(mat, texture_type)
        textures.append((texture_type, filename))
    return {
        "diffuse": mat.DiffuseColor,
        "textures": textures,
    }


def restore_material(mat, snapshot):
    try:
        mat.DiffuseColor = snapshot["diffuse"]
    except Exception:
        pass
    for texture_type, filename in snapshot["textures"]:
        texture = Rhino.DocObjects.Texture()
        if filename:
            texture.FileName = filename
        try:
            mat.SetTexture(texture, texture_type)
        except Exception:
            pass


def clear_all_file_textures(mat):
    cleared = 0
    for texture_type in texture_types():
        filename = classic_texture_filename(mat, texture_type)
        if not filename:
            continue
        if set_material_file_texture(mat, texture_type, ""):
            cleared += 1
    return cleared


def with_textures_prepared(export_path, callback):
    """Extract PBR/RenderMaterial maps into staged JPEG/PNG files for Export.

    Classic Material.FileName is often empty for Physically Based finishes even
    when the panel shows wood grain. We pull the real map, stage it beside the
    .skp, and set bitmap + PBR_BaseColor before writing. Materials restore after.
    """
    backups = []
    types = texture_types()
    stage_dir = os.path.dirname(export_path) if export_path else None
    tex_dir = None
    prepared = 0
    cleared = 0
    extracted = 0
    baked_solid = 0
    try:
        if stage_dir and os.path.isdir(stage_dir):
            tex_dir = tempfile.mkdtemp(prefix=".np-skp-tex-", dir=stage_dir)
        elif stage_dir:
            try:
                os.makedirs(stage_dir)
                tex_dir = tempfile.mkdtemp(prefix=".np-skp-tex-", dir=stage_dir)
            except Exception:
                tex_dir = tempfile.mkdtemp(prefix=".np-skp-tex-")
        else:
            tex_dir = tempfile.mkdtemp(prefix=".np-skp-tex-")

        for index in range(sc.doc.Materials.Count):
            mat = sc.doc.Materials[index]
            if mat is None:
                continue
            snap = snapshot_material(mat)
            backups.append((index, snap))

            try:
                mat.DiffuseColor = material_solid_colour(mat)
            except Exception:
                pass

            base_path = extract_basecolor_file(mat, tex_dir, index)
            base_types = set()
            for type_name in ("Bitmap", "PBR_BaseColor"):
                texture_type = getattr(Rhino.DocObjects.TextureType, type_name, None)
                if texture_type is not None:
                    base_types.add(texture_type)

            if base_path:
                if apply_basecolor_to_sketchup_slots(mat, base_path):
                    prepared += 1
                    extracted += 1
            else:
                # No extractable map — clear dangling classic links and keep solid
                # colour so SketchUp does not fall back to its default beige wash.
                cleared += clear_all_file_textures(mat)
                baked_solid += 1

            # Secondary slots (bump, etc.): keep/re-encode safe files; clear junk.
            for texture_type in types:
                if base_path and texture_type in base_types:
                    continue
                filename = classic_texture_filename(mat, texture_type)
                if not filename:
                    continue
                resolved = resolve_texture_path(filename)
                staged = None
                if resolved:
                    staged = stage_safe_texture(
                        resolved, tex_dir, index, "t{}".format(int(texture_type)))
                if staged and set_material_file_texture(mat, texture_type, staged):
                    prepared += 1
                    continue
                if resolved and is_safe_texture(resolved):
                    if set_material_file_texture(mat, texture_type, resolved):
                        prepared += 1
                    continue
                if set_material_file_texture(mat, texture_type, ""):
                    cleared += 1

            sc.doc.Materials.Modify(mat, index, True)

        print(
            "SketchUp materials: {} texture(s) prepared, {} cleared, {} extracted "
            "from PBR/RenderMaterial, {} solid-only (restored after write).".format(
                prepared, cleared, extracted, baked_solid))
        return callback()
    finally:
        for index, snap in backups:
            try:
                mat = sc.doc.Materials[index]
                if mat is None:
                    continue
                restore_material(mat, snap)
                sc.doc.Materials.Modify(mat, index, True)
            except Exception:
                pass
        if tex_dir:
            shutil.rmtree(tex_dir, ignore_errors=True)


def with_clean_temp_names(callback):
    """Export uses temporary cleaned definitions; give them their real names for
    SketchUp, then put the document names back the way they were."""
    parked = []
    temps = []
    try:
        for idef in list(sc.doc.InstanceDefinitions):
            if idef is None or idef.IsDeleted:
                continue
            name = idef.Name or ""
            if not TEMP_PATTERN.search(name):
                continue
            real_name = TEMP_PATTERN.sub("", name)
            if not real_name:
                continue
            existing = sc.doc.InstanceDefinitions.Find(real_name)
            if existing is not None and existing.Index != idef.Index:
                parked_name = real_name + PARK_SUFFIX
                counter = 2
                while sc.doc.InstanceDefinitions.Find(parked_name) is not None:
                    parked_name = "{}{}{}".format(real_name, PARK_SUFFIX, counter)
                    counter += 1
                rename_definition(existing, parked_name)
                parked.append((existing, real_name))
            rename_definition(idef, real_name)
            temps.append((idef, name))
        return callback()
    finally:
        for idef, temp_name in temps:
            try:
                if idef is not None and not idef.IsDeleted:
                    rename_definition(idef, temp_name)
            except Exception:
                pass
        for idef, real_name in parked:
            try:
                if idef is not None and not idef.IsDeleted:
                    rename_definition(idef, real_name)
            except Exception:
                pass


def path_for_rhino_command(full_path):
    return full_path.replace("\\", "/")


def write_skp(path):
    """Export via Rhino's Export command with extracted safe material textures."""

    def do_write():
        cmd_path = path_for_rhino_command(os.path.normpath(path))
        commands = [
            '_-Export "{}" _Enter'.format(cmd_path),
            '_-Export "{}" _Enter _Enter'.format(cmd_path),
        ]
        for index, command in enumerate(commands):
            if os.path.isfile(path):
                os.remove(path)
            ok = rs.Command(command, echo=False)
            cancelled = rs.LastCommandResult() == 1
            if ok and not cancelled and os.path.isfile(path) and os.path.getsize(path) >= 64:
                return
            product.check_cancelled()
            if cancelled and index == len(commands) - 1:
                raise product.ExportCancelled("Export command cancelled")
        raise RuntimeError("Rhino could not write the SketchUp file")

    with_textures_prepared(path, lambda: with_clean_temp_names(do_write))


def export_instance(inst_id, out_path):
    return product.export_product(inst_id, out_path, include_object, TEMP_SUFFIX, write_skp)


def main():
    product.run("SketchUp", export_instance, "geometry", extension="skp")


if __name__ == "__main__":
    main()
