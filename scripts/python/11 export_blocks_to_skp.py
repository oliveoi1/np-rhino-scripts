#! python 3
"""
Export selected block instances to SketchUp (.skp) files.

One file per distinct product block. Nested Rhino blocks stay nested (as
SketchUp components); geometry is not exploded. Construction helpers and
insertion markers are left out of the file so they do not show in SketchUp.
Setup layers are not turned off for the write (that made SketchUp drop most
nested product geometry).

Materials keep their Rhino colours. Texture images are converted to temporary
PNG/JPEG files for the write (System.Drawing, then macOS sips) so Rhino 8's
SketchUp exporter does not hard-crash inside OpenImageIO. Physically Based
base-colour maps are copied into the classic bitmap slot SketchUp reads.
Missing or unconvertible textures are cleared only for the write; original
material paths are restored afterwards.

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

SHARED_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
if SHARED_DIR not in sys.path:
    sys.path.insert(0, SHARED_DIR)

import np_product_export as product


TEMP_SUFFIX = "__npskp__"
TEMP_PATTERN = re.compile(r"__npskp__\d*$")
PARK_SUFFIX = "__nporig__"
INSERTION_MARKERS = set(["skuinsertionpt", "blkinsertionpt"])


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
    seen = set()
    ordered = []
    for folder in dirs:
        key = os.path.normcase(os.path.abspath(folder))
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


def safe_texture_path(source_path, temp_dir, mat_index, texture_type):
    """Return a PNG/JPEG path the SketchUp writer can open without aborting.

    System.Drawing often fails on Mac, which used to clear every texture and leave
    SketchUp on the default colour. Fall back to macOS `sips`, then a plain copy
    of already-safe formats.
    """
    if not source_path:
        return None
    out_png = os.path.join(temp_dir, "mat{}_tex{}.png".format(mat_index, int(texture_type)))
    ext = os.path.splitext(source_path)[1].lower()

    try:
        from System.Drawing import Bitmap
        from System.Drawing.Imaging import ImageFormat
        bitmap = Bitmap(source_path)
        try:
            if bitmap.Width > 0 and bitmap.Height > 0:
                bitmap.Save(out_png, ImageFormat.Png)
                if os.path.isfile(out_png) and os.path.getsize(out_png) >= 32:
                    return out_png
        finally:
            bitmap.Dispose()
    except Exception:
        pass

    if sys.platform == "darwin":
        try:
            import subprocess
            result = subprocess.call(
                ["sips", "-s", "format", "png", source_path, "--out", out_png],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result == 0 and os.path.isfile(out_png) and os.path.getsize(out_png) >= 32:
                return out_png
        except Exception:
            pass

    # Already a common format SketchUp usually accepts — copy to a stable temp path.
    if ext in (".png", ".jpg", ".jpeg"):
        dest = out_png if ext == ".png" else out_png[:-4] + ext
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


def with_textures_prepared(callback):
    """Point materials at temporary safe textures for the write. Restore original
    paths afterwards. Prints how many maps were kept vs cleared."""
    backups = []
    types = texture_types()
    temp_dir = tempfile.mkdtemp(prefix=".np-skp-tex-")
    kept = 0
    cleared = 0
    synced = 0
    try:
        for index in range(sc.doc.Materials.Count):
            mat = sc.doc.Materials[index]
            if mat is None:
                continue
            if sync_pbr_base_color_to_bitmap(mat):
                synced += 1
                sc.doc.Materials.Modify(mat, index, True)
                mat = sc.doc.Materials[index]
            changes = []
            changed = False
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
                safe_path = safe_texture_path(
                    resolved, temp_dir, index, texture_type) if resolved else None
                if safe_path:
                    texture.FileName = safe_path
                    if mat.SetTexture(texture, texture_type):
                        changes.append((texture_type, filename))
                        changed = True
                        kept += 1
                else:
                    # Missing / unconvertible — clear so Rhino does not abort.
                    if mat.SetTexture(Rhino.DocObjects.Texture(), texture_type):
                        changes.append((texture_type, filename))
                        changed = True
                        cleared += 1
            if changed:
                sc.doc.Materials.Modify(mat, index, True)
                backups.append((index, changes))
        print("SketchUp materials: {} texture(s) prepared, {} cleared, {} PBR map(s) "
              "copied to bitmap.".format(kept, cleared, synced))
        return callback()
    finally:
        for index, changes in backups:
            try:
                mat = sc.doc.Materials[index]
                if mat is None:
                    continue
                for texture_type, filename in changes:
                    texture = Rhino.DocObjects.Texture()
                    texture.FileName = filename
                    mat.SetTexture(texture, texture_type)
                sc.doc.Materials.Modify(mat, index, True)
            except Exception:
                pass
        shutil.rmtree(temp_dir, ignore_errors=True)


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
    """Export via Rhino's Export command after swapping textures to safe PNGs."""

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

    with_textures_prepared(lambda: with_clean_temp_names(do_write))


def export_instance(inst_id, out_path):
    return product.export_product(inst_id, out_path, include_object, TEMP_SUFFIX, write_skp)


def main():
    product.run("SketchUp", export_instance, "geometry", extension="skp")


if __name__ == "__main__":
    main()
