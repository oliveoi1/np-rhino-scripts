#! python 3
"""
Export selected block instances to SketchUp (.skp) files.

One file per distinct product block. Nested Rhino blocks stay nested (as
SketchUp components); geometry is not exploded. Construction helpers and
insertion markers are left out of the file so they do not show in SketchUp.
Setup layers are not turned off for the write (that made SketchUp drop most
nested product geometry).

Materials keep their Rhino colours. Texture images are re-encoded to temporary
PNG files for the write: Rhino 8's SketchUp exporter can hard-crash inside
OpenImageIO on some linked formats even when the file exists. Missing or
unconvertible textures are cleared only for the write. Original material paths
are restored afterwards.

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


def encode_texture_png(source_path, temp_dir, mat_index, texture_type):
    """Re-encode a texture to PNG so the SketchUp writer does not hit OpenImageIO
    formats that abort Rhino. Returns the PNG path, or None when conversion fails."""
    try:
        from System.Drawing import Bitmap
        from System.Drawing.Imaging import ImageFormat
    except Exception:
        return None
    try:
        bitmap = Bitmap(source_path)
    except Exception:
        return None
    try:
        if bitmap.Width < 1 or bitmap.Height < 1:
            return None
        out_path = os.path.join(
            temp_dir, "mat{}_tex{}.png".format(mat_index, int(texture_type)))
        bitmap.Save(out_path, ImageFormat.Png)
        if os.path.isfile(out_path) and os.path.getsize(out_path) >= 32:
            return out_path
    except Exception:
        return None
    finally:
        try:
            bitmap.Dispose()
        except Exception:
            pass
    return None


def with_textures_prepared(callback):
    """Point materials at temporary PNG textures for the write. Clear only links
    that cannot be resolved or converted. Restore original paths afterwards."""
    backups = []
    types = texture_types()
    temp_dir = tempfile.mkdtemp(prefix=".np-skp-tex-")
    try:
        for index in range(sc.doc.Materials.Count):
            mat = sc.doc.Materials[index]
            if mat is None:
                continue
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
                safe_path = encode_texture_png(
                    resolved, temp_dir, index, texture_type) if resolved else None
                if safe_path:
                    texture.FileName = safe_path
                    if mat.SetTexture(texture, texture_type):
                        changes.append((texture_type, filename))
                        changed = True
                elif mat.SetTexture(Rhino.DocObjects.Texture(), texture_type):
                    changes.append((texture_type, filename))
                    changed = True
            if changed:
                sc.doc.Materials.Modify(mat, index, True)
                backups.append((index, changes))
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
