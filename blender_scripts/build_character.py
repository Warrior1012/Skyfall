"""Skyfall low-poly character builder. Runs INSIDE Blender, never in Skyfall's own process:

    blender --background --factory-startup --python build_character.py -- <base64-json>

Only plain parameters (template, name, colour, output paths) arrive from outside. No code is
evaluated; creator_blender.validate_script() statically verifies this file before every run.
"""
import base64
import json
import math
import sys

import bpy

P = json.loads(base64.b64decode(sys.argv[sys.argv.index("--") + 1]).decode("utf-8"))
TEMPLATE = P["template"]
NAME = P["name"]
BASE = tuple(P["color"])


def shade(rgb, factor):
    return tuple(max(0.0, min(1.0, c * factor)) for c in rgb)


def material(name, rgb, emissive=False):
    mat = bpy.data.materials.new(name)
    mat.diffuse_color = (rgb[0], rgb[1], rgb[2], 1.0)  # used by the Workbench preview
    try:
        mat.use_nodes = True
        bsdf = mat.node_tree.nodes.get("Principled BSDF")
        if bsdf is not None:
            bsdf.inputs["Base Color"].default_value = (rgb[0], rgb[1], rgb[2], 1.0)
            if emissive:
                for key in ("Emission Color", "Emission"):
                    if key in bsdf.inputs:
                        bsdf.inputs[key].default_value = (rgb[0], rgb[1], rgb[2], 1.0)
                        break
                if "Emission Strength" in bsdf.inputs:
                    bsdf.inputs["Emission Strength"].default_value = 3.0
    except Exception:
        pass
    return mat


def part(kind, name, loc, scale, mat, root, rot=(0.0, 0.0, 0.0)):
    if kind == "cube":
        bpy.ops.mesh.primitive_cube_add(size=1, location=loc, rotation=rot)
    elif kind == "sphere":
        bpy.ops.mesh.primitive_uv_sphere_add(radius=0.5, segments=16, ring_count=8, location=loc, rotation=rot)
    elif kind == "cylinder":
        bpy.ops.mesh.primitive_cylinder_add(radius=0.5, depth=1, vertices=16, location=loc, rotation=rot)
    else:
        bpy.ops.mesh.primitive_cone_add(radius1=0.5, depth=1, vertices=16, location=loc, rotation=rot)
    obj = bpy.context.active_object
    obj.name = name
    obj.scale = scale
    obj.data.materials.append(mat)
    obj.parent = root
    return obj


def build_robot(root):
    body = material("Body", BASE)
    dark = material("Dark", shade(BASE, 0.45))
    metal = material("Metal", (0.75, 0.78, 0.82))
    glow = material("Glow", (0.1, 0.9, 1.0), True)
    red = material("Red", (0.9, 0.1, 0.1), True)
    part("cube", "Torso", (0, 0, 1.05), (0.85, 0.55, 0.95), body, root)
    part("cube", "Chest", (0, -0.29, 1.15), (0.45, 0.05, 0.35), dark, root)
    part("cylinder", "Neck", (0, 0, 1.58), (0.2, 0.2, 0.12), dark, root)
    part("cube", "Head", (0, 0, 1.85), (0.6, 0.52, 0.48), metal, root)
    part("sphere", "EyeL", (-0.15, -0.27, 1.88), (0.14, 0.08, 0.14), glow, root)
    part("sphere", "EyeR", (0.15, -0.27, 1.88), (0.14, 0.08, 0.14), glow, root)
    part("cylinder", "Antenna", (0, 0, 2.22), (0.05, 0.05, 0.28), dark, root)
    part("sphere", "AntennaTip", (0, 0, 2.40), (0.12, 0.12, 0.12), red, root)
    for side, sx in (("L", -1), ("R", 1)):
        part("cylinder", "Arm" + side, (sx * 0.62, 0, 1.1), (0.18, 0.18, 0.8), dark, root)
        part("sphere", "Hand" + side, (sx * 0.62, 0, 0.65), (0.26, 0.26, 0.26), metal, root)
        part("cylinder", "Leg" + side, (sx * 0.22, 0, 0.38), (0.24, 0.24, 0.76), dark, root)
        part("cube", "Foot" + side, (sx * 0.22, -0.08, 0.06), (0.32, 0.46, 0.12), body, root)


def build_hero(root):
    skin = material("Skin", (0.96, 0.78, 0.62))
    armor = material("Armor", BASE)
    trim = material("Trim", shade(BASE, 0.5))
    steel = material("Steel", (0.78, 0.8, 0.85))
    plume = material("Plume", (0.85, 0.1, 0.1))
    shield = material("Shield", (0.15, 0.3, 0.75))
    part("cube", "Torso", (0, 0, 1.1), (0.75, 0.42, 0.85), armor, root)
    part("cube", "Belt", (0, 0, 0.72), (0.78, 0.45, 0.1), trim, root)
    part("sphere", "Head", (0, 0, 1.78), (0.46, 0.46, 0.5), skin, root)
    part("cylinder", "Helmet", (0, 0, 1.92), (0.52, 0.52, 0.3), steel, root)
    part("cube", "Visor", (0, -0.24, 1.8), (0.4, 0.05, 0.1), trim, root)
    part("cone", "Plume", (0, 0, 2.2), (0.18, 0.18, 0.35), plume, root)
    for side, sx in (("L", -1), ("R", 1)):
        part("cube", "Arm" + side, (sx * 0.52, 0, 1.12), (0.2, 0.22, 0.75), armor, root)
        part("sphere", "Hand" + side, (sx * 0.52, 0, 0.7), (0.2, 0.2, 0.2), skin, root)
        part("cube", "Leg" + side, (sx * 0.2, 0, 0.35), (0.28, 0.3, 0.7), trim, root)
        part("cube", "Boot" + side, (sx * 0.2, -0.05, 0.07), (0.32, 0.42, 0.14), steel, root)
    part("cube", "Blade", (0.62, -0.25, 1.2), (0.07, 0.05, 0.95), steel, root)
    part("cube", "Guard", (0.62, -0.25, 0.72), (0.3, 0.08, 0.07), trim, root)
    part("cylinder", "Shield", (-0.62, -0.22, 1.05), (0.55, 0.55, 0.07), shield, root, (math.radians(90), 0.0, 0.0))


def build_creature(root):
    body = material("Body", BASE)
    belly = material("Belly", shade(BASE, 1.35))
    white = material("White", (0.97, 0.97, 0.97))
    black = material("Black", (0.05, 0.05, 0.06))
    horn = material("Horn", shade(BASE, 0.5))
    part("sphere", "Body", (0, 0, 0.55), (1.1, 1.0, 0.95), body, root)
    part("sphere", "Belly", (0, -0.35, 0.45), (0.7, 0.4, 0.6), belly, root)
    for side, sx in (("L", -1), ("R", 1)):
        part("sphere", "Eye" + side, (sx * 0.22, -0.42, 0.82), (0.24, 0.2, 0.26), white, root)
        part("sphere", "Pupil" + side, (sx * 0.22, -0.58, 0.82), (0.11, 0.08, 0.13), black, root)
        part("cone", "Horn" + side, (sx * 0.3, 0, 1.12), (0.16, 0.16, 0.34), horn, root, (0.0, sx * 0.25, 0.0))
        part("sphere", "Foot" + side, (sx * 0.32, -0.15, 0.08), (0.3, 0.36, 0.16), body, root)
        part("sphere", "Arm" + side, (sx * 0.62, 0, 0.55), (0.24, 0.24, 0.3), body, root)


BUILDERS = {"robot": build_robot, "hero": build_hero, "creature": build_creature}
FRAMES = {  # (look-at point, camera position)
    "robot": ((0, 0, 1.2), (3.4, -4.6, 2.4)),
    "hero": ((0, 0, 1.15), (3.4, -4.6, 2.3)),
    "creature": ((0, 0, 0.6), (2.6, -3.4, 1.5)),
}

bpy.ops.object.select_all(action="SELECT")
bpy.ops.object.delete()
scene = bpy.context.scene
root = bpy.data.objects.new(NAME, None)
scene.collection.objects.link(root)
BUILDERS[TEMPLATE](root)

target_point, camera_position = FRAMES[TEMPLATE]
camera = bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera"))
camera.location = camera_position
scene.collection.objects.link(camera)
target = bpy.data.objects.new("Target", None)
target.location = target_point
scene.collection.objects.link(target)
track = camera.constraints.new("TRACK_TO")
track.target = target
track.track_axis = "TRACK_NEGATIVE_Z"
track.up_axis = "UP_Y"
scene.camera = camera
sun = bpy.data.objects.new("Sun", bpy.data.lights.new("Sun", "SUN"))
sun.rotation_euler = (math.radians(50), 0.0, math.radians(30))
scene.collection.objects.link(sun)

bpy.ops.wm.save_as_mainfile(filepath=P["blend_path"])
bpy.ops.export_scene.gltf(filepath=P["glb_path"], export_format="GLB")

scene.render.engine = "BLENDER_WORKBENCH"  # exists in every Blender version and needs no GPU
scene.render.resolution_x = 800
scene.render.resolution_y = 800
scene.render.resolution_percentage = 100
scene.render.image_settings.file_format = "PNG"
scene.render.filepath = P["preview_path"]
scene.display.shading.light = "STUDIO"
scene.display.shading.color_type = "MATERIAL"
scene.world = bpy.data.worlds.new("World")
scene.world.color = (0.12, 0.13, 0.16)
bpy.ops.render.render(write_still=True)
