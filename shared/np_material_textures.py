"""Shared material texture helpers for NP exporters.

SKP (11): stages texture bytes, then CLEARS Filename slots before Rhino Export
so material.xml never gets abs temp / Drive paths; maps are injected into the
.skp afterward. That clear path must stay SketchUp-only.

GLB (11c): stages local ASCII-named copies and KEEPS Filename pointed at them
so Rhino's glTF writer can embed baseColorTexture. Also replaces cyan
(0,255,255) diffuse with a wood sample when the map is missing.
"""

from __future__ import print_function

import os
import re
import shutil
import subprocess
import sys
import tempfile

import Rhino
import scriptcontext as sc

try:
    from System.Drawing import Color
except ImportError:
    Color = None


SAFE_TEXTURE_EXTENSIONS = set([".jpg", ".jpeg", ".png"])
UNSAFE_TEXTURE_EXTENSIONS = set([".tif", ".tiff", ".hdr", ".exr", ".tx"])

# Packaged NP wood maps (Documents/NP Rhino Scripts/materials after Force Update).
KNOWN_MATERIAL_FILES = (
    (("maple",), "29_maple plywood texture-seamless.jpg"),
    (("plywood", "edge"), "plywood_edge.png"),
    (("plywoodedge",), "plywood_edge.png"),
)

# Warm maple veneer when the JPEG cannot be sampled (matches SKP fallback).
WOOD_FALLBACK_RGB = (230, 193, 158)
CYAN_RGB = (0, 255, 255)


def materials_pack_dir():
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "materials"))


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


def is_risky_texture_path(path):
    """Paths OpenImageIO / Rhino often fails to open (cloud mounts, spaces)."""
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
        "mountainduck",
    )
    return any(marker in lower for marker in markers)


def ascii_texture_basename(key, tag, ext):
    safe_tag = re.sub(r"[^a-zA-Z0-9]+", "", tag or "tex") or "tex"
    safe_ext = ext if ext in SAFE_TEXTURE_EXTENSIONS else ".png"
    if safe_ext == ".jpeg":
        safe_ext = ".jpg"
    safe_key = re.sub(r"[^a-zA-Z0-9]+", "", str(key)) or "x"
    return "np_tex{}_{}{}".format(safe_key, safe_tag, safe_ext)


def texture_cache_key(path):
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


def classic_texture_filename(mat, texture_type):
    try:
        texture = mat.GetTexture(texture_type)
    except Exception:
        texture = None
    if texture is None:
        return ""
    return (getattr(texture, "FileName", None) or "").strip()


def render_texture_filename(rt):
    if rt is None:
        return ""
    for attr in ("Filename", "FileName"):
        try:
            value = getattr(rt, attr, None)
            if callable(value):
                value = value()
            if value:
                return str(value).strip()
        except Exception:
            pass
    try:
        for field in rt.Fields or []:
            key = (getattr(field, "Name", None) or "").lower()
            if "filename" not in key and key not in ("file", "path"):
                continue
            value = getattr(field, "Value", None)
            if value:
                return str(value).strip()
    except Exception:
        pass
    return ""


def iter_render_basecolor_textures(rm):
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
        for name in ("Diffuse", "PbrBaseColor", "PBR_BaseColor", "BaseColor", "Color"):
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
    ):
        try:
            child = rm.FindChild(child_name)
        except Exception:
            child = None
        for item in emit(child):
            yield item


def iter_render_texture_children(rm):
    if rm is None:
        return
    for child in iter_render_basecolor_textures(rm):
        yield child
    for child_name in ("bump-texture",):
        try:
            child = rm.FindChild(child_name)
        except Exception:
            child = None
        if child is not None:
            yield child


def collect_basecolor_sources(mat):
    sources = []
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

    try:
        rm = mat.RenderMaterial
    except Exception:
        rm = None
    if rm is not None:
        for child in iter_render_basecolor_textures(rm):
            add_render(child)

    guessed = guess_packaged_texture(getattr(mat, "Name", None))
    if guessed:
        sources.insert(0, ("path", guessed))
        seen_paths.add(os.path.normcase(guessed))
    return sources


def encode_texture_png(source_path, dest_png):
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
    try:
        shutil.copy2(source_path, dest_path)
        if os.path.isfile(dest_path) and os.path.getsize(dest_path) >= 32:
            return dest_path
    except Exception:
        pass
    return None


def stage_safe_texture(source_path, stage_dir, mat_index, tag, preferred_fallback=None,
                       cache=None):
    """Copy or re-encode a texture to system temp with an ASCII name (no spaces)."""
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
            if is_risky_texture_path(resolved):
                candidates.append(resolved)
            else:
                candidates.insert(0, resolved)

    if preferred_fallback:
        packaged = (resolve_texture_path(preferred_fallback)
                    if not os.path.isfile(preferred_fallback)
                    else os.path.abspath(preferred_fallback))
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
        dest_png = os.path.join(stage_dir, ascii_texture_basename(file_key, tag, ".png"))
        encoded = encode_texture_png(resolved, dest_png)
        if encoded:
            if cache is not None and key:
                cache[key] = encoded
            return encoded
    return None


def save_render_texture_image(rt, dest_path):
    if rt is None or not dest_path:
        return None
    for method_name in ("SaveAsImage", "SaveAs"):
        method = getattr(rt, method_name, None)
        if not callable(method):
            continue
        try:
            ok = method(dest_path)
            if ok is False:
                continue
            if os.path.isfile(dest_path) and os.path.getsize(dest_path) >= 32:
                return dest_path
        except Exception:
            pass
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
        return stage_safe_texture(packaged, stage_dir, mat_index, "base", cache=cache)
    return None


def set_material_file_texture(mat, texture_type, path):
    texture = Rhino.DocObjects.Texture()
    if path:
        texture.FileName = path
    try:
        return bool(mat.SetTexture(texture, texture_type))
    except Exception:
        return False


def set_render_texture_filename(rt, path):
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


def apply_basecolor_file(mat, path):
    """Point classic bitmap + PBR_BaseColor + RenderMaterial at a local map."""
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
    textures = []
    for texture_type in texture_types():
        textures.append((texture_type, classic_texture_filename(mat, texture_type)))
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


def image_average_rgb(path, fallback=WOOD_FALLBACK_RGB):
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


def drawing_color_rgb(color):
    try:
        return (int(color.R), int(color.G), int(color.B))
    except Exception:
        return None


def is_cyan_rgb(rgb):
    return rgb == CYAN_RGB


def is_wood_named(mat_name):
    raw = (mat_name or "").lower()
    compact = re.sub(r"[^a-z0-9]+", "", raw)
    return "maple" in raw or "maple" in compact or "plywood" in raw or "plywood" in compact


def set_material_diffuse_rgb(mat, rgb):
    if Color is None or not rgb:
        return False
    r, g, b = rgb
    ok = False
    try:
        mat.DiffuseColor = Color.FromArgb(255, r, g, b)
        ok = True
    except Exception:
        pass
    try:
        pbr = mat.PhysicallyBased
        if pbr is not None:
            from Rhino.Display import Color4f
            pbr.BaseColor = Color4f(r / 255.0, g / 255.0, b / 255.0, 1.0)
            ok = True
    except Exception:
        pass
    return ok


def remove_tree(path):
    if not path or not os.path.isdir(path):
        return
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


def with_textures_for_glb(callback):
    """Stage local wood maps and KEEP Filename slots so GLB can embed them.

    Unlike SketchUp prep, this never clears file textures. Original material
    links are restored after the write.
    """
    backups = []
    tex_dir = None
    prepared = 0
    solid_fixed = 0
    shared_cache = {}
    try:
        tex_dir = tempfile.mkdtemp(prefix="np-glb-tex-")
        for index in range(sc.doc.Materials.Count):
            mat = sc.doc.Materials[index]
            if mat is None:
                continue
            snap = snapshot_material(mat)
            backups.append((index, snap))

            base_path = extract_basecolor_file(mat, tex_dir, index, cache=shared_cache)
            wood = is_wood_named(getattr(mat, "Name", None))
            rgb = drawing_color_rgb(mat.DiffuseColor)

            if base_path:
                apply_basecolor_file(mat, base_path)
                set_material_diffuse_rgb(mat, image_average_rgb(base_path))
                prepared += 1
            elif wood and (is_cyan_rgb(rgb) or rgb is None):
                packaged = guess_packaged_texture(getattr(mat, "Name", None))
                if packaged:
                    staged = stage_safe_texture(
                        packaged, tex_dir, index, "base", cache=shared_cache)
                    if staged:
                        apply_basecolor_file(mat, staged)
                        set_material_diffuse_rgb(mat, image_average_rgb(staged))
                        prepared += 1
                    else:
                        set_material_diffuse_rgb(mat, WOOD_FALLBACK_RGB)
                        solid_fixed += 1
                else:
                    set_material_diffuse_rgb(mat, WOOD_FALLBACK_RGB)
                    solid_fixed += 1
            elif is_cyan_rgb(rgb) and wood:
                set_material_diffuse_rgb(mat, WOOD_FALLBACK_RGB)
                solid_fixed += 1

            sc.doc.Materials.Modify(mat, index, True)

        print(
            "GLB materials: {} with staged texture(s) ({} unique file(s)), "
            "{} wood diffuse fixed from cyan/missing map "
            "(Filename slots kept for embed; restored after write).".format(
                prepared, len(shared_cache), solid_fixed))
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
        remove_tree(tex_dir)


def glb_material_looks_cyan(mat):
    """True when a glTF material is the classic Rhino cyan fallback."""
    pbr = mat.get("pbrMetallicRoughness") or {}
    base = pbr.get("baseColorFactor")
    if not base or len(base) < 3:
        return False
    if "baseColorTexture" in pbr:
        return False
    return (
        abs(float(base[0]) - 0.0) < 0.02
        and abs(float(base[1]) - 1.0) < 0.02
        and abs(float(base[2]) - 1.0) < 0.02
    )


def validate_glb_materials(scene):
    """Refuse cyan wood materials with no embedded texture."""
    images = scene.get("images") or []
    materials = scene.get("materials") or []
    for mat in materials:
        name = mat.get("name") or ""
        if not is_wood_named(name):
            continue
        if glb_material_looks_cyan(mat):
            raise ValueError(
                "GLB material {!r} is still cyan (0,255,255) with no "
                "baseColorTexture. Force Update to 0.1.113+, restart Rhino, "
                "and re-export.".format(name))
    wood_mats = [m for m in materials if is_wood_named(m.get("name"))]
    if wood_mats and not images:
        # Soft check: wood without any images is OK if diffuse is warm wood,
        # but warn on the command line.
        print(
            "GLB warning: wood material(s) present but no embedded images "
            "(diffuse colour only). Check local materials pack / texture paths.")
