#! python 3
"""
Export selected block instances to SketchUp (.skp) files.

One file per distinct product block. Nested Rhino blocks stay nested (as
SketchUp components); geometry is not exploded. Construction helpers and
insertion markers are left out of the file so they do not show in SketchUp.
Setup layers are not turned off for the write (that made SketchUp drop most
nested product geometry).

Materials: Prefer MaterialFromLayer. Temporary export copies normalize
MaterialFromObject back to ByLayer when the object material is the same
packaged wood map as the layer (never bake ByLayer onto FromObject — that
made Rhino emit one materials/* folder per face and 60–90 MB SKPs). Maps are
localized once per unique source image under system temp. Rhino's SKP writer
still often leaves hasTexture="0" and may emit one materials/* folder per
layer that shares maple; after Export we inject packaged maple / plywood-edge
images once into the first matching folder and point every other material.xml
at that single file so the .skp stays ~0.4–2 MB with grain.

The origin of each file is the product's SKU insertion marker when it has one,
else the block insertion point. If a file with that name already exists, it is
overwritten after the new export succeeds.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

try:
    import importlib
except ImportError:
    importlib = None

import Rhino
import rhinoscriptsyntax as rs
import scriptcontext as sc
from System.Drawing import Color

SHARED_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
if SHARED_DIR not in sys.path:
    sys.path.insert(0, SHARED_DIR)

import np_product_export as product

# Force Update can replace shared/*.py while Rhino still holds the old module.
try:
    if importlib and hasattr(importlib, "reload"):
        product = importlib.reload(product)
    else:
        product = reload(product)  # noqa: F821 - IronPython 2.7
except Exception:
    pass


TEMP_SUFFIX = "__npskp__"
TEMP_PATTERN = re.compile(r"__npskp__\d*$")
PARK_SUFFIX = "__nporig__"
INSERTION_MARKERS = set(["skuinsertionpt", "blkinsertionpt"])

# Formats SketchUp/Rhino Export reliably embed.
SAFE_TEXTURE_EXTENSIONS = set([".jpg", ".jpeg", ".png"])
# Formats that previously hard-crashed Rhino 8's SketchUp writer via OpenImageIO.
UNSAFE_TEXTURE_EXTENSIONS = set([".tif", ".tiff", ".hdr", ".exr", ".tx"])

# Packaged NP wood maps (Documents/NP Rhino Scripts/materials after Force Update).
KNOWN_MATERIAL_FILES = (
    (("maple",), "29_maple plywood texture-seamless.jpg"),
    (("plywood", "edge"), "plywood_edge.png"),
    (("plywoodedge",), "plywood_edge.png"),
)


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


def materials_pack_dir():
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "materials"))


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
    pack = materials_pack_dir()
    if os.path.isdir(pack):
        dirs.append(pack)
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


def is_risky_texture_path(path):
    """Paths SketchUp/OpenImageIO often fails to open (cloud mounts, spaces)."""
    path = path or ""
    lower = path.lower()
    if " " in path or "\t" in path:
        return True
    markers = (
        "googledrive",
        "google drive",
        "cloudstorage",
        ".tmp.driveupload",
        "onedrive",
        "dropbox",
        "icloud",
        "shared drives",
    )
    return any(marker in lower for marker in markers)


def ascii_texture_basename(key, tag, ext):
    """Simple ASCII filename with no spaces for OpenImageIO / SketchUp."""
    safe_tag = re.sub(r"[^a-zA-Z0-9]+", "", tag or "tex") or "tex"
    safe_ext = ext if ext in SAFE_TEXTURE_EXTENSIONS else ".png"
    if safe_ext == ".jpeg":
        safe_ext = ".jpg"
    safe_key = re.sub(r"[^a-zA-Z0-9]+", "", str(key)) or "x"
    return "np_tex{}_{}{}".format(safe_key, safe_tag, safe_ext)


def texture_cache_key(path):
    """Stable key so one source image maps to one staged file for the write."""
    if not path:
        return None
    try:
        return os.path.normcase(os.path.abspath(path))
    except Exception:
        return os.path.normcase(path)


def guess_packaged_texture(mat_name):
    """Map NP material names to the packaged maple / edge images."""
    raw = (mat_name or "").lower()
    compact = re.sub(r"[^a-z0-9]+", "", raw)
    spaced = re.sub(r"[_\-]+", " ", raw)
    pack = materials_pack_dir()
    if not os.path.isdir(pack):
        return None
    for keys, filename in KNOWN_MATERIAL_FILES:
        if len(keys) == 1:
            key = keys[0]
            if key in spaced or key in compact:
                path = os.path.join(pack, filename)
                if os.path.isfile(path):
                    return os.path.abspath(path)
        else:
            if all(k in spaced or k in compact for k in keys):
                path = os.path.join(pack, filename)
                if os.path.isfile(path):
                    return os.path.abspath(path)
    return None


def classic_texture_filename(mat, texture_type):
    try:
        texture = mat.GetTexture(texture_type)
    except Exception:
        texture = None
    if texture is None:
        return ""
    return (getattr(texture, "FileName", None) or "").strip()


def render_texture_filename(rt):
    """Filename from a Rhino.Render.RenderTexture, if it has one."""
    if rt is None:
        return ""
    for attr in ("Filename", "FileName"):
        try:
            value = getattr(rt, attr, None)
            if callable(value):
                value = value()
            value = (value or "").strip() if isinstance(value, str) or value is None else str(value).strip()
            if value:
                return value
        except Exception:
            pass
    try:
        for field in rt.Fields:
            try:
                key = (getattr(field, "Name", None) or "").lower()
            except Exception:
                continue
            if "filename" not in key and key not in ("file", "path"):
                continue
            try:
                value = field.GetValue()
            except Exception:
                continue
            text = (str(value) if value is not None else "").strip()
            if text and text.lower() not in ("none", "null"):
                return text
    except Exception:
        pass
    return ""


def save_render_texture_image(rt, dest_path):
    """Bake a RenderTexture to a PNG via SaveAsImage when no file path exists."""
    if rt is None or not dest_path:
        return None
    try:
        ok = rt.SaveAsImage(dest_path, 1024, 1024, 32)
        if ok and os.path.isfile(dest_path) and os.path.getsize(dest_path) >= 32:
            return dest_path
    except Exception:
        pass
    try:
        ok = rt.SaveAsImage(dest_path, 1024, 1024)
        if ok and os.path.isfile(dest_path) and os.path.getsize(dest_path) >= 32:
            return dest_path
    except Exception:
        pass
    return None


def iter_render_basecolor_textures(rm):
    """Yield RenderTexture objects that look like the colour / wood map."""
    if rm is None:
        return
    slots = getattr(Rhino.Render.RenderMaterial, "StandardChildSlots", None)
    slot_names = ("Diffuse", "PbrBaseColor", "PBR_BaseColor", "BaseColor", "Color")
    if slots is not None:
        for name in slot_names:
            slot = getattr(slots, name, None)
            if slot is None:
                continue
            try:
                child = rm.GetTextureFromUsage(slot)
            except Exception:
                child = None
            if child is not None:
                yield child
    for child_name in (
        "bitmap-texture",
        "pbr-base-color-texture",
        "base-color-texture",
        "diffuse-texture",
        "color-texture",
    ):
        try:
            child = rm.FindChild(child_name)
        except Exception:
            child = None
        if child is not None:
            yield child


def collect_basecolor_sources(mat):
    """Paths / RenderTextures that may hold the wood / colour map for SketchUp.

    Physically Based materials often leave classic Material.FileName empty while
    the map lives on RenderMaterial children or SimulatedMaterial.
    """
    sources = []  # list of ("path"|"render", value)
    seen_paths = set()
    seen_render = set()

    def add_path(path):
        path = (path or "").strip()
        if not path:
            return
        key = os.path.normcase(path)
        if key in seen_paths:
            return
        seen_paths.add(key)
        sources.append(("path", path))

    def add_render(rt):
        if rt is None:
            return
        try:
            key = id(rt)
        except Exception:
            key = rt
        if key in seen_render:
            return
        seen_render.add(key)
        sources.append(("render", rt))
        filename = render_texture_filename(rt)
        if filename:
            add_path(filename)

    tt = Rhino.DocObjects.TextureType
    for type_name in ("Bitmap", "PBR_BaseColor"):
        texture_type = getattr(tt, type_name, None)
        if texture_type is None:
            continue
        add_path(classic_texture_filename(mat, texture_type))

    rm = None
    try:
        rm = mat.RenderMaterial
    except Exception:
        rm = None

    if rm is not None:
        for child in iter_render_basecolor_textures(rm):
            add_render(child)
        try:
            sim = rm.SimulatedMaterial(Rhino.Render.RenderTexture.TextureGeneration.Allow)
        except Exception:
            sim = None
        if sim is not None:
            try:
                bitmap = sim.GetBitmapTexture()
                if bitmap is not None:
                    add_path(getattr(bitmap, "FileName", None) or "")
            except Exception:
                pass
            for type_name in ("Bitmap", "PBR_BaseColor"):
                texture_type = getattr(tt, type_name, None)
                if texture_type is None:
                    continue
                try:
                    texture = sim.GetTexture(texture_type)
                except Exception:
                    texture = None
                if texture is not None:
                    add_path(getattr(texture, "FileName", None) or "")
            try:
                pbr = sim.PhysicallyBased
            except Exception:
                pbr = None
            if pbr is not None:
                for type_name in ("PBR_BaseColor", "Bitmap"):
                    texture_type = getattr(tt, type_name, None)
                    if texture_type is None:
                        continue
                    try:
                        texture = pbr.GetTexture(texture_type)
                    except Exception:
                        texture = None
                    if texture is not None:
                        add_path(getattr(texture, "FileName", None) or "")

    # Prefer packaged NP maps first when Drive/cloud links would break Export.
    guessed = guess_packaged_texture(getattr(mat, "Name", None))
    if guessed:
        sources.insert(0, ("path", guessed))
        seen_paths.add(os.path.normcase(guessed))

    return sources


def encode_texture_png(source_path, dest_png):
    """Re-encode any openable image to PNG (System.Drawing, then macOS sips)."""
    if not source_path or not dest_png:
        return None
    try:
        from System.Drawing import Bitmap
        from System.Drawing.Imaging import ImageFormat
        bitmap = Bitmap(source_path)
        try:
            if bitmap.Width > 0 and bitmap.Height > 0:
                bitmap.Save(dest_png, ImageFormat.Png)
                if os.path.isfile(dest_png) and os.path.getsize(dest_png) >= 32:
                    return dest_png
        finally:
            bitmap.Dispose()
    except Exception:
        pass

    if sys.platform == "darwin":
        try:
            result = subprocess.call(
                ["sips", "-s", "format", "png", source_path, "--out", dest_png],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result == 0 and os.path.isfile(dest_png) and os.path.getsize(dest_png) >= 32:
                return dest_png
        except Exception:
            pass
    return None


def copy_texture_simple(source_path, dest_path):
    """Copy a texture file; return dest_path when the copy looks valid."""
    try:
        shutil.copy2(source_path, dest_path)
        if os.path.isfile(dest_path) and os.path.getsize(dest_path) >= 32:
            return dest_path
    except Exception:
        pass
    return None


def stage_safe_texture(source_path, stage_dir, mat_index, tag, preferred_fallback=None,
                       cache=None):
    """Copy or re-encode a texture to system temp with an ASCII name.

    Google Drive / spaces paths often exist for os.path.isfile but fail inside
    Rhino's SketchUp writer. Always stage a local simple-named copy for Export.
    When cache is provided, the same absolute source path reuses one staged file
    for the whole write (one maple JPEG shared across every material/layer).
    """
    if not stage_dir:
        return None

    candidates = []
    for path in (preferred_fallback, source_path):
        if not path:
            continue
        resolved = resolve_texture_path(path) if not os.path.isfile(path) else os.path.abspath(path)
        if not resolved:
            resolved = resolve_texture_path(path)
        if resolved and resolved not in candidates:
            # Prefer non-risky (local, no spaces) sources first.
            if is_risky_texture_path(resolved):
                candidates.append(resolved)
            else:
                candidates.insert(0, resolved)

    if preferred_fallback:
        packaged = resolve_texture_path(preferred_fallback) if not os.path.isfile(preferred_fallback) else os.path.abspath(preferred_fallback)
        if packaged and packaged not in candidates:
            candidates.insert(0, packaged)

    for resolved in candidates:
        key = texture_cache_key(resolved)
        if cache is not None and key and key in cache:
            return cache[key]
        ext = texture_extension(resolved)
        file_key = abs(hash(key)) % 100000000 if key else int(mat_index)
        if is_safe_texture(resolved):
            dest = os.path.join(stage_dir, ascii_texture_basename(file_key, tag, ext))
            staged = copy_texture_simple(resolved, dest)
            if staged:
                if cache is not None and key:
                    cache[key] = staged
                return staged
        # Unsafe / unreadable — try re-encode from this candidate.
        dest_png = os.path.join(stage_dir, ascii_texture_basename(file_key, tag, ".png"))
        encoded = encode_texture_png(resolved, dest_png)
        if encoded:
            if cache is not None and key:
                cache[key] = encoded
            return encoded
    return None


def stage_from_render_texture(rt, stage_dir, mat_index, tag, preferred_fallback=None,
                              cache=None):
    filename = render_texture_filename(rt)
    if filename:
        staged = stage_safe_texture(
            filename, stage_dir, mat_index, tag,
            preferred_fallback=preferred_fallback, cache=cache)
        if staged:
            return staged
    dest_png = os.path.join(
        stage_dir, ascii_texture_basename(int(mat_index), tag + "bake", ".png"))
    return save_render_texture_image(rt, dest_png)


def extract_basecolor_file(mat, stage_dir, mat_index, cache=None):
    """Return an absolute local JPEG/PNG path for this material's colour map."""
    packaged = guess_packaged_texture(getattr(mat, "Name", None))
    for kind, value in collect_basecolor_sources(mat):
        if kind == "path":
            staged = stage_safe_texture(
                value, stage_dir, mat_index, "base",
                preferred_fallback=packaged, cache=cache)
            if staged:
                return staged
        elif kind == "render":
            staged = stage_from_render_texture(
                value, stage_dir, mat_index, "base",
                preferred_fallback=packaged, cache=cache)
            if staged:
                return staged
    if packaged:
        return stage_safe_texture(
            packaged, stage_dir, mat_index, "base", cache=cache)
    return None


def set_material_file_texture(mat, texture_type, path):
    texture = Rhino.DocObjects.Texture()
    if path:
        texture.FileName = path
    try:
        return bool(mat.SetTexture(texture, texture_type))
    except Exception:
        return False


def iter_render_texture_children(rm):
    """Yield RenderTexture children that may hold a file map."""
    if rm is None:
        return
    seen = set()

    def emit(child):
        if child is None:
            return
        try:
            key = id(child)
        except Exception:
            key = child
        if key in seen:
            return
        seen.add(key)
        yield child

    slots = getattr(Rhino.Render.RenderMaterial, "StandardChildSlots", None)
    if slots is not None:
        for name in ("Diffuse", "PbrBaseColor", "PBR_BaseColor", "BaseColor", "Color", "Bump"):
            slot = getattr(slots, name, None)
            if slot is None:
                continue
            try:
                child = rm.GetTextureFromUsage(slot)
            except Exception:
                child = None
            for item in emit(child):
                yield item
    for child_name in (
        "bitmap-texture",
        "pbr-base-color-texture",
        "base-color-texture",
        "diffuse-texture",
        "color-texture",
        "bump-texture",
    ):
        try:
            child = rm.FindChild(child_name)
        except Exception:
            child = None
        for item in emit(child):
            yield item


def set_render_texture_filename(rt, path):
    """Point a RenderTexture.Filename at a local staged file for Export."""
    if rt is None or not path:
        return False
    try:
        contexts = Rhino.Render.RenderContent.ChangeContexts
        context = getattr(contexts, "Program", None) or getattr(contexts, "Ignore", None)
        if context is not None:
            rt.BeginChange(context)
        try:
            rt.Filename = path
        finally:
            if context is not None:
                rt.EndChange()
        current = (getattr(rt, "Filename", None) or "").strip()
        return os.path.normcase(current) == os.path.normcase(path)
    except Exception:
        return False


def apply_basecolor_to_sketchup_slots(mat, path):
    """Point classic bitmap + PBR_BaseColor + RenderMaterial at the staged map."""
    ok = False
    try:
        if mat.SetBitmapTexture(path):
            ok = True
    except Exception:
        pass
    pbr_type = getattr(Rhino.DocObjects.TextureType, "PBR_BaseColor", None)
    if pbr_type is not None:
        if set_material_file_texture(mat, pbr_type, path):
            ok = True
    bitmap_type = getattr(Rhino.DocObjects.TextureType, "Bitmap", None)
    if bitmap_type is not None and not ok:
        if set_material_file_texture(mat, bitmap_type, path):
            ok = True
    try:
        rm = mat.RenderMaterial
    except Exception:
        rm = None
    if rm is not None:
        for child in iter_render_texture_children(rm):
            if set_render_texture_filename(child, path):
                ok = True
    return ok


def snapshot_material(mat):
    """Capture diffuse + classic + RenderMaterial filenames for restore."""
    textures = []
    for texture_type in texture_types():
        filename = classic_texture_filename(mat, texture_type)
        textures.append((texture_type, filename))
    render_files = []
    try:
        rm = mat.RenderMaterial
    except Exception:
        rm = None
    if rm is not None:
        for child in iter_render_texture_children(rm):
            render_files.append((child, render_texture_filename(child)))
    return {
        "diffuse": mat.DiffuseColor,
        "textures": textures,
        "render_files": render_files,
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
    for child, filename in snapshot.get("render_files") or []:
        if not filename:
            continue
        set_render_texture_filename(child, filename)


def clear_all_file_textures(mat):
    cleared = 0
    for texture_type in texture_types():
        filename = classic_texture_filename(mat, texture_type)
        if not filename:
            continue
        if set_material_file_texture(mat, texture_type, ""):
            cleared += 1
    return cleared


def with_textures_prepared(export_path, callback):
    """Stage local ASCII-named texture copies and retarget materials for Export.

    Drive / spaces FileNames often resolve on disk but fail inside OpenImageIO.
    We copy each unique source image once under system temp, retarget classic +
    RenderMaterial Filename (MaterialFromLayer keeps using the same table entry),
    then restore the original links after the write.
    """
    backups = []
    types = texture_types()
    tex_dir = None
    prepared = 0
    cleared = 0
    localized = 0
    baked_solid = 0
    shared_cache = {}
    try:
        # Always system temp — never beside the user's export / iCloud folder.
        tex_dir = tempfile.mkdtemp(prefix="np-skp-tex-")

        for index in range(sc.doc.Materials.Count):
            mat = sc.doc.Materials[index]
            if mat is None:
                continue
            snap = snapshot_material(mat)
            backups.append((index, snap))

            base_path = extract_basecolor_file(mat, tex_dir, index, cache=shared_cache)
            base_types = set()
            for type_name in ("Bitmap", "PBR_BaseColor"):
                texture_type = getattr(Rhino.DocObjects.TextureType, type_name, None)
                if texture_type is not None:
                    base_types.add(texture_type)

            if base_path:
                # Keep original diffuse unless texture prep fails — cyan NP-Maple
                # diffuse is what SketchUp shows when the map does not embed.
                if apply_basecolor_to_sketchup_slots(mat, base_path):
                    prepared += 1
                    localized += 1
            else:
                try:
                    mat.DiffuseColor = material_solid_colour(mat)
                except Exception:
                    pass
                # No extractable map — clear dangling classic links and keep solid.
                cleared += clear_all_file_textures(mat)
                baked_solid += 1

            # Secondary slots: stage local ASCII copies; never leave Drive paths.
            packaged = guess_packaged_texture(getattr(mat, "Name", None))
            for texture_type in types:
                if base_path and texture_type in base_types:
                    continue
                filename = classic_texture_filename(mat, texture_type)
                if not filename:
                    continue
                staged = stage_safe_texture(
                    filename, tex_dir, index, "t{}".format(int(texture_type)),
                    preferred_fallback=packaged, cache=shared_cache)
                if staged and set_material_file_texture(mat, texture_type, staged):
                    prepared += 1
                    localized += 1
                    continue
                # Do not re-point at the original risky path — that is what breaks Export.
                if set_material_file_texture(mat, texture_type, ""):
                    cleared += 1

            sc.doc.Materials.Modify(mat, index, True)

        print(
            "SketchUp materials: {} texture(s) prepared, {} localized to ASCII "
            "paths ({} unique file(s)), {} cleared, {} solid-only "
            "(restored after write).".format(
                prepared, localized, len(shared_cache), cleared, baked_solid))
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
        product.remove_tree(tex_dir)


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


def image_average_rgb(path, fallback=(230, 193, 158)):
    """Sample a texture for SketchUp material.xml colour / avgColor."""
    try:
        from System.Drawing import Bitmap
        bitmap = Bitmap(path)
        try:
            width = max(1, int(bitmap.Width))
            height = max(1, int(bitmap.Height))
            step_x = max(1, width // 16)
            step_y = max(1, height // 16)
            total_r = total_g = total_b = count = 0
            y = 0
            while y < height:
                x = 0
                while x < width:
                    c = bitmap.GetPixel(x, y)
                    total_r += int(c.R)
                    total_g += int(c.G)
                    total_b += int(c.B)
                    count += 1
                    x += step_x
                y += step_y
            if count:
                return (
                    max(0, min(255, total_r // count)),
                    max(0, min(255, total_g // count)),
                    max(0, min(255, total_b // count)),
                )
        finally:
            bitmap.Dispose()
    except Exception:
        pass
    return fallback


def avg_color_u32(rgb):
    r, g, b = rgb
    return 0xFF000000 | (int(r) << 16) | (int(g) << 8) | int(b)


def sketchup_textured_material_xml(name, filename, rgb, avg, image_path=None):
    path = image_path or ("./" + filename)
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="no" ?>\n'
        '<materialDocument xmlns="http://sketchup.google.com/schemas/sketchup/1.0/material" '
        'xmlns:mat="http://sketchup.google.com/schemas/sketchup/1.0/material">\n'
        '  <mat:material name="{name}" type="1" workflow="0" colorRed="{r}" colorGreen="{g}" '
        'colorBlue="{b}" colorizeType="0" trans="1" useTrans="0" hasTexture="1">\n'
        '    <mat:texture textureFilename="{filename}" xScale="48" yScale="48" avgColor="{avg}">\n'
        '      <mat:images>\n'
        '        <mat:image id="1" path="{path}" file_name="{filename}" />\n'
        '      </mat:images>\n'
        '    </mat:texture>\n'
        '  </mat:material>\n'
        '</materialDocument>\n'
    ).format(
        name=name, filename=filename, path=path,
        r=rgb[0], g=rgb[1], b=rgb[2], avg=avg)


def packaged_texture_for_sketchup_material(folder_name):
    """Map a materials/<folder> name from an exported .skp to a packaged image."""
    if not folder_name:
        return None, None
    base = re.sub(r"_\d+$", "", folder_name)
    for candidate in (folder_name, base):
        path = guess_packaged_texture(candidate)
        if not path:
            continue
        ext = texture_extension(path)
        low = candidate.lower()
        compact = re.sub(r"[^a-z0-9]+", "", low)
        if "maple" in low or "maple" in compact:
            return path, "maple{}".format(ext if ext else ".jpg")
        if "edge" in low or "edge" in compact:
            return path, "plywood_edge{}".format(ext if ext else ".png")
        return path, "texture{}".format(ext if ext else ".jpg")
    return None, None


# Healthy NP product SKPs are ~0.4–2 MB after one maple embed. 0.1.104 MaterialFromObject
# bake copied the JPEG into hundreds of materials/* folders (60–90 MB). When Rhino
# emits many maple folders (one per layer sharing the map), we store the JPEG once
# in the first folder and point sibling material.xml files at it.
MAX_REASONABLE_SKP_BYTES = 12 * 1024 * 1024
MAX_INLINE_EMBEDS_PER_SOURCE = 12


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


def material_wood_key(mat_index):
    """Stable key for a material's packaged / bitmap wood map, or None."""
    if mat_index is None or mat_index < 0:
        return None
    try:
        mat = sc.doc.Materials[mat_index]
    except Exception:
        return None
    if mat is None:
        return None
    packaged = guess_packaged_texture(getattr(mat, "Name", None))
    if packaged:
        return texture_cache_key(packaged)
    for type_name in ("Bitmap", "PBR_BaseColor"):
        texture_type = getattr(Rhino.DocObjects.TextureType, type_name, None)
        if texture_type is None:
            continue
        filename = classic_texture_filename(mat, texture_type)
        if not filename:
            continue
        resolved = resolve_texture_path(filename)
        if not resolved:
            continue
        base = os.path.basename(resolved).lower()
        if "maple" in base:
            maple = guess_packaged_texture("maple")
            return texture_cache_key(maple or resolved)
        if "edge" in base and "plywood" in base:
            edge = guess_packaged_texture("plywood edge")
            return texture_cache_key(edge or resolved)
        return texture_cache_key(resolved)
    return None


def normalize_sketchup_attributes(obj):
    """Prefer MaterialFromLayer when object material matches the layer wood map.

    Temporary export copies only — the live document is not modified. Collapses
    leftover MaterialFromObject maple copies onto ByLayer so Rhino's writer does
    not invent a materials/* folder per face.
    """
    attrs = obj.Attributes.Duplicate()
    sources = Rhino.DocObjects.ObjectMaterialSource
    source = attrs.MaterialSource
    if source == sources.MaterialFromLayer:
        return attrs, False

    layer_mat = layer_material_index(attrs.LayerIndex)
    if source == sources.MaterialFromParent:
        if layer_mat >= 0:
            attrs.MaterialSource = sources.MaterialFromLayer
            return attrs, True
        return attrs, False

    obj_mat = attrs.MaterialIndex if source == sources.MaterialFromObject else -1
    if obj_mat < 0:
        if layer_mat >= 0:
            attrs.MaterialSource = sources.MaterialFromLayer
            return attrs, True
        return attrs, False

    if obj_mat == layer_mat:
        attrs.MaterialSource = sources.MaterialFromLayer
        return attrs, True

    obj_key = material_wood_key(obj_mat)
    layer_key = material_wood_key(layer_mat) if layer_mat >= 0 else None
    if obj_key and obj_key == layer_key:
        attrs.MaterialSource = sources.MaterialFromLayer
        return attrs, True
    return attrs, False


def embed_textures_into_skp(skp_path):
    """Inject packaged wood maps into a Rhino-exported .skp (zip).

    Rhino's SketchUp writer emits hasTexture=\"0\" colour-only materials even when
    Material.FileName is a valid local JPEG. SketchUp-authored files store the
    image under materials/<Name>/ and set hasTexture=\"1\". We rewrite the zip
    after Export. When many materials/* folders share one wood map (typical when
    dozens of layers use NP-Maple), the JPEG is stored once in the first folder
    and sibling material.xml files use a relative path to it — never copy the
    image into every folder (that is the 0.1.104 bloat failure).
    """
    if not skp_path or not os.path.isfile(skp_path) or not zipfile.is_zipfile(skp_path):
        return 0

    work = tempfile.mkdtemp(prefix="np-skp-embed-")
    embedded = 0
    try:
        with zipfile.ZipFile(skp_path, "r") as zin:
            zin.extractall(work)
        materials_root = os.path.join(work, "materials")
        if not os.path.isdir(materials_root):
            return 0

        rgb_cache = {}
        groups = {}
        for folder in os.listdir(materials_root):
            mat_dir = os.path.join(materials_root, folder)
            xml_path = os.path.join(mat_dir, "material.xml")
            if not os.path.isdir(mat_dir) or not os.path.isfile(xml_path):
                continue
            source, filename = packaged_texture_for_sketchup_material(folder)
            if not source or not filename or not os.path.isfile(source):
                continue
            key = texture_cache_key(source) or source
            groups.setdefault(key, []).append(
                (folder, mat_dir, xml_path, source, filename, key))

        for key, items in groups.items():
            source = items[0][3]
            filename = items[0][4]
            if source not in rgb_cache:
                rgb_cache[source] = image_average_rgb(source)
            rgb = rgb_cache[source]
            use_shared = len(items) > MAX_INLINE_EMBEDS_PER_SOURCE
            canonical_image = None
            if use_shared:
                canonical_dir = items[0][1]
                canonical_image = os.path.join(canonical_dir, filename)
                try:
                    shutil.copy2(source, canonical_image)
                except Exception:
                    continue
                if not os.path.isfile(canonical_image) or os.path.getsize(canonical_image) < 32:
                    continue
                print(
                    "SketchUp materials: {} folders share {}; embedding once in "
                    "{} and linking the rest (keeps .skp small).".format(
                        len(items), os.path.basename(key), items[0][0]))

            for index, (_folder, mat_dir, xml_path, _source, filename, _key) in enumerate(items):
                try:
                    existing = open(xml_path, "r").read()
                except Exception:
                    existing = ""
                match = re.search(r'name="([^"]+)"', existing)
                mat_name = match.group(1) if match else os.path.basename(mat_dir)
                if use_shared:
                    if index == 0:
                        image_path = "./" + filename
                    else:
                        image_path = os.path.relpath(
                            canonical_image, mat_dir).replace("\\", "/")
                else:
                    dest_image = os.path.join(mat_dir, filename)
                    try:
                        shutil.copy2(source, dest_image)
                    except Exception:
                        continue
                    if not os.path.isfile(dest_image) or os.path.getsize(dest_image) < 32:
                        continue
                    image_path = "./" + filename
                try:
                    open(xml_path, "w").write(
                        sketchup_textured_material_xml(
                            mat_name, filename, rgb, avg_color_u32(rgb),
                            image_path=image_path))
                except Exception:
                    continue
                embedded += 1

        if embedded <= 0:
            return 0

        fd, tmp_skp = tempfile.mkstemp(prefix="np-skp-", suffix=".skp")
        os.close(fd)
        try:
            with zipfile.ZipFile(tmp_skp, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                for root, _dirs, files in os.walk(work):
                    for name in files:
                        full = os.path.join(root, name)
                        rel = os.path.relpath(full, work).replace("\\", "/")
                        zout.write(full, rel)
            if hasattr(os, "replace"):
                os.replace(tmp_skp, skp_path)
            else:
                if os.path.isfile(skp_path):
                    os.remove(skp_path)
                os.rename(tmp_skp, skp_path)
        finally:
            if os.path.isfile(tmp_skp):
                try:
                    os.remove(tmp_skp)
                except Exception:
                    pass
        return embedded
    finally:
        product.remove_tree(work)


def validate_skp_staged(staged_path, out_path):
    """Block promoting corrupt or texture-bloated SketchUp writes."""
    product.validate_staged_file(
        staged_path, out_path, min_bytes=64, max_bytes=MAX_REASONABLE_SKP_BYTES)
    if not zipfile.is_zipfile(staged_path):
        raise RuntimeError(
            "Staged SketchUp file for {} is not a valid zip/.skp — refusing to overwrite.".format(
                os.path.basename(out_path)))


def write_skp(path):
    """Export via Rhino Export, then inject wood textures into the .skp zip."""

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

    def do_write_and_embed():
        with_clean_temp_names(do_write)
        embedded = embed_textures_into_skp(path)
        print(
            "SketchUp materials: embedded texture(s) into {} material folder(s) "
            "inside the .skp (Rhino Export leaves hasTexture=0).".format(embedded))

    with_textures_prepared(path, do_write_and_embed)


def export_instance(inst_id, out_path):
    return product.export_product(
        inst_id, out_path, include_object, TEMP_SUFFIX, write_skp,
        validate_staged=validate_skp_staged,
        rewrite_attributes=normalize_sketchup_attributes)


def main():
    product.run("SketchUp", export_instance, "geometry", extension="skp")


if __name__ == "__main__":
    main()
