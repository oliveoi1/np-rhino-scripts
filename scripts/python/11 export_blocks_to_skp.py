#! python 3
"""
Export selected block instances to SketchUp (.skp) files.

One file per distinct product block. Nested Rhino blocks stay nested (as
SketchUp components); geometry is not exploded. Construction helpers and
insertion markers are left out of the file so they do not show in SketchUp.
Setup layers are not turned off for the write (that made SketchUp drop most
nested product geometry).

Materials: texture paths are resolved to absolute files for the write.
JPEG/PNG maps that exist (e.g. NP-Maple wood grain) stay linked so Rhino's
Export can embed them. Missing paths and unsafe formats (TIFF/HDR/EXR) are
cleared only for the write — those previously crashed OpenImageIO. PBR base-
colour maps are copied onto the classic bitmap slot SketchUp reads. Original
materials in the Rhino file are restored after the write.

The origin of each file is the product's SKU insertion marker when it has one,
else the block insertion point. If a file with that name already exists, it is
overwritten after the new export succeeds.
"""

import os
import re
import shutil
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

# Formats SketchUp/Rhino Export reliably embed. Prefer keeping these intact.
SAFE_TEXTURE_EXTENSIONS = set([".jpg", ".jpeg", ".png"])
# Formats that previously hard-crashed Rhino 8's SketchUp writer via OpenImageIO.
UNSAFE_TEXTURE_EXTENSIONS = set([".tif", ".tiff", ".hdr", ".exr", ".tx"])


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
    # Shared NP materials folder next to this install.
    materials_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "materials"))
    if os.path.isdir(materials_dir):
        dirs.append(materials_dir)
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


def copy_texture_beside_export(source_path, stage_dir, mat_index, texture_type):
    """Copy a safe texture next to the staged .skp so Export can embed it."""
    if not source_path or not stage_dir:
        return None
    ext = texture_extension(source_path)
    if ext not in SAFE_TEXTURE_EXTENSIONS:
        return None
    dest = os.path.join(
        stage_dir, "mat{}_tex{}{}".format(mat_index, int(texture_type), ext))
    try:
        shutil.copy2(source_path, dest)
        if os.path.isfile(dest) and os.path.getsize(dest) >= 32:
            return dest
    except Exception:
        pass
    return None


def sync_pbr_base_color_to_bitmap(mat):
    """Physically Based materials keep the wood map on PBR_BaseColor; SketchUp
    reads the classic bitmap slot first. Copy the path across when needed."""
    try:
        bitmap = mat.GetBitmapTexture()
        if bitmap is not None and (getattr(bitmap, "FileName", None) or "").strip():
            return False
    except Exception:
        pass
    pbr_type = getattr(Rhino.DocObjects.TextureType, "PBR_BaseColor", None)
    if pbr_type is None:
        return False
    try:
        texture = mat.GetTexture(pbr_type)
    except Exception:
        texture = None
    filename = ""
    if texture is not None:
        filename = (getattr(texture, "FileName", None) or "").strip()
    if not filename:
        return False
    try:
        return bool(mat.SetBitmapTexture(filename))
    except Exception:
        return False


def snapshot_material(mat):
    """Capture diffuse + every file texture so we can restore after the write."""
    textures = []
    for texture_type in texture_types():
        try:
            texture = mat.GetTexture(texture_type)
        except Exception:
            texture = None
        filename = ""
        if texture is not None:
            filename = (getattr(texture, "FileName", None) or "").strip()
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


def with_textures_prepared(export_path, callback):
    """Resolve and keep safe JPEG/PNG textures for the SketchUp write.

    Absolute paths (and a copy beside the staged .skp) let Rhino embed maps
    like NP-Maple. Missing and unsafe formats are cleared for the write only.
    Materials are restored afterwards.
    """
    backups = []
    types = texture_types()
    stage_dir = os.path.dirname(export_path) if export_path else None
    tex_dir = None
    kept = 0
    cleared = 0
    synced = 0
    try:
        if stage_dir and os.path.isdir(stage_dir):
            tex_dir = tempfile.mkdtemp(prefix=".np-skp-tex-", dir=stage_dir)
        for index in range(sc.doc.Materials.Count):
            mat = sc.doc.Materials[index]
            if mat is None:
                continue
            snap = snapshot_material(mat)
            backups.append((index, snap))

            # Diffuse colour remains a fallback when a material has no map.
            try:
                mat.DiffuseColor = material_solid_colour(mat)
            except Exception:
                pass

            if sync_pbr_base_color_to_bitmap(mat):
                synced += 1
                sc.doc.Materials.Modify(mat, index, True)
                mat = sc.doc.Materials[index]

            for texture_type in types:
                try:
                    texture = mat.GetTexture(texture_type)
                except Exception:
                    texture = None
                if texture is None:
                    continue
                filename = (getattr(texture, "FileName", None) or "").strip()
                if not filename:
                    continue

                resolved = resolve_texture_path(filename)
                if not resolved or is_unsafe_texture(resolved):
                    try:
                        if mat.SetTexture(Rhino.DocObjects.Texture(), texture_type):
                            cleared += 1
                    except Exception:
                        pass
                    continue

                # Prefer keeping real JPEG/PNG files; point Export at a copy
                # beside the staged .skp when possible, else the absolute original.
                write_path = resolved
                if is_safe_texture(resolved):
                    copied = copy_texture_beside_export(
                        resolved, tex_dir, index, texture_type)
                    if copied:
                        write_path = copied

                if os.path.normcase(os.path.normpath(write_path)) != os.path.normcase(
                        os.path.normpath(filename)):
                    texture.FileName = write_path
                    try:
                        if mat.SetTexture(texture, texture_type):
                            kept += 1
                    except Exception:
                        pass
                else:
                    kept += 1

            sc.doc.Materials.Modify(mat, index, True)

        print("SketchUp materials: {} texture(s) linked, {} cleared, {} PBR map(s) "
              "copied to bitmap (restored after write).".format(kept, cleared, synced))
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
    """Export via Rhino's Export command with resolved safe material textures."""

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
