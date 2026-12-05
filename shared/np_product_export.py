"""Product block selection, origin placement and staged export for the NP exporters."""

import os
import shutil
import tempfile
import unicodedata

import Rhino
import rhinoscriptsyntax as rs
import scriptcontext as sc


HELPER_BLOCKS = set(["hole_insert", "caminsert", "flipper_insert"])
SKU_INSERTION_BLOCK = "SKUInsertionPt"       # its position becomes the file origin
ORIGIN_SKU = "sku"
ORIGIN_SKU_MULTIPLE = "sku-multiple"
ORIGIN_BLOCK = "block"


class ExportCancelled(Exception):
    pass


class NothingToExport(Exception):
    pass


def check_cancelled():
    Rhino.RhinoApp.Wait()
    if sc.escape_test(False):
        raise ExportCancelled("Export cancelled")


def is_construction_marker(block_name, layer_name):
    if block_name.lower() in HELPER_BLOCKS:
        return True
    # These layers hold insertion/setout helpers, not finished products.
    parts = (layer_name or "").lower().split("::")
    return any(p.startswith("np-construction") or
               p in ("np-sku_insertion", "np-setout", "n_setout")
               for p in parts)


def clean_block_name(name):
    """Same rules as create_or_redefine_block.py for filesystem-safe names."""
    if not name:
        return None

    name = name.strip()
    if not name:
        return None

    bad_chars = ["\\", "/", ":", ";", "*", "?", '"', "<", ">", "|", "=", ",", "[", "]", "(", ")"]
    for ch in bad_chars:
        name = name.replace(ch, "_")

    name = name.strip().rstrip(". ")
    if not name or any(ord(ch) < 32 for ch in name):
        return None
    return name


def plan_exports(objs):
    jobs = []
    seen_names = set()
    filenames = {}
    counts = {"duplicates": 0, "helpers": 0, "invalid": 0}
    for index, inst_id in enumerate(objs):
        if index % 50 == 0:
            check_cancelled()
        if not rs.IsObject(inst_id) or not rs.IsBlockInstance(inst_id):
            counts["invalid"] += 1
            continue
        block_name = rs.BlockInstanceName(inst_id)
        if not block_name:
            counts["invalid"] += 1
            continue
        if is_construction_marker(block_name, rs.ObjectLayer(inst_id)):
            counts["helpers"] += 1
            continue
        if block_name in seen_names:
            counts["duplicates"] += 1
            continue
        safe_name = clean_block_name(block_name)
        if not safe_name:
            counts["invalid"] += 1
            continue
        key = unicodedata.normalize("NFC", safe_name).lower()
        if key in filenames:
            raise ValueError("Two block names produce the same filename: {} and {}. "
                             "Rename one before exporting.".format(
                                 filenames[key], block_name))
        seen_names.add(block_name)
        filenames[key] = block_name
        jobs.append((inst_id, safe_name))
    return jobs, counts


def replace_export(staged_path, out_path):
    """Move the staged export onto out_path, always replacing an existing file."""
    if hasattr(os, "replace"):
        os.replace(staged_path, out_path)
        return
    # IronPython 2 has no os.replace; remove the destination first so rename
    # can overwrite on macOS and Windows alike.
    if os.path.isfile(out_path):
        os.remove(out_path)
    if os.name == "nt":
        try:
            from System.IO import File
            File.Move(staged_path, out_path)
            return
        except Exception:
            pass
    os.rename(staged_path, out_path)


def temp_definition_name(name, suffix):
    base = (name or "block") + suffix
    candidate = base
    counter = 2
    while sc.doc.InstanceDefinitions.Find(candidate) is not None:
        candidate = "{}{}".format(base, counter)
        counter += 1
    return candidate


def layer_material_index(layer_index):
    """Classic material table index assigned to a layer, or -1."""
    if layer_index is None or layer_index < 0:
        return -1
    layer = sc.doc.Layers.FindIndex(layer_index)
    if layer is None:
        return -1
    for attr in ("RenderMaterialIndex", "MaterialIndex"):
        try:
            value = int(getattr(layer, attr))
        except Exception:
            continue
        if value >= 0:
            return value
    return -1


def bake_export_attributes(obj):
    """Copy object attrs with MaterialFromObject so SketchUp Export sees bitmaps.

    Most NP maple geometry is MaterialFromLayer. Rhino's SKP writer often emits
    only the layer colour for ByLayer objects even when the layer material has a
    localized JPEG — bake the resolved material onto the temporary export copy.
    Returns (attributes, baked) where baked is True when source/index changed.
    """
    attrs = obj.Attributes.Duplicate()
    from_object = Rhino.DocObjects.ObjectMaterialSource.MaterialFromObject
    source = attrs.MaterialSource
    resolved = -1
    if source == from_object and attrs.MaterialIndex >= 0:
        resolved = attrs.MaterialIndex
    else:
        resolved = layer_material_index(attrs.LayerIndex)
        if resolved < 0 and attrs.MaterialIndex >= 0:
            resolved = attrs.MaterialIndex
    if resolved < 0:
        return attrs, False
    baked = (source != from_object) or (attrs.MaterialIndex != resolved)
    attrs.MaterialSource = from_object
    attrs.MaterialIndex = resolved
    return attrs, baked


def clean_definition(idef, cache, temp_indices, include_object, suffix):
    """Reuse an intact definition or build a filtered copy, keeping nested transforms.

    Temporary copies also bake ByLayer/ByParent materials onto MaterialFromObject
    so exporters that only read object materials (SketchUp) get maple bitmaps.
    """
    if idef.Index in cache:
        return cache[idef.Index]
    cache[idef.Index] = None   # stops a block that contains itself from looping
    geometries = []
    attributes = []
    changed = False
    for obj in idef.GetObjects():
        if not include_object(obj):
            changed = True
            continue
        attrs, baked = bake_export_attributes(obj)
        if baked:
            changed = True
        if isinstance(obj, Rhino.DocObjects.InstanceObject):
            child = obj.InstanceDefinition
            if child is None:
                changed = True
                continue
            child_index = clean_definition(child, cache, temp_indices, include_object, suffix)
            if child_index is None:
                changed = True
                continue
            if child_index != child.Index:
                changed = True
            child_id = sc.doc.InstanceDefinitions[child_index].Id
            geometries.append(Rhino.Geometry.InstanceReferenceGeometry(child_id, obj.InstanceXform))
            attributes.append(attrs)
        else:
            geometries.append(obj.Geometry.Duplicate())
            attributes.append(attrs)
    if not geometries:
        result = None
    elif not changed:
        result = idef.Index
    else:
        result = sc.doc.InstanceDefinitions.Add(
            temp_definition_name(idef.Name, suffix), idef.Description or "",
            Rhino.Geometry.Point3d.Origin, geometries, attributes)
        if result < 0:
            raise RuntimeError("Could not build the cleaned copy of block {}".format(idef.Name))
        temp_indices.append(result)
    cache[idef.Index] = result
    return result


def remove_temp_definitions(indices):
    """Deletes the temporary definitions, outermost first."""
    for index in reversed(indices):
        try:
            sc.doc.InstanceDefinitions.Delete(index, True, True)
        except Exception:
            pass
        try:
            sc.doc.InstanceDefinitions.Purge(index)
        except Exception:
            pass


def export_origin(instance):
    """World point that should land on the origin of the file: where the product's
    SKU insertion marker sits (first one directly inside the block), else the block
    insertion point. Returns (point, ORIGIN_SKU | ORIGIN_SKU_MULTIPLE | ORIGIN_BLOCK)."""
    markers = []
    for obj in instance.InstanceDefinition.GetObjects():
        if not isinstance(obj, Rhino.DocObjects.InstanceObject):
            continue
        child = obj.InstanceDefinition
        if child is not None and (child.Name or "").lower() == SKU_INSERTION_BLOCK.lower():
            point = Rhino.Geometry.Point3d(obj.InsertionPoint)
            point.Transform(instance.InstanceXform)
            markers.append(point)
    if not markers:
        return instance.InsertionPoint, ORIGIN_BLOCK
    tolerance = sc.doc.ModelAbsoluteTolerance
    distinct = any(m.DistanceTo(markers[0]) > tolerance for m in markers[1:])
    return markers[0], (ORIGIN_SKU_MULTIPLE if distinct else ORIGIN_SKU)


def export_product(inst_id, out_path, include_object, suffix, write_selected):
    """Export only the cleaned instance, replacing the destination after validation."""
    instance = sc.doc.Objects.FindId(inst_id)
    if not isinstance(instance, Rhino.DocObjects.InstanceObject):
        return False
    if not include_object(instance):
        raise NothingToExport()

    stage_dir = None
    copy_id = None
    temp_indices = []
    try:
        clean_index = clean_definition(instance.InstanceDefinition, {}, temp_indices, include_object, suffix)
        if clean_index is None:
            raise NothingToExport()

        origin_point, origin_kind = export_origin(instance)
        to_origin = Rhino.Geometry.Transform.Translation(
            Rhino.Geometry.Point3d.Origin - origin_point)
        copy_attrs, _baked = bake_export_attributes(instance)
        copy_id = sc.doc.Objects.AddInstanceObject(
            clean_index, to_origin * instance.InstanceXform, copy_attrs)
        if not copy_id or not rs.IsObject(copy_id):
            return False

        rs.UnselectAllObjects()
        rs.SelectObject(copy_id)
        if list(rs.SelectedObjects() or []) != [copy_id]:
            raise RuntimeError("Could not select the temporary export copy")

        stage_dir = tempfile.mkdtemp(prefix=".np-export-", dir=os.path.dirname(out_path))
        staged_path = os.path.join(stage_dir, os.path.basename(out_path))
        check_cancelled()
        write_selected(staged_path)
        check_cancelled()
        replace_export(staged_path, out_path)
        return origin_kind
    finally:
        try:
            if copy_id and rs.IsObject(copy_id):
                rs.DeleteObject(copy_id)
            remove_temp_definitions(temp_indices)
        finally:
            if stage_dir:
                shutil.rmtree(stage_dir, ignore_errors=True)


def has_sku_marker(inst_id):
    instance = sc.doc.Objects.FindId(inst_id)
    if not isinstance(instance, Rhino.DocObjects.InstanceObject):
        return False
    return export_origin(instance)[1] != ORIGIN_BLOCK


def choose_jobs(jobs, format_name):
    """With products (blocks holding an SKU insertion marker) and other blocks
    (loose parts, fittings) both in the selection, asks whether the others should
    be exported too. Returns the jobs to run, or None when cancelled."""
    products = [job for job in jobs if has_sku_marker(job[0])]
    others = len(jobs) - len(products)
    if not products or not others:
        return jobs
    answer = rs.MessageBox(
        "{} of the {} selected blocks are products with an SKU insertion marker.\n"
        "The other {} have none (loose parts, fittings); they would be exported "
        "with their block insertion point as the origin.\n\n"
        "Export those {} as well?\n\nYes = everything, No = only the {} products.".format(
            len(products), len(jobs), others, others, len(products)),
        3 | 32, "Export blocks to " + format_name)
    if answer == 6:
        return jobs
    if answer == 7:
        print("Exporting the {} products only; {} blocks without an SKU insertion marker left out.".format(
            len(products), others))
        return products
    return None


def run_export(format_name, export_instance, geometry_description, before_batch, extension=None):
    ext = (extension or format_name).lower().lstrip(".")
    rs.UnselectAllObjects()

    objs = rs.GetObjects(
        "Select block instances to export as {0} (.{1})".format(format_name, ext),
        rs.filter.instance,
        preselect=False,
    )
    if not objs:
        return

    # Materialize a fixed list before creating any temporary copies.
    jobs, counts = plan_exports(list(objs))
    print("Selected {} instances: {} unique exports, {} repeated instances, "
          "{} construction markers, {} invalid objects.".format(
              len(objs), len(jobs), counts["duplicates"], counts["helpers"], counts["invalid"]))
    if not jobs:
        rs.MessageBox("No product blocks to export.\nConstruction markers such as "
                      "hole_insert are skipped.\nSelect the finished product blocks.")
        return

    jobs = choose_jobs(jobs, format_name)
    if jobs is None:
        return

    folder = rs.BrowseForFolder(
        message="Choose folder for {} exports".format(format_name),
        title="Export blocks to " + format_name,
    )
    if not folder:
        return

    folder = os.path.normpath(folder)
    if not os.path.isdir(folder):
        rs.MessageBox("Output folder is not valid:\n{}".format(folder))
        return

    exported = 0
    empty = []
    no_marker = []
    several_markers = []
    stopped = None
    if before_batch:
        before_batch()

    previous_redraw = rs.EnableRedraw(False)
    try:
        for index, (inst_id, safe_name) in enumerate(jobs, 1):
            out_path = os.path.join(folder, safe_name + "." + ext)
            try:
                check_cancelled()
                print("Export {}/{}: {} (Esc to stop)".format(index, len(jobs), safe_name))
                origin_kind = export_instance(inst_id, out_path)
                if not origin_kind:
                    raise RuntimeError("Could not prepare export copy")
                exported += 1
                if origin_kind == ORIGIN_BLOCK:
                    no_marker.append(safe_name)
                elif origin_kind == ORIGIN_SKU_MULTIPLE:
                    several_markers.append(safe_name)
                print("Saved: {}".format(out_path))
            except ExportCancelled:
                stopped = "Cancelled by user."
                break
            except NothingToExport:
                empty.append(safe_name)
                print("Skipped {}: no {} in it.".format(safe_name, geometry_description))
            except Exception as ex:
                stopped = "Stopped at {}: {}".format(safe_name, ex)
                break
    finally:
        rs.EnableRedraw(previous_redraw)

    msg = ("Exported: {} of {} unique blocks\nRepeated instances skipped: {}\n"
           "Construction markers skipped: {}\nInvalid objects skipped: {}\nFolder:\n{}").format(
               exported, len(jobs), counts["duplicates"], counts["helpers"], counts["invalid"], folder)
    def listed(names):
        text = ", ".join(names[:12])
        if len(names) > 12:
            text += " and {} more".format(len(names) - 12)
        return text

    msg += "\n\nOrigin at the SKU insertion marker: {}".format(exported - len(no_marker))
    if no_marker:
        msg += "\nNo {} inside, block insertion point used: {}".format(SKU_INSERTION_BLOCK, listed(no_marker))
    if several_markers:
        msg += "\nSeveral {} in different places, first one used: {}".format(
            SKU_INSERTION_BLOCK, listed(several_markers))
    if empty:
        msg += "\n\nNo {}, skipped: {}".format(geometry_description, listed(empty))
    if stopped:
        msg += "\n\n" + stopped
    rs.MessageBox(msg)


def run(format_name, export_instance, geometry_description, before_batch=None, extension=None):
    initial_sel = list(rs.SelectedObjects() or [])
    try:
        run_export(format_name, export_instance, geometry_description, before_batch, extension)
    except ExportCancelled:
        print("Export cancelled. No further files will be written.")
    except Exception as ex:
        rs.MessageBox("Export stopped:\n{}".format(ex))
    finally:
        rs.UnselectAllObjects()
        remaining = [obj for obj in initial_sel if rs.IsObject(obj)]
        if remaining:
            rs.SelectObjects(remaining)
