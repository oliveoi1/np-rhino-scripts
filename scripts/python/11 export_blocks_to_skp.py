"""
Export selected block instances to SketchUp (.skp) files.

One file per distinct product block. Nested Rhino blocks stay nested (as
SketchUp components); geometry is not exploded. Construction markers such as
hole_insert are skipped as standalone exports, but nested content inside a
product is left intact. The origin of each file is the product's SKU
insertion marker when it has one, else the block insertion point. Existing
output files are replaced only after a new export succeeds.
"""

import os
import sys

import Rhino
import scriptcontext as sc

SHARED_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
if SHARED_DIR not in sys.path:
    sys.path.insert(0, SHARED_DIR)

import np_product_export as product


TEMP_SUFFIX = "__npskp__"


def include_object(obj):
    """Keep the whole product, including nested blocks and helpers inside it."""
    return True


def write_skp(path):
    options = Rhino.FileIO.FileSkpWriteOptions()
    options.ExportPlanarRegionsAsPolygons = True
    version_enum = getattr(Rhino.FileIO.FileSkpWriteOptions, "SketchUpVersion", None)
    if version_enum is not None:
        for name in ("SketchUp2021", "V2021", "Sketchup2021", "SU2021"):
            if hasattr(version_enum, name):
                options.Version = getattr(version_enum, name)
                break
    if not sc.doc.ExportSelected(path, options.ToDictionary()):
        raise RuntimeError("Rhino could not write the SketchUp file")
    if not os.path.isfile(path) or os.path.getsize(path) < 64:
        raise RuntimeError("SketchUp export did not produce a usable file")


def export_instance(inst_id, out_path):
    return product.export_product(inst_id, out_path, include_object, TEMP_SUFFIX, write_skp)


def main():
    product.run("SketchUp", export_instance, "geometry", extension="skp")


if __name__ == "__main__":
    main()
