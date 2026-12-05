#! python 3
"""
Export selected block instances to SketchUp (.skp) files.

One file per distinct product block. Nested Rhino blocks stay nested (as
SketchUp components); geometry is not exploded. Construction helpers and
insertion markers are left out of the file so they do not show in SketchUp.
Setup layers are not turned off for the write (that made SketchUp drop most
nested product geometry).

Materials: Rhino 8's SketchUp writer can hard-crash inside OpenImageIO on
linked texture files. For the write, every material keeps a solid diffuse
colour (from Physically Based base colour or the material diffuse) and all
file textures are cleared. Nested product structure is unchanged. Original
materials in the Rhino file are restored after the write. This is colour in
SketchUp without wood-grain maps — stable, and not the default beige wash.

The origin of each file is the product's SKU insertion marker when it has one,
else the block insertion point. If a file with that name already exists, it is
overwritten after the new export succeeds.
"""

import os
import re
import sys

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


def with_solid_colours_for_sketchup(callback):
    """Clear file textures and bake solid diffuse colours for a crash-free SKP
    write. Nested blocks are untouched. Materials are restored afterwards."""
    backups = []
    coloured = 0
    cleared = 0
    try:
        for index in range(sc.doc.Materials.Count):
            mat = sc.doc.Materials[index]
            if mat is None:
                continue
            snap = snapshot_material(mat)
            backups.append((index, snap))
            solid = material_solid_colour(mat)
            try:
                mat.DiffuseColor = solid
            except Exception:
                pass
            for texture_type, filename in snap["textures"]:
                if not filename:
                    continue
                try:
                    if mat.SetTexture(Rhino.DocObjects.Texture(), texture_type):
                        cleared += 1
                except Exception:
                    pass
            sc.doc.Materials.Modify(mat, index, True)
            coloured += 1
        print("SketchUp materials: {} solid colour(s), {} texture link(s) cleared "
              "for the write (restored after).".format(coloured, cleared))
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
    """Export via Rhino's Export command with solid material colours only."""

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

    with_solid_colours_for_sketchup(lambda: with_clean_temp_names(do_write))


def export_instance(inst_id, out_path):
    return product.export_product(inst_id, out_path, include_object, TEMP_SUFFIX, write_skp)


def main():
    product.run("SketchUp", export_instance, "geometry", extension="skp")


if __name__ == "__main__":
    main()
