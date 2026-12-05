#! python 3
"""
Export selected block instances to STEP (.step) files.

For consultants who rebuild the products in other systems (CET, Revit): STEP
carries exact solids, units, layer names and the block structure as an assembly.

Export the first selected instance of each distinct block definition once.
Construction markers are skipped as standalone exports, and they are also
stripped from inside the products together with text, curves and points: STEP
cannot hold text (Rhino would stop on a warning dialog for every product, since
each one carries the "S" of its SKU insertion marker), and setout geometry is
noise to whoever receives the file. Only solids, surfaces and the nested blocks
that contain them are written. The stripping happens on temporary block
definitions; the real blocks are never touched. The origin of each file is the
product's SKU insertion marker (the nested block SKUInsertionPt) when it has
one, else the block insertion point. If a file with that name already exists,
it is overwritten after the new export succeeds.
"""

import os
import re
import sys

try:
    import importlib
except ImportError:
    importlib = None

import Rhino
import rhinoscriptsyntax as rs
import scriptcontext as sc

SHARED_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
if SHARED_DIR not in sys.path:
    sys.path.insert(0, SHARED_DIR)

import np_product_export as product

try:
    if importlib and hasattr(importlib, "reload"):
        product = importlib.reload(product)
    else:
        product = reload(product)  # noqa: F821 - IronPython 2.7
except Exception:
    pass


# AP214 keeps colours and layer names; AP203 would drop them.
STEP_SCHEMA = "AP214AutomotiveDesign"
# Temporary cleaned block definitions are called "<block name>__npstep__"; the
# suffix is taken out of the STEP file again, so parts keep their real names.
TEMP_SUFFIX = "__npstep__"
TEMP_PATTERN = re.compile(r"__npstep__\d*")
KEEP_GEOMETRY = (Rhino.Geometry.Brep, Rhino.Geometry.Extrusion,
                 Rhino.Geometry.Surface, Rhino.Geometry.SubD)


def path_for_rhino_command(full_path):
    """Use forward slashes in the command string (Rhino accepts them on Windows)."""
    return full_path.replace("\\", "/")


def run_step_export(staged_path):
    """Runs Rhino's STEP export on the selection. The schema is asked for by
    name first; if this Rhino does not offer that option, the plain export
    (Rhino's own default schema) is used instead."""
    cmd_path = path_for_rhino_command(os.path.normpath(staged_path))
    commands = ['_-Export "{}" _Schema=_{} _Enter'.format(cmd_path, STEP_SCHEMA),
                '_-Export "{}" _Enter'.format(cmd_path)]
    for index, command in enumerate(commands):
        if os.path.isfile(staged_path):
            os.remove(staged_path)
        ok = rs.Command(command, echo=False)
        cancelled = rs.LastCommandResult() == 1
        if ok and not cancelled and os.path.isfile(staged_path):
            return True
        # Esc stops the run; a schema option Rhino refused only moves on to the plain export.
        product.check_cancelled()
        if cancelled and index == len(commands) - 1:
            raise product.ExportCancelled("Export command cancelled")
    return False


def is_step_file(path):
    with open(path, "rb") as handle:
        return handle.read(64).lstrip().startswith(b"ISO-10303-21")


def remove_stale_temp_definitions():
    """Clears temporary definitions a crashed earlier run may have left behind."""
    stale = []
    for idef in sc.doc.InstanceDefinitions:
        if idef is None or idef.IsDeleted:
            continue
        if TEMP_PATTERN.search(idef.Name or ""):
            stale.append(idef.Index)
    product.remove_temp_definitions(sorted(stale))
    return len(stale)


def restore_names(path):
    """Takes the temporary suffix out of the names in the STEP file."""
    with open(path, "rb") as handle:
        data = handle.read()
    cleaned = re.sub(TEMP_PATTERN.pattern.encode("ascii"), b"", data)
    if cleaned != data:
        with open(path, "wb") as handle:
            handle.write(cleaned)


def include_object(obj):
    if isinstance(obj, Rhino.DocObjects.InstanceObject):
        child = obj.InstanceDefinition
        layer = sc.doc.Layers[obj.Attributes.LayerIndex]
        return child is not None and not product.is_construction_marker(child.Name or "", layer.FullPath)
    return isinstance(obj.Geometry, KEEP_GEOMETRY)


def write_step(staged_path):
    if not run_step_export(staged_path):
        raise RuntimeError("Rhino did not create the export file")
    product.check_cancelled()
    if not is_step_file(staged_path):
        raise RuntimeError("Export file is not a STEP file")
    restore_names(staged_path)


def export_selected_instance_to_step(inst_id, out_path):
    return product.export_product(inst_id, out_path, include_object, TEMP_SUFFIX, write_step)


def main():
    product.run("STEP", export_selected_instance_to_step, "solids or surfaces", remove_stale_temp_definitions)


if __name__ == "__main__":
    main()
