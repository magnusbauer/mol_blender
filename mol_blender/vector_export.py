"""Vector (SVG/SVGZ) export of the composed scene.

A painter's-algorithm projection of the evaluated scene meshes into true
vector polygons, reproducing the clay material model (base/shadow/highlight
with AO and rim) and the studio lighting of the raster pipeline as closely
as a triangle mesh allows:

- materials are uniform per material slot, so polygon colors come from the
  material's clay parameters extracted from its shader nodes;
- lighting evaluates the scene's light objects per vertex (Lambert);
- ambient occlusion is screen-space: a low-resolution z-buffer of the
  projected scene sampled around each vertex;
- per-triangle colour variation is emitted as SVG linear gradients whose
  axis is the true colour-change direction, so adjoining triangles stay
  continuous along shared edges (plain flat fills when variation is small).

The writer is byte-compatible with the raster path: it writes to the output
path it is given, and the surrounding pipeline transfers those bytes exactly
like a PNG.
"""
from __future__ import annotations

import gzip
import math

import numpy as np

try:
    from mathutils import Vector
except ModuleNotFoundError:  # host Python (local.py) only needs format helpers
    Vector = None

# Shadow/highlight derivation mirroring the raster clay defaults when a
# material does not carry explicit clay nodes.
_SHADOW_FACTOR = 0.52
_HIGHLIGHT_FACTOR = 1.35
_HIGHLIGHT_LIFT = 0.08
# Screen-space AO sampling: z-buffer resolution and window radius in
# low-res pixels.  Values validated against the raster presets.
_AO_RES = 160
_AO_RADIUS = 6
_AO_DEPTH_THRESHOLD = 0.12
_AO_MIDTONE_GAMMA = 0.75


def _hex(rgb):
    return "#{:02x}{:02x}{:02x}".format(
        *(max(0, min(255, int(round(255 * c)))) for c in rgb[:3]))


def _mix(a, b, t):
    return tuple(x + (y - x) * t for x, y in zip(a, b))


def _clay_params(material):
    """Clay colours and strengths from a material's shader nodes.

    The shared renderer names its clay nodes ("Clay shadow", "Clay
    highlight", "Clay AO strength", "Clay rim strength"); anything missing
    falls back to the Principled base colour with derived cousins.
    """
    base = None
    shadow = None
    highlight = None
    ao_strength = 0.0
    rim_strength = 0.0
    alpha = 1.0
    emission = None
    emission_strength = 0.0
    if material is not None and material.use_nodes and material.node_tree is not None:
        nodes = material.node_tree.nodes
        bsdf = next((n for n in nodes if n.type == "BSDF_PRINCIPLED"), None)
        clay_shadow = nodes.get("Clay shadow")
        clay_highlight = nodes.get("Clay highlight")
        ao_node = nodes.get("Clay AO strength")
        rim_node = nodes.get("Clay rim strength")
        if clay_shadow is not None:
            base = tuple(clay_shadow.inputs["Color1"].default_value)[:3]
            shadow = tuple(clay_shadow.inputs["Color2"].default_value)[:3]
        if clay_highlight is not None:
            highlight = tuple(clay_highlight.inputs["Color2"].default_value)[:3]
        if ao_node is not None:
            ao_strength = float(ao_node.inputs[1].default_value)
        if rim_node is not None:
            rim_strength = float(rim_node.inputs[1].default_value)
        if bsdf is not None:
            if base is None:
                base = tuple(bsdf.inputs["Base Color"].default_value)[:3]
            alpha = float(bsdf.inputs["Alpha"].default_value)
            em_input = bsdf.inputs.get("Emission Color") or bsdf.inputs.get("Emission")
            em_strength_input = bsdf.inputs.get("Emission Strength")
            if em_input is not None and em_strength_input is not None:
                emission_strength = float(em_strength_input.default_value)
                if emission_strength > 0.0:
                    emission = tuple(em_input.default_value)[:3]
    if base is None and material is not None:
        base = tuple(material.diffuse_color)[:3]
    if base is None:
        base = (0.66, 0.78, 0.90)
    if shadow is None:
        shadow = tuple(x * _SHADOW_FACTOR for x in base)
    if highlight is None:
        highlight = tuple(min(1.0, x * _HIGHLIGHT_FACTOR + _HIGHLIGHT_LIFT) for x in base)
    return {
        "base": base,
        "shadow": shadow,
        "highlight": highlight,
        "ao_strength": ao_strength,
        "rim_strength": rim_strength,
        "alpha": alpha,
        "emission": emission,
        "emission_strength": emission_strength,
    }


def _scene_lights(scene, center):
    """Directional approximations of the scene's lights, energy weighted.

    AREA/POINT/SPOT lights aim at the molecule in this renderer, so their
    direction from the scene centre is a good key/fill/rim approximation.
    """
    lights = []
    for obj in scene.objects:
        if obj.type != "LIGHT" or not obj.visible_get():
            continue
        energy = float(obj.data.energy)
        if energy <= 0.0:
            continue
        if obj.data.type == "SUN":
            direction = (obj.matrix_world.to_quaternion() @ Vector((0.0, 0.0, -1.0)))
        else:
            direction = Vector(obj.matrix_world.translation) - Vector(center)
        if direction.length < 1e-6:
            continue
        direction.normalize()
        lights.append((direction, energy))
    total = sum(e for _, e in lights)
    if total <= 0.0:
        # Matches the studio key-light feel when a scene carries no lights.
        return [(Vector((-0.5, -0.7, 0.5)).normalized(), 1.0)]
    return [(d, e / total) for d, e in lights]


def _rasterize_zbuffer(tri_screen, tri_depth, res, width, height):
    """Low-res z-buffer of the projected triangles for screen-space AO."""
    zbuf = np.full((res, res), np.inf)
    sx = res / width
    sy = res / height
    for pts, z in zip(tri_screen, tri_depth):
        xs = [p[0] * sx for p in pts]
        ys = [p[1] * sy for p in pts]
        x0 = max(0, int(math.floor(min(xs))))
        x1 = min(res - 1, int(math.ceil(max(xs))))
        y0 = max(0, int(math.floor(min(ys))))
        y1 = min(res - 1, int(math.ceil(max(ys))))
        if x1 < x0 or y1 < y0:
            continue
        ax, ay = xs[0], ys[0]
        bx, by = xs[1] - ax, ys[1] - ay
        cx, cy = xs[2] - ax, ys[2] - ay
        den = bx * cy - cx * by
        if abs(den) < 1e-12:
            continue
        for py in range(y0, y1 + 1):
            for px in range(x0, x1 + 1):
                dx = px + 0.5 - ax
                dy = py + 0.5 - ay
                u = (dx * cy - cx * dy) / den
                v = (bx * dy - dx * by) / den
                if u >= -0.05 and v >= -0.05 and u + v <= 1.05:
                    if z < zbuf[py, px]:
                        zbuf[py, px] = z
    return zbuf


def _batch_ao(xs, ys, zs, zbuf, width, height):
    """Per-vertex occlusion fractions (0 = open), numpy-batched.

    A vertex is occluded where the z-buffer surface in its screen-space
    neighbourhood sits in front of it; crevice vertices end up mostly
    occluded, exposed ridges mostly open.
    """
    res = zbuf.shape[0]
    px = np.round(xs * res / width).astype(int)
    py = np.round(ys * res / height).astype(int)
    occluded = np.zeros(len(xs))
    total = np.zeros(len(xs))
    radius = _AO_RADIUS
    finite = np.isfinite(zbuf)
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            if dx * dx + dy * dy > radius * radius:
                continue
            ix = np.clip(px + dx, 0, res - 1)
            iy = np.clip(py + dy, 0, res - 1)
            valid = finite[iy, ix]
            total += valid
            occluded += valid & (zbuf[iy, ix] < zs - _AO_DEPTH_THRESHOLD)
    occ = np.zeros(len(xs))
    np.divide(occluded, total, out=occ, where=total > 0)
    return occ ** _AO_MIDTONE_GAMMA


def _collect_scene_geometry(scene, camera, depsgraph):
    """World-space triangles with material slots, per visible object instance."""
    objects = []
    center = Vector((0.0, 0.0, 0.0))
    count = 0
    debug_stats = {"instances": 0, "non_mesh": 0, "invisible": 0, "empty": 0}
    for inst in depsgraph.object_instances:
        debug_stats["instances"] += 1
        obj = inst.object
        if obj.type != "MESH":
            debug_stats["non_mesh"] += 1
            continue
        if inst.is_instance:
            matrix = inst.matrix_world
        else:
            # Membership in depsgraph.object_instances already implies
            # view-layer visibility; visible_get() misreports in background
            # mode, so only honor the render-visibility toggle.
            if obj.hide_render:
                debug_stats["invisible"] += 1
                continue
            matrix = obj.matrix_world
        mesh = obj.evaluated_get(depsgraph).to_mesh() if not inst.is_instance else obj.data
        if mesh is None or len(mesh.polygons) == 0:
            debug_stats["empty"] += 1
            continue
        mesh.calc_loop_triangles()
        nverts = len(mesh.vertices)
        positions = np.empty(nverts * 3)
        mesh.vertices.foreach_get("co", positions)
        positions = positions.reshape(-1, 3)
        normals = np.empty(nverts * 3)
        mesh.vertices.foreach_get("normal", normals)
        normals = normals.reshape(-1, 3)
        mats = [slot.material for slot in obj.material_slots] or [None]
        tris = []
        tri_mats = []
        for tri in mesh.loop_triangles:
            tris.append(tuple(tri.vertices))
            poly = mesh.polygons[tri.polygon_index]
            tri_mats.append(min(poly.material_index, len(mats) - 1))
        mw = np.array(matrix)
        rot = mw[:3, :3]
        wpos = positions @ rot.T + mw[:3, 3]
        # Uniform-scale approximation is fine for lighting-direction normals.
        norm_len = np.linalg.norm(normals, axis=1, keepdims=True)
        norm_len[norm_len == 0.0] = 1.0
        wnor = (normals @ rot.T) / norm_len
        wn_len = np.linalg.norm(wnor, axis=1, keepdims=True)
        wn_len[wn_len == 0.0] = 1.0
        wnor = wnor / wn_len
        clay = [_clay_params(m) for m in mats]
        objects.append({
            "positions": wpos,
            "normals": wnor,
            "tris": np.array(tris, dtype=np.int64),
            "tri_mats": np.array(tri_mats, dtype=np.int64),
            "clay": clay,
        })
        center += Vector(wpos.mean(axis=0))
        count += 1
        if not inst.is_instance:
            obj.evaluated_get(depsgraph).to_mesh_clear()
    if count:
        center /= count
    if not objects:
        raise RuntimeError("Vector export found no visible mesh objects in the scene: "
                           + str(debug_stats))
    return objects, center


def write_vector_scene(scene, camera, depsgraph, filepath, *, width, height):
    """Project the scene to a vector SVG/SVGZ at ``filepath``."""
    filepath = str(filepath)
    objects, center = _collect_scene_geometry(scene, camera, depsgraph)

    exposure = float(scene.view_settings.exposure) if scene.view_settings else 0.0
    gamma = float(scene.view_settings.gamma) if scene.view_settings else 1.0
    exposure_gain = 2.0 ** exposure

    # World background colour: flat or the world node's base colour.
    bg = (0.0, 0.0, 0.0)
    world = scene.world
    if world is not None and world.use_nodes and world.node_tree is not None:
        bgnode = next((n for n in world.node_tree.nodes if n.type == "BACKGROUND"), None)
        if bgnode is not None:
            bg = tuple(bgnode.inputs["Color"].default_value)[:3]
    film_transparent = bool(scene.render.film_transparent)

    lights = _scene_lights(scene, center)

    # ---- project all vertices, collect triangles --------------------------
    from bpy_extras.object_utils import world_to_camera_view

    frags = []
    defs = []
    grad_cache = {}
    gid_counter = [0]
    flat_threshold = 0.02
    all_screen = []
    all_depths = []

    # Pass 1: project and gather for the z-buffer.
    for od in objects:
        projected = []
        for ti, tri in enumerate(od["tris"]):
            pts = []
            zs = []
            skip = False
            for vi in tri:
                ndc = world_to_camera_view(scene, camera, Vector(od["positions"][vi]))
                if ndc.z <= 0.0:
                    skip = True
                    break
                pts.append((ndc.x * width, (1.0 - ndc.y) * height))
                zs.append(ndc.z)
            if skip:
                projected.append(None)
                continue
            projected.append((pts, sum(zs) / 3.0))
            all_screen.append(pts)
            all_depths.append(sum(zs) / 3.0)
        od["projected"] = projected

    zbuf = _rasterize_zbuffer(all_screen, all_depths, _AO_RES, width, height) if all_screen else None

    # Pass 2: shade vertices, emit triangles far-to-near.
    cam_pos = camera.matrix_world.translation
    for od in objects:
        positions = od["positions"]
        normals = od["normals"]
        tris = od["tris"]
        tri_mats = od["tri_mats"]
        clay = od["clay"]
        nverts = len(positions)
        # Per-vertex shading is computed per material slot actually used.
        used_slots = sorted(set(int(m) for m in tri_mats))
        vcol = np.zeros((nverts, 3))
        # Lighting scale per vertex is material independent: compute once.
        lam_total = np.zeros(nverts)
        for direction, weight in lights:
            dvec = np.array([direction.x, direction.y, direction.z])
            lam = np.clip(normals @ dvec, 0.0, None)
            # A little wrap so unlit sides keep colour information.
            lam = lam + 0.35 * np.clip(-(normals @ dvec), 0.0, None)
            lam_total += weight * lam
        ambient = 0.78
        scale = ambient + lam_total
        # Camera vector per vertex for the rim term.
        ndc_x = np.zeros(nverts)
        ndc_y = np.zeros(nverts)
        ndc_z = np.zeros(nverts)
        for vi in range(nverts):
            ndc = world_to_camera_view(scene, camera, Vector(positions[vi]))
            ndc_x[vi] = ndc.x * width
            ndc_y[vi] = (1.0 - ndc.y) * height
            ndc_z[vi] = ndc.z
        cam_vec = np.array([cam_pos.x, cam_pos.y, cam_pos.z]) - positions
        cv_len = np.linalg.norm(cam_vec, axis=1, keepdims=True)
        cv_len[cv_len == 0.0] = 1.0
        cam_vec = cam_vec / cv_len
        facing = np.abs(np.sum(normals * cam_vec, axis=1))
        rim_factor = (1.0 - facing) ** 2.8
        ao_all = None
        if zbuf is not None and any(clay[s]["ao_strength"] > 0.0 for s in used_slots):
            ao_all = _batch_ao(ndc_x, ndc_y, ndc_z, zbuf, width, height)
        for slot in used_slots:
            params = clay[slot]
            vertex_mask = np.zeros(nverts, dtype=bool)
            for vi in np.unique(tris[tri_mats == slot]):
                vertex_mask[vi] = True
            base = np.array(params["base"])
            lit = np.clip(base * scale[:, None] * exposure_gain, 0.0, 1.0)
            if params["ao_strength"] > 0.0 and ao_all is not None:
                shadow = np.array(params["shadow"])
                idx = np.where(vertex_mask)[0]
                t = np.clip(ao_all[idx] * params["ao_strength"] / max(ambient, 1e-6), 0.0, 1.0)[:, None]
                lit[idx] = lit[idx] * (1.0 - t) + (shadow * ambient) * t
            if params["rim_strength"] > 0.0:
                highlight = np.array(params["highlight"])
                rim_t = np.clip(rim_factor * params["rim_strength"], 0.0, 1.0)[:, None]
                idx = np.where(vertex_mask)[0]
                lit[idx] = lit[idx] * (1.0 - rim_t[idx]) + highlight * rim_t[idx]
            if params["emission"] is not None and params["emission_strength"] > 0.0:
                t = min(1.0, params["emission_strength"])
                em = np.array(params["emission"])
                idx = np.where(vertex_mask)[0]
                lit[idx] = lit[idx] * (1.0 - t) + em * t
            vcol[vertex_mask] = lit[vertex_mask]
        if gamma != 1.0:
            vcol = np.clip(vcol, 0.0, 1.0) ** gamma

        # Per-triangle emission with exact linear colour fits.
        slot_alpha = {s: clay[s]["alpha"] for s in used_slots}
        for ti, tri in enumerate(tris):
            entry = od["projected"][ti]
            if entry is None:
                continue
            pts, z = entry
            # Backface culling: closed meshes never show their inside; skipping
            # back-facing triangles roughly halves the output size.  Alpha
            # materials stay double-sided so their far shell still tints.
            if slot_alpha[int(tri_mats[ti])] >= 0.999:
                n0 = normals[tri[0]]
                c0 = positions[tri[0]]
                view = np.array([cam_pos.x - c0[0], cam_pos.y - c0[1], cam_pos.z - c0[2]])
                if float(n0 @ view) <= 0.0:
                    continue
            cols = vcol[list(tri)]
            alpha = slot_alpha[int(tri_mats[ti])]
            opacity = ' fill-opacity="{:.2f}"'.format(alpha) if alpha < 0.999 else ""
            pstr = " ".join("{:.0f},{:.0f}".format(x, y) for x, y in pts)
            cmin = cols.min()
            cmax = cols.max()
            if cmax - cmin <= flat_threshold:
                col = tuple(float(x) for x in cols.mean(axis=0))
                frags.append((z, '<polygon points="{}" fill="{}"{} />'.format(pstr, _hex(col), opacity)))
                continue
            # Exact linear fit c = a + b*x + c*y per channel.
            m = np.array([[1.0, pts[0][0], pts[0][1]],
                          [1.0, pts[1][0], pts[1][1]],
                          [1.0, pts[2][0], pts[2][1]]])
            det = abs(np.linalg.det(m))
            if det / 2.0 < 2.0:
                col = tuple(float(x) for x in cols.mean(axis=0))
                frags.append((z, '<polygon points="{}" fill="{}"{} />'.format(pstr, _hex(col), opacity)))
                continue
            coeffs = np.linalg.solve(m, cols)  # rows: [a, bx, by] per column channel
            bx = float(coeffs[1].sum())
            by = float(coeffs[2].sum())
            norm = math.hypot(bx, by)
            if norm < 1e-9:
                col = tuple(float(x) for x in cols.mean(axis=0))
                frags.append((z, '<polygon points="{}" fill="{}"{} />'.format(pstr, _hex(col), opacity)))
                continue
            ux, uy = bx / norm, by / norm
            ts = [x * ux + y * uy for x, y in pts]
            cx = sum(p[0] for p in pts) / 3.0
            cy = sum(p[1] for p in pts) / 3.0
            tmid = cx * ux + cy * uy
            t0 = min(ts)
            t1 = max(ts)
            # Gradient vector endpoints lie ON the colour-change axis through
            # the centroid: SVG interpolation then reproduces the linear field
            # exactly, keeping shared edges seamless.
            x0 = cx + (t0 - tmid) * ux
            y0 = cy + (t0 - tmid) * uy
            x1 = cx + (t1 - tmid) * ux
            y1 = cy + (t1 - tmid) * uy

            def _evaluate(px, py):
                return tuple(float(coeffs[0][ch] + coeffs[1][ch] * px + coeffs[2][ch] * py)
                             for ch in range(3))

            ca = _evaluate(x0, y0)
            cb = _evaluate(x1, y1)
            gkey = (round(x0), round(y0), round(x1), round(y1), _hex(ca), _hex(cb))
            gid = grad_cache.get(gkey)
            if gid is None:
                gid = "g{}".format(gid_counter[0])
                gid_counter[0] += 1
                grad_cache[gkey] = gid
                defs.append(
                    '<linearGradient id="{}" gradientUnits="userSpaceOnUse" '
                    'x1="{:.0f}" y1="{:.0f}" x2="{:.0f}" y2="{:.0f}">'
                    '<stop offset="0" stop-color="{}"/>'
                    '<stop offset="1" stop-color="{}"/></linearGradient>'.format(
                        gid, x0, y0, x1, y1, gkey[4], gkey[5]))
            frags.append((z, '<polygon points="{}" fill="url(#{})"{} />'.format(pstr, gid, opacity)))

    frags.sort(key=lambda f: -f[0])

    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="{}" height="{}" viewBox="0 0 {} {}">'.format(
        width, height, width, height)]
    if defs:
        parts.append("<defs>")
        parts.extend(defs)
        parts.append("</defs>")
    if not film_transparent:
        parts.append('<rect width="100%" height="100%" fill="{}"/>'.format(_hex(bg)))
    parts.append('<g stroke-linejoin="round" stroke-linecap="round">')
    parts.extend(frag for _, frag in frags)
    parts.append("</g>")
    parts.append("</svg>")
    payload = "\n".join(parts) + "\n"

    if filepath.endswith(".svgz"):
        with gzip.open(filepath, "wt", encoding="utf-8") as handle:
            handle.write(payload)
    else:
        with open(filepath, "w", encoding="utf-8") as handle:
            handle.write(payload)
    return len(frags)


def is_vector_format(style_doc) -> bool:
    output = style_doc.get("output") if isinstance(style_doc, dict) else None
    if not isinstance(output, dict):
        return False
    return str(output.get("format", "PNG")).upper() in {"SVG", "SVGZ"}


def vector_suffix(style_doc) -> str:
    output = style_doc.get("output") if isinstance(style_doc, dict) else {}
    fmt = str(output.get("format", "PNG")).upper() if isinstance(output, dict) else "PNG"
    return {"SVG": ".svg", "SVGZ": ".svgz"}.get(fmt, ".png")
