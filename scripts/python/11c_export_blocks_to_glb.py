"""Export selected Rhino product blocks as individual binary glTF web previews.

0.1.113: Stage local maple / wood maps (ASCII temp paths, no Drive spaces) and
KEEP Filename slots so Rhino embeds baseColorTexture. SketchUp's 0.1.109 clear
of file textures stays SKP-only -- GLB must not clear maps. Also replace cyan
(0,255,255) NP-Maple diffuse with a wood sample when the map is missing.
"""

import json
import os
import struct
import sys

try:
    import importlib
except ImportError:
    importlib = None

import Rhino
import scriptcontext as sc

SHARED_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
if SHARED_DIR not in sys.path:
    sys.path.insert(0, SHARED_DIR)

import np_product_export as product
import np_material_textures as mattex

try:
    if importlib and hasattr(importlib, "reload"):
        product = importlib.reload(product)
        mattex = importlib.reload(mattex)
    else:
        product = reload(product)  # noqa: F821 - IronPython 2.7
        mattex = reload(mattex)  # noqa: F821
except Exception:
    pass


PREVIEW_GEOMETRY = (Rhino.Geometry.Brep, Rhino.Geometry.Extrusion, Rhino.Geometry.Surface,
                    Rhino.Geometry.SubD, Rhino.Geometry.Mesh)
INSERTION_MARKERS = ("skuinsertionpt", "blkinsertionpt")


def include_object(obj):
    is_instance = isinstance(obj, Rhino.DocObjects.InstanceObject)
    name = obj.InstanceDefinition.Name if is_instance and obj.InstanceDefinition else ""
    layer = sc.doc.Layers[obj.Attributes.LayerIndex]
    if name.lower() in INSERTION_MARKERS or product.is_construction_marker(name, layer.FullPath):
        return False
    return is_instance or isinstance(obj.Geometry, PREVIEW_GEOMETRY)


def validate_glb(path):
    """Check for a complete binary container, mesh geometry and embedded assets."""
    size = os.path.getsize(path)
    with open(path, "rb") as handle:
        if size < 28 or struct.unpack("<4sII", handle.read(12)) != (b"glTF", 2, size):
            raise ValueError("Rhino did not write a complete GLB 2.0 file")
        length, chunk_type = struct.unpack("<I4s", handle.read(8))
        if chunk_type != b"JSON" or length > size - 28:
            raise ValueError("Invalid GLB scene chunk")
        scene = json.loads(handle.read(length).decode("utf-8"))
        length, chunk_type = struct.unpack("<I4s", handle.read(8))
        if chunk_type != b"BIN\x00" or not length or handle.tell() + length != size:
            raise ValueError("Missing or incomplete GLB binary data")
    if not any("POSITION" in primitive.get("attributes", {})
               for mesh in scene.get("meshes", []) for primitive in mesh.get("primitives", [])):
        raise ValueError("The preview contains no mesh geometry")
    for asset in scene.get("buffers", []) + scene.get("images", []):
        uri = asset.get("uri")
        if uri and not uri.startswith("data:"):
            raise ValueError("The preview references an external asset: {}".format(uri))
    mattex.validate_glb_materials(scene)


def write_glb_raw(path):
    options = Rhino.FileIO.FileGltfWriteOptions()
    options.MapZToY = True
    options.ExportMaterials = True
    options.ExportTextureCoordinates = True
    options.ExportVertexNormals = True
    options.ExportVertexColors = True
    options.ExportOpenMeshes = True
    options.UseDisplayColorForUnsetMaterials = False
    options.UseDracoCompression = False
    if not sc.doc.ExportSelected(path, options.ToDictionary()):
        raise RuntimeError("Rhino could not write the GLB")
    validate_glb(path)


def write_glb(path):
    # Keep textures for embed (opposite of SketchUp's clear-before-Export).
    mattex.with_textures_for_glb(lambda: write_glb_raw(path))


def export_instance(inst_id, out_path):
    return product.export_product(inst_id, out_path, include_object, "__npglb__", write_glb)


def main():
    product.run("GLB", export_instance, "solids, surfaces or meshes")


if __name__ == "__main__":
    main()
