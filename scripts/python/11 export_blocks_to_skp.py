#! python 3
"""
Export selected block instances to SketchUp (.skp) files.

One file per distinct product block. Nested Rhino blocks stay nested (as
SketchUp components); geometry is not exploded. Construction / setup content
(helpers and objects on construction, SKU insertion or setout layers) is left
out of the file so it does not show in SketchUp. File textures are omitted for
the write (SketchUp still gets material colours) because Rhino 8 can abort when
the SketchUp exporter hits a missing or unreadable texture. The origin of each
file is the product's SKU insertion marker when it has one, else the block
insertion point. Existing output files are replaced only after a new export
succeeds.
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


def include_object(obj):
    """Keep nested product blocks; drop construction / setup content."""
    layer = sc.doc.Layers[obj.Attributes.LayerIndex]
    layer_path = layer.FullPath if layer else ""
    if isinstance(obj, Rhino.DocObjects.InstanceObject):
        child = obj.InstanceDefinition
        return child is not None and not product.is_construction_marker(
            child.Name or "", layer_path)
    return not product.is_construction_marker("", layer_path)


def is_setup_layer(layer):
    return product.is_construction_marker("", layer.FullPath if layer else "")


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


def with_file_textures_cleared(callback):
    """Rhino's SketchUp writer can hard-crash on a bad texture file. Export
    colours only, then put the texture paths back."""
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
                if not filename:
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


def with_setup_layers_off(callback):
    """Turn construction / setup layers off for the write, then restore them."""
    previous = []
    try:
        for layer in sc.doc.Layers:
            if layer is None or layer.IsDeleted:
                continue
            previous.append((layer, layer.IsVisible))
            if is_setup_layer(layer) and layer.IsVisible:
                layer.IsVisible = False
        return callback()
    finally:
        for layer, visible in previous:
            try:
                if layer is not None and not layer.IsDeleted:
                    layer.IsVisible = visible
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

    # Clear textures first: a bad texture path aborts Rhino inside ExportSelected.
    with_file_textures_cleared(
        lambda: with_clean_temp_names(lambda: with_setup_layers_off(do_write)))


def export_instance(inst_id, out_path):
    return product.export_product(inst_id, out_path, include_object, TEMP_SUFFIX, write_skp)


def main():
    product.run("SketchUp", export_instance, "geometry", extension="skp")


if __name__ == "__main__":
    main()
