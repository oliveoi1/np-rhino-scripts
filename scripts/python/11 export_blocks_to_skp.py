#! python 3
"""
Export selected block instances to SketchUp (.skp) files.

One file per distinct product block. Nested Rhino blocks stay nested (as
SketchUp components); geometry is not exploded. Construction helpers and
insertion markers are left out of the file so they do not show in SketchUp.
Setup layers are not turned off for the write (that made SketchUp drop most
nested product geometry).

Materials: Prefer MaterialFromLayer. Temporary export copies normalize
MaterialFromObject back to ByLayer when the object wood map matches the layer.
Layers that share one packaged wood map are temporarily retargeted to a single
material table entry so Rhino does not emit hundreds of maple materials/*.
0.1.108 still pointed materials at /var/folders/.../np-skp-tex-* during Export
so Rhino wrote those abs paths into material.xml; post-export rewrite was
supposed to scrub them but SketchUp still asked for the temp files in practice.
0.1.109 never feeds file textures to Rhino Export: bake diffuse colour, clear
every Bitmap/PBR Filename, Export solids, then inject packaged maps as
path="./file" next to material.xml. Final .skp is refused if any np-skp-tex /
/var/folders / ../ texture path remains. Keep ~0.4–2 MB (no per-face JPEG
copies, no cross-folder ../ links SketchUp cannot resolve).
0.1.110: Rhino's .skp is not a bare zip — it starts with a ~69-byte
"SketchUp Model" / version / VFF header, then the zip. Rebuilding the archive
with zipfile alone dropped that header and SketchUp opened with
"This does not appear to be a SketchUp model!". Texture inject now rewrites
only the zip body and prepends the original Rhino header; exports without
that header are refused.
0.1.111: SketchUp "file integrity" / validity after 0.1.110 was not a zip CRC
issue — Details showed "The camera for CViewPage (…) is not valid". Rhino was
exporting NamedViews whose CameraTarget is ON_UNSET_VALUE (-1.234321e+308) and
ortho height Inf (e.g. SK1 / Scene 2). Those land in model.dat unchanged by the
texture rewrite. Export now suspends NamedViews for the SketchUp write, refuses
files whose model.dat still contains Rhino unset doubles, and when reinjecting
textures copies through unchanged zip members (including model.dat) with their
original compressed bytes / ZipInfo instead of recompressing everything.

The origin of each file is the product's SKU insertion marker when it has one,
else the block insertion point. If a file with that name already exists, it is
overwritten after the new export succeeds.
"""

import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib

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
    """Strip classic + RenderMaterial file maps so Export cannot write abs paths.

    SketchUp-only. GLB export (11c) must NOT call this -- Rhino's glTF writer
    needs Filename slots to embed baseColorTexture. See shared/np_material_textures.py
    with_textures_for_glb, which stages local maps and keeps filenames.
    """
    cleared = 0
    for texture_type in texture_types():
        filename = classic_texture_filename(mat, texture_type)
        if not filename:
            continue
        if set_material_file_texture(mat, texture_type, ""):
            cleared += 1
    try:
        rm = mat.RenderMaterial
    except Exception:
        rm = None
    if rm is not None:
        for child in iter_render_texture_children(rm):
            if not render_texture_filename(child):
                continue
            if set_render_texture_filename(child, ""):
                cleared += 1
    return cleared


def with_textures_prepared(export_path, callback):
    """Bake diffuse colours and stage texture bytes — but Export with NO file maps.

    Drive / spaces FileNames break OpenImageIO. Staging under np-skp-tex-* and
    pointing Rhino at those abs paths (0.1.108) made Export write the same abs
    paths into material.xml; SketchUp then asked for missing temp files even
    after a post-export rewrite. So we only use the stage dir as a byte source
    for post-export embed: bake DiffuseColor from the map, clear every classic
    + RenderMaterial Filename, Export solids, then pack path=\"./file\" into the
    .skp. Original material links are restored after the write.

    callback(tex_dir) receives the stage directory so post-export embed can copy
    those bytes into the .skp before this finally block deletes the stage.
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
        # Kept only as embed source bytes; materials must NOT point here during Export.
        tex_dir = tempfile.mkdtemp(prefix="np-skp-tex-")

        for index in range(sc.doc.Materials.Count):
            mat = sc.doc.Materials[index]
            if mat is None:
                continue
            snap = snapshot_material(mat)
            backups.append((index, snap))

            base_path = extract_basecolor_file(mat, tex_dir, index, cache=shared_cache)
            packaged = guess_packaged_texture(getattr(mat, "Name", None))

            # Stage secondary slots into tex_dir for embed — do not assign to mat.
            for texture_type in types:
                filename = classic_texture_filename(mat, texture_type)
                if not filename:
                    continue
                staged = stage_safe_texture(
                    filename, tex_dir, index, "t{}".format(int(texture_type)),
                    preferred_fallback=packaged, cache=shared_cache)
                if staged:
                    localized += 1

            if base_path:
                try:
                    mat.DiffuseColor = Color.FromArgb(
                        *image_average_rgb(base_path))
                except Exception:
                    try:
                        mat.DiffuseColor = material_solid_colour(mat)
                    except Exception:
                        pass
                prepared += 1
            else:
                try:
                    mat.DiffuseColor = material_solid_colour(mat)
                except Exception:
                    pass
                baked_solid += 1

            # Critical: Rhino Export must see empty FileNames so material.xml
            # never gets /var/folders/.../np-skp-tex-*/np_tex*.
            cleared += clear_all_file_textures(mat)
            sc.doc.Materials.Modify(mat, index, True)

        print(
            "SketchUp materials: {} colour-baked, {} staged for embed "
            "({} unique file(s)), {} file-slot(s) cleared before Export, "
            "{} solid-only (file maps restored after write; textures injected "
            "as relative ./ paths into the .skp).".format(
                prepared, localized, len(shared_cache), cleared, baked_solid))
        return callback(tex_dir)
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
    # SketchUp only reliably resolves textures next to material.xml (./file).
    path = image_path or ("./" + filename)
    if not path.startswith("./"):
        path = "./" + os.path.basename(path.replace("\\", "/"))
    filename = os.path.basename(filename.replace("\\", "/"))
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


def sketchup_solid_material_xml(name, rgb):
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="no" ?>\n'
        '<materialDocument xmlns="http://sketchup.google.com/schemas/sketchup/1.0/material" '
        'xmlns:mat="http://sketchup.google.com/schemas/sketchup/1.0/material">\n'
        '  <mat:material name="{name}" type="1" workflow="0" colorRed="{r}" colorGreen="{g}" '
        'colorBlue="{b}" colorizeType="0" trans="1" useTrans="0" hasTexture="0" />\n'
        '</materialDocument>\n'
    ).format(name=name, r=rgb[0], g=rgb[1], b=rgb[2])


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


def material_xml_image_path(xml_text):
    match = re.search(r'\bpath="([^"]+)"', xml_text or "")
    return match.group(1) if match else ""


def is_external_texture_path(path):
    """True when SketchUp would need a file outside the .skp archive."""
    if not path:
        return False
    normalized = path.replace("\\", "/")
    if normalized.startswith("./"):
        return False
    # Cross-folder links inside the zip are not reliable in SketchUp.
    if normalized.startswith("../"):
        return True
    if os.path.isabs(path) or normalized.startswith("/"):
        return True
    lower = normalized.lower()
    return (
        "np-skp-tex" in lower
        or "/var/folders/" in lower
        or "/private/var/" in lower
        or (len(path) >= 3 and path[1] == ":" and path[2] in ("/", "\\"))
    )


def embed_dest_filename(source_path, preferred_name=None):
    if preferred_name:
        return os.path.basename(preferred_name.replace("\\", "/"))
    ext = texture_extension(source_path) or ".jpg"
    if ext == ".jpeg":
        ext = ".jpg"
    base = os.path.basename(source_path or "").lower()
    if "maple" in base:
        return "maple{}".format(ext)
    if "edge" in base or "plywood" in base:
        return "plywood_edge{}".format(ext)
    return "texture{}".format(ext)


def resolve_embed_source(folder, xml_text, stage_dir=None):
    """Pick durable bytes for a materials/* folder: packaged map or Rhino abs path."""
    packaged_source, packaged_name = packaged_texture_for_sketchup_material(folder)
    xml_path = material_xml_image_path(xml_text)
    abs_source = None
    if xml_path and is_external_texture_path(xml_path):
        if os.path.isfile(xml_path):
            abs_source = xml_path
        elif stage_dir:
            candidate = os.path.join(stage_dir, os.path.basename(xml_path.replace("\\", "/")))
            if os.path.isfile(candidate):
                abs_source = candidate

    if packaged_source and os.path.isfile(packaged_source):
        return packaged_source, embed_dest_filename(packaged_source, packaged_name)
    if abs_source:
        return abs_source, embed_dest_filename(abs_source, packaged_name)
    return None, None


# Healthy NP product SKPs are ~0.4–2 MB after one maple embed. 0.1.104 MaterialFromObject
# bake copied the JPEG into hundreds of materials/* folders (60–90 MB). Consolidate layers
# onto one wood material before Export; never use cross-folder ../ texture links.
MAX_REASONABLE_SKP_BYTES = 12 * 1024 * 1024
# With layer consolidation, one maple + one edge folder is typical. Keep a tiny
# inline budget so a partial miss still stays near ~0.4–2 MB (not 60–90 MB).
MAX_INLINE_EMBEDS_PER_SOURCE = 2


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


def with_wood_layers_consolidated(callback):
    """Temporarily point every layer sharing a wood map at one material index.

    Stops Rhino's SKP writer from emitting NP-Maple_2…NP-Maple_250 folders for
    layers that all use the same packaged JPEG. Restores layer indices after.
    """
    key_to_canonical = {}
    for index in range(sc.doc.Materials.Count):
        key = material_wood_key(index)
        if key and key not in key_to_canonical:
            key_to_canonical[key] = index

    backups = []
    remapped = 0
    for layer in list(sc.doc.Layers):
        if layer is None:
            continue
        try:
            if layer.IsDeleted:
                continue
        except Exception:
            pass
        try:
            layer_index = layer.Index
        except Exception:
            continue
        mat_idx = layer_material_index(layer_index)
        key = material_wood_key(mat_idx)
        if not key:
            continue
        canonical = key_to_canonical.get(key)
        if canonical is None or canonical == mat_idx:
            continue
        snap = {}
        for attr in ("RenderMaterialIndex", "MaterialIndex"):
            if not hasattr(layer, attr):
                continue
            try:
                snap[attr] = int(getattr(layer, attr))
            except Exception:
                continue
        if not snap:
            continue
        backups.append((layer_index, snap))
        for attr in snap:
            try:
                setattr(layer, attr, canonical)
            except Exception:
                pass
        try:
            sc.doc.Layers.Modify(layer, layer_index, True)
        except Exception:
            try:
                sc.doc.Layers.Modify(layer, layer_index, False)
            except Exception:
                pass
        remapped += 1

    if remapped:
        print(
            "SketchUp materials: consolidated {} layer(s) onto shared wood "
            "material(s) for Export.".format(remapped))
    try:
        return callback()
    finally:
        for layer_index, snap in backups:
            try:
                layer = sc.doc.Layers.FindIndex(layer_index)
                if layer is None:
                    continue
                for attr, value in snap.items():
                    try:
                        setattr(layer, attr, value)
                    except Exception:
                        pass
                try:
                    sc.doc.Layers.Modify(layer, layer_index, True)
                except Exception:
                    sc.doc.Layers.Modify(layer, layer_index, False)
            except Exception:
                pass


# Rhino ON_UNSET_VALUE as little-endian IEEE754 (matches exported model.dat).
RHINO_UNSET_DOUBLE_LE = struct.pack("<d", -1.23432101234321e308)


def with_named_views_suspended(callback):
    """Remove NamedViews for SketchUp Export, then restore them.

    Rhino exports every NamedView as a SketchUp CViewPage. Views whose camera
    target is ON_UNSET_VALUE (common for half-baked assembly scenes like SK1 /
    Scene 2) make SketchUp report: \"The camera for CViewPage is not valid\".
    Product SKPs do not need those scenes — suspend the table for Export only.
    """
    table = getattr(sc.doc, "NamedViews", None)
    if table is None:
        return callback()

    saved = []
    try:
        count = int(table.Count)
    except Exception:
        count = 0
    for index in range(count):
        try:
            info = table[index]
        except Exception:
            continue
        try:
            saved.append(Rhino.DocObjects.ViewInfo(info))
        except Exception:
            try:
                saved.append(info)
            except Exception:
                pass

    removed = 0
    try:
        while True:
            try:
                remaining = int(table.Count)
            except Exception:
                break
            if remaining <= 0:
                break
            try:
                ok = table.Delete(0)
            except Exception:
                ok = False
            if not ok:
                if hasattr(table, "Clear"):
                    try:
                        table.Clear()
                    except Exception:
                        pass
                break
            removed += 1
        if removed:
            print(
                "SketchUp export: suspended {} NamedView(s) so SketchUp does "
                "not inherit invalid scene cameras.".format(removed))
        return callback()
    finally:
        for info in saved:
            try:
                table.Add(info)
            except Exception:
                pass


def skp_container_prefix(data):
    """Bytes before the ZIP local-file header (SketchUp Model / VFF), or empty."""
    if not data:
        return b""
    pk = data.find(b"PK\x03\x04")
    if pk <= 0:
        return b""
    return data[:pk]


def skp_has_sketchup_header(path):
    """True when the file starts with the SketchUp Model marker SketchUp requires."""
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as handle:
            head = handle.read(48)
    except Exception:
        return False
    return (
        head.startswith(b"\xff\xfe\xff\x0e")
        and b"S\x00k\x00e\x00t\x00c\x00h\x00U\x00p" in head
    )


def skp_has_unset_camera_markers(path):
    """True when model.dat still contains Rhino ON_UNSET doubles (bad CViewPage)."""
    if not path or not os.path.isfile(path) or not zipfile.is_zipfile(path):
        return False
    try:
        with zipfile.ZipFile(path, "r") as zin:
            if "model.dat" not in zin.namelist():
                return False
            data = zin.read("model.dat")
    except Exception:
        return False
    return RHINO_UNSET_DOUBLE_LE in data


def _skp_work_members(work_dir):
    """Map archive-relative paths to files under work_dir."""
    members = {}
    for root, _dirs, files in os.walk(work_dir):
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, work_dir).replace("\\", "/")
            members[rel] = full
    return members


def _skp_member_order(skp_path, members):
    """Prefer Rhino's original entry order; append any new members sorted."""
    ordered = []
    seen = set()
    try:
        with zipfile.ZipFile(skp_path, "r") as zin:
            for name in zin.namelist():
                if name.endswith("/") or name not in members or name in seen:
                    continue
                ordered.append(name)
                seen.add(name)
    except Exception:
        pass
    for name in sorted(members.keys()):
        if name not in seen:
            ordered.append(name)
    return ordered


def _zip_local_record_slice(archive_bytes, info, next_header_offset):
    """Return the original local-file record bytes for info (header + payload).

    ZipInfo.header_offset is relative to the start of the .skp file (including
    the SketchUp Model / VFF prefix), not to the first PK.
    """
    start = int(info.header_offset)
    if next_header_offset is None:
        cd = archive_bytes.find(b"PK\x01\x02", start + 30)
        end = cd if cd > start else len(archive_bytes)
    else:
        end = int(next_header_offset)
    if start < 0 or end <= start or end > len(archive_bytes):
        return None
    record = archive_bytes[start:end]
    if not record.startswith(b"PK\x03\x04"):
        return None
    return record


def _write_zip_from_records(path, records):
    """Write a zip from local-file records + a rebuilt central directory."""
    parts = []
    central = []
    offset = 0
    for filename, record, info in records:
        parts.append(record)
        name_bytes = filename.encode("utf-8")
        # Parse local header sizes so CD matches the record we just wrote.
        name_len = struct.unpack_from("<H", record, 26)[0]
        extra_len = struct.unpack_from("<H", record, 28)[0]
        # Prefer CRC/sizes from the local header when data-descriptor bit is clear.
        flag = struct.unpack_from("<H", record, 6)[0]
        method = struct.unpack_from("<H", record, 8)[0]
        if flag & 0x08:
            crc = int(info.CRC) & 0xFFFFFFFF
            comp_size = int(info.compress_size)
            file_size = int(info.file_size)
        else:
            crc = struct.unpack_from("<I", record, 14)[0]
            comp_size = struct.unpack_from("<I", record, 18)[0]
            file_size = struct.unpack_from("<I", record, 22)[0]
        time_date = struct.unpack_from("<HH", record, 10)
        create_sys = int(getattr(info, "create_system", 0)) & 0xFF
        create_ver = int(getattr(info, "create_version", 20)) & 0xFF
        extract_ver = int(getattr(info, "extract_version", 20)) & 0xFF
        external_attr = int(getattr(info, "external_attr", 0)) & 0xFFFFFFFF
        version_made = (create_sys << 8) | create_ver
        # Central directory file header (46 bytes + name).
        central.append(struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014B50,
            version_made,
            extract_ver,
            flag,
            method,
            time_date[0],
            time_date[1],
            crc,
            comp_size,
            file_size,
            name_len,
            0,                   # extra length
            0,                   # comment length
            0,                   # disk number start
            0,                   # internal attr
            external_attr,
            offset,
        ) + name_bytes)
        offset += len(record)

    body = b"".join(parts)
    central_blob = b"".join(central)
    end = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        len(records),
        len(records),
        len(central_blob),
        len(body),
        0,
    )
    with open(path, "wb") as handle:
        handle.write(body)
        handle.write(central_blob)
        handle.write(end)


def _build_local_zip_record(filename, data, template_info=None):
    """Build one local-file record with Rhino-like ZipInfo metadata."""
    name_bytes = filename.encode("utf-8")
    if template_info is not None:
        method = int(template_info.compress_type)
        flag = int(template_info.flag_bits) & 0xFFF7  # no data descriptor
        create_sys = int(getattr(template_info, "create_system", 0))
        extract_ver = int(getattr(template_info, "extract_version", 20))
        date_time = template_info.date_time
    else:
        method = zipfile.ZIP_DEFLATED
        flag = 0x0006
        create_sys = 0
        extract_ver = 20
        date_time = (1980, 1, 1, 0, 0, 0)

    if method == zipfile.ZIP_STORED:
        payload = data
    else:
        method = zipfile.ZIP_DEFLATED
        compressor = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -15)
        payload = compressor.compress(data) + compressor.flush()

    crc = zlib.crc32(data) & 0xFFFFFFFF
    try:
        dt = list(date_time)
        if dt[2] < 1:
            dt[2] = 1
        year, month, day, hour, minute, second = dt
        dos_date = ((year - 1980) << 9) | (month << 5) | day
        dos_time = (hour << 11) | (minute << 5) | (second // 2)
    except Exception:
        dos_date = 0
        dos_time = 0

    local = struct.pack(
        "<IHHHHHIIIHH",
        0x04034B50,
        extract_ver,
        flag,
        method,
        dos_time,
        dos_date,
        crc,
        len(payload),
        len(data),
        len(name_bytes),
        0,
    ) + name_bytes + payload

    info = zipfile.ZipInfo(filename=filename, date_time=date_time)
    info.compress_type = method
    info.flag_bits = flag
    info.create_system = create_sys
    info.create_version = extract_ver
    info.extract_version = extract_ver
    info.CRC = crc
    info.compress_size = len(payload)
    info.file_size = len(data)
    info.external_attr = int(getattr(template_info, "external_attr", 0)) if template_info else 0
    return local, info


def rewrite_skp_zip(work_dir, skp_path):
    """Repack work_dir over skp_path, keeping Rhino's SketchUp container header.

    Modern Rhino/SketchUp .skp files are a short proprietary header
    (\"SketchUp Model\" + version + VFF) followed by a ZIP whose local-file
    offsets count from the first PK, not from byte 0 of the file. A plain
    zipfile rebuild that starts at PK makes SketchUp report
    \"This does not appear to be a SketchUp model!\".

    Unchanged members (especially model.dat) are copied through as original
    local-file records so view/camera binary chunks are not recompressed.
    """
    try:
        with open(skp_path, "rb") as handle:
            original = handle.read()
    except Exception:
        original = b""
    prefix = skp_container_prefix(original)
    if not prefix or not skp_has_sketchup_header(skp_path):
        raise RuntimeError(
            "Rhino SketchUp export for {} is missing the SketchUp Model "
            "header — refusing to rewrite (would produce a plain zip "
            "SketchUp rejects). Force Update to 0.1.111+, restart Rhino, "
            "and re-export.".format(os.path.basename(skp_path)))

    members = _skp_work_members(work_dir)
    if not members:
        raise RuntimeError(
            "No files to pack into SketchUp archive {}".format(
                os.path.basename(skp_path)))
    ordered = _skp_member_order(skp_path, members)
    zip_start = original.find(b"PK\x03\x04")
    if zip_start < 0:
        raise RuntimeError(
            "SketchUp archive {} has a header but no ZIP body.".format(
                os.path.basename(skp_path)))

    orig_infos = {}
    orig_bytes = {}
    header_offsets = []
    try:
        with zipfile.ZipFile(skp_path, "r") as zin:
            for info in zin.infolist():
                if info.is_dir():
                    continue
                orig_infos[info.filename] = info
                header_offsets.append((info.header_offset, info.filename))
                try:
                    orig_bytes[info.filename] = zin.read(info.filename)
                except Exception:
                    pass
    except Exception:
        orig_infos = {}
        orig_bytes = {}
        header_offsets = []
    header_offsets.sort()
    next_offsets = {}
    for index, (hoff, name) in enumerate(header_offsets):
        if index + 1 < len(header_offsets):
            next_offsets[name] = header_offsets[index + 1][0]
        else:
            next_offsets[name] = None
            try:
                search_from = int(hoff) + 30
                cd = original.find(b"PK\x01\x02", search_from)
                if cd > search_from:
                    next_offsets[name] = cd
            except Exception:
                pass

    records = []
    for rel in ordered:
        try:
            data = open(members[rel], "rb").read()
        except Exception:
            continue
        info = orig_infos.get(rel)
        if info is not None and orig_bytes.get(rel) == data:
            record = _zip_local_record_slice(
                original, info, next_offsets.get(rel))
            if record is not None:
                records.append((rel, record, info))
                continue
        record, built = _build_local_zip_record(rel, data, template_info=info)
        records.append((rel, record, built))

    if not records:
        raise RuntimeError(
            "No files to pack into SketchUp archive {}".format(
                os.path.basename(skp_path)))

    fd_zip, tmp_zip = tempfile.mkstemp(prefix="np-skp-body-", suffix=".zip")
    os.close(fd_zip)
    fd_skp, tmp_skp = tempfile.mkstemp(prefix="np-skp-", suffix=".skp")
    os.close(fd_skp)
    try:
        _write_zip_from_records(tmp_zip, records)
        with open(tmp_skp, "wb") as out_f:
            out_f.write(prefix)
            with open(tmp_zip, "rb") as body_f:
                shutil.copyfileobj(body_f, out_f)
        if not skp_has_sketchup_header(tmp_skp) or not zipfile.is_zipfile(tmp_skp):
            raise RuntimeError(
                "Rewritten SketchUp file for {} failed header/zip checks.".format(
                    os.path.basename(skp_path)))
        if hasattr(os, "replace"):
            os.replace(tmp_skp, skp_path)
        else:
            if os.path.isfile(skp_path):
                os.remove(skp_path)
            os.rename(tmp_skp, skp_path)
    finally:
        for path in (tmp_zip, tmp_skp):
            if os.path.isfile(path):
                try:
                    os.remove(path)
                except Exception:
                    pass


def embed_textures_into_skp(skp_path, stage_dir=None):
    """Inject wood maps into a Rhino-exported .skp and scrub absolute temp paths.

    Rhino often writes hasTexture=1 with path=/var/folders/.../np-skp-tex-*/np_tex*
    without packing the image. SketchUp then fails after we delete the stage dir.
    Every textured material.xml must use path=\"./file\" with that file present in
    the same materials/<Name>/ folder. Cross-folder ../ links are not used — they
    break in SketchUp. When too many folders share one map (export consolidation
    missed), embed into the first few and leave the rest solid-coloured so the
    file still opens without bloating to 60–90 MB.
    """
    if not skp_path or not os.path.isfile(skp_path) or not zipfile.is_zipfile(skp_path):
        return 0

    work = tempfile.mkdtemp(prefix="np-skp-embed-")
    embedded = 0
    solidified = 0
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
            try:
                existing = open(xml_path, "r").read()
            except Exception:
                existing = ""
            source, filename = resolve_embed_source(folder, existing, stage_dir=stage_dir)
            if not source or not filename or not os.path.isfile(source):
                # Scrub dangling external paths so SketchUp does not ask for temp files.
                xml_image = material_xml_image_path(existing)
                if xml_image and is_external_texture_path(xml_image):
                    match = re.search(r'name="([^"]+)"', existing)
                    mat_name = match.group(1) if match else folder
                    rgb = image_average_rgb(None)
                    try:
                        open(xml_path, "w").write(
                            sketchup_solid_material_xml(mat_name, rgb))
                        solidified += 1
                    except Exception:
                        pass
                continue
            key = texture_cache_key(source) or source
            groups.setdefault(key, []).append(
                (folder, mat_dir, xml_path, source, filename, existing))

        for key, items in groups.items():
            source = items[0][3]
            filename = items[0][4]
            if source not in rgb_cache:
                rgb_cache[source] = image_average_rgb(source)
            rgb = rgb_cache[source]
            inline_limit = MAX_INLINE_EMBEDS_PER_SOURCE
            if len(items) > inline_limit:
                print(
                    "SketchUp materials: {} folders share {}; embedding into "
                    "first {} with ./{} and solidifying the rest (keeps .skp "
                    "small; reopen after Force Update if grain is missing).".format(
                        len(items), os.path.basename(key), inline_limit, filename))

            for index, (_folder, mat_dir, xml_path, _source, filename, existing) in enumerate(items):
                match = re.search(r'name="([^"]+)"', existing)
                mat_name = match.group(1) if match else os.path.basename(mat_dir)
                if index >= inline_limit:
                    try:
                        open(xml_path, "w").write(
                            sketchup_solid_material_xml(mat_name, rgb))
                        solidified += 1
                    except Exception:
                        pass
                    continue
                dest_image = os.path.join(mat_dir, filename)
                try:
                    shutil.copy2(source, dest_image)
                except Exception:
                    continue
                if not os.path.isfile(dest_image) or os.path.getsize(dest_image) < 32:
                    continue
                try:
                    open(xml_path, "w").write(
                        sketchup_textured_material_xml(
                            mat_name, filename, rgb, avg_color_u32(rgb),
                            image_path="./" + filename))
                except Exception:
                    continue
                embedded += 1

        if embedded <= 0 and solidified <= 0:
            return 0

        rewrite_skp_zip(work, skp_path)
        return embedded
    finally:
        product.remove_tree(work)


def skp_byte_has_temp_texture_marker(skp_path):
    """True if the raw .skp still contains abs temp / stage path markers."""
    if not skp_path or not os.path.isfile(skp_path):
        return False
    try:
        data = open(skp_path, "rb").read()
    except Exception:
        return False
    lower = data.lower()
    # Only stage-dir / OS temp markers — not generic "texture" / "np_tex" noise.
    return (
        b"np-skp-tex" in lower
        or b"/var/folders/" in lower
        or b"/private/var/folders" in lower
    )


def skp_lists_external_textures(skp_path):
    """True if material.xml or raw bytes still point outside the archive."""
    if not skp_path or not os.path.isfile(skp_path):
        return False
    if skp_byte_has_temp_texture_marker(skp_path):
        return True
    if not zipfile.is_zipfile(skp_path):
        return False
    try:
        with zipfile.ZipFile(skp_path, "r") as zin:
            for name in zin.namelist():
                if not name.endswith("material.xml"):
                    continue
                try:
                    text = zin.read(name).decode("utf-8", "replace")
                except Exception:
                    continue
                for path in re.findall(r'\bpath="([^"]+)"', text):
                    if is_external_texture_path(path):
                        return True
                lower = text.lower()
                if "np-skp-tex" in lower or "/var/folders/" in lower or "/private/var/" in lower:
                    return True
    except Exception:
        return False
    return False


def validate_skp_staged(staged_path, out_path):
    """Block promoting corrupt, texture-bloated, or temp-linked SketchUp writes."""
    product.validate_staged_file(
        staged_path, out_path, min_bytes=64, max_bytes=MAX_REASONABLE_SKP_BYTES)
    if not skp_has_sketchup_header(staged_path):
        raise RuntimeError(
            "Staged SketchUp file for {} is missing the SketchUp Model "
            "header (plain zip rewrite) — refusing to overwrite. "
            "Force Update to 0.1.111+, restart Rhino, and re-export.".format(
                os.path.basename(out_path)))
    if not zipfile.is_zipfile(staged_path):
        raise RuntimeError(
            "Staged SketchUp file for {} is not a valid zip/.skp — refusing to overwrite.".format(
                os.path.basename(out_path)))
    if skp_lists_external_textures(staged_path):
        raise RuntimeError(
            "SketchUp file for {} still references external/temp texture "
            "paths (np-skp-tex /var/folders) — refusing to overwrite. "
            "Force Update to 0.1.111+, restart Rhino, and re-export.".format(
                os.path.basename(out_path)))
    if skp_has_unset_camera_markers(staged_path):
        raise RuntimeError(
            "SketchUp file for {} still has Rhino unset camera values in "
            "model.dat (invalid CViewPage) — refusing to overwrite. "
            "Force Update to 0.1.111+, restart Rhino, and re-export.".format(
                os.path.basename(out_path)))


def write_skp(path):
    """Export solids via Rhino, then inject wood textures as relative ./ paths."""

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

    def do_write_and_embed(tex_dir):
        def export_then_embed():
            def export_without_bad_views():
                with_named_views_suspended(
                    lambda: with_clean_temp_names(do_write))

            export_without_bad_views()
            if skp_has_unset_camera_markers(path):
                raise RuntimeError(
                    "Rhino SketchUp export for {} still contains unset "
                    "NamedView cameras (CViewPage validity failure). "
                    "Force Update to 0.1.111+, restart Rhino, and re-export.".format(
                        os.path.basename(path)))
            embedded = embed_textures_into_skp(path, stage_dir=tex_dir)
            print(
                "SketchUp materials: embedded texture(s) into {} material folder(s) "
                "inside the .skp (relative ./ paths only).".format(embedded))
            if not skp_has_sketchup_header(path):
                raise RuntimeError(
                    "After embed, {} lost its SketchUp Model header — "
                    "not promoting. Force Update to 0.1.111+ and restart Rhino.".format(
                        os.path.basename(path)))
            if skp_lists_external_textures(path):
                raise RuntimeError(
                    "After embed, {} still has external/temp texture paths — "
                    "not promoting. Force Update to 0.1.111+ and restart Rhino.".format(
                        os.path.basename(path)))
            if skp_has_unset_camera_markers(path):
                raise RuntimeError(
                    "After embed, {} still has unset camera markers — "
                    "not promoting. Force Update to 0.1.111+ and restart Rhino.".format(
                        os.path.basename(path)))

        with_wood_layers_consolidated(export_then_embed)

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
