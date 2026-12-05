#! python 3
"""
Export selected block instances to SketchUp (.skp) files.

One file per distinct product block. Nested Rhino blocks stay nested (as
SketchUp components); geometry is not exploded. Construction helpers and
insertion markers are left out of the file so they do not show in SketchUp.
Setup layers are not turned off for the write (that made SketchUp drop most
nested product geometry). Rhino materials and readable texture files are kept
so SketchUp gets the same finishes; only missing or unreadable texture paths
are cleared for the write (Rhino 8 can abort on those). The origin of each
file is the product's SKU insertion marker when it has one, else the block
insertion point. If a file with that name already exists, it is overwritten
after the new export succeeds.
"""

import os
import re
import sys

import Rhino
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
        # Strict construction folders only — not every setout-related name —
        # so real nested product parts are kept even if their layer naming is odd.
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


def texture_file_usable(path):
    """True when Rhino's SketchUp writer should be able to open this image."""
    if not path or not os.path.isfile(path):
        return False
    try:
        if os.path.getsize(path) < 32:
            return False
    except OSError:
        return False
    try:
        from System.Drawing import Bitmap
        bitmap = Bitmap(path)
        try:
            return bitmap.Width > 0 and bitmap.Height > 0
        finally:
            bitmap.Dispose()
    except Exception:
        return False


def with_broken_textures_cleared(callback):
    """Keep good Rhino materials and textures. Only clear texture paths that are
    missing or unreadable — those are what make Rhino abort inside the SketchUp
    writer. Paths are restored after the write."""
    backups = []
    types = texture_types()
    try:
        for index in range(sc.doc.Materials.Count):
            mat = sc.doc.Materials[index]
            if mat is None:
                continue
            cleared = []
            changed = False
            for texture_type in types:
                try:
                    texture = mat.GetTexture(texture_type)
                except Exception:
                    texture = None
                filename = ""
                if texture is not None:
                    filename = (getattr(texture, "FileName", None) or "").strip()
                if not filename or texture_file_usable(filename):
                    continue
                if mat.SetTexture(Rhino.DocObjects.Texture(), texture_type):
                    cleared.append((texture_type, filename))
                    changed = True
            if changed:
                sc.doc.Materials.Modify(mat, index, True)
                backups.append((index, cleared))
        return callback()
    finally:
        for index, cleared in backups:
            try:
                mat = sc.doc.Materials[index]
                if mat is None:
                    continue
                for texture_type, filename in cleared:
                    texture = Rhino.DocObjects.Texture()
                    texture.FileName = filename
                    mat.SetTexture(texture, texture_type)
                sc.doc.Materials.Modify(mat, index, True)
            except Exception:
                pass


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


def write_skp(path):
    options = Rhino.FileIO.FileSkpWriteOptions()
    options.ExportPlanarRegionsAsPolygons = True
    version_enum = getattr(Rhino.FileIO.FileSkpWriteOptions, "SketchUpVersion", None)
    if version_enum is not None:
        for name in ("SketchUp2021", "V2021", "Sketchup2021", "SU2021"):
            if hasattr(version_enum, name):
                options.Version = getattr(version_enum, name)
                break

    def do_write():
        if not sc.doc.ExportSelected(path, options.ToDictionary()):
            raise RuntimeError("Rhino could not write the SketchUp file")
        if not os.path.isfile(path) or os.path.getsize(path) < 64:
            raise RuntimeError("SketchUp export did not produce a usable file")

    with_broken_textures_cleared(lambda: with_clean_temp_names(do_write))


def export_instance(inst_id, out_path):
    return product.export_product(inst_id, out_path, include_object, TEMP_SUFFIX, write_skp)


def main():
    product.run("SketchUp", export_instance, "geometry", extension="skp")


if __name__ == "__main__":
    main()
