# SPDX-License-Identifier: LGPL-2.1-or-later

# Renders the object layer of AppIcon.icon from the FreeCAD logo with Blender (4.2):
#   blender -b -P render_icon.py -- 1024 160 AppIcon.icon/Assets/object.png
import bpy, math, os, re, sys
from mathutils import Matrix, Vector
size, samples, out = int(sys.argv[-3]), int(sys.argv[-2]), sys.argv[-1]
SVG = os.path.join(os.path.dirname(os.path.abspath(__file__)), '../../../../src/Gui/Icons/freecad.svg')
out = os.path.abspath(out)
bpy.ops.wm.read_factory_settings(use_empty=True)
sc = bpy.context.scene

def path(d):
    t = re.findall(r'[a-zA-Z]|-?[\d.]+(?:e-?\d+)?', d); i = 0; p = Vector((0, 0)); subs = []; cur = []; c = None
    def num():
        nonlocal i; v = float(t[i]); i += 1; return v
    while i < len(t):
        if t[i].isalpha() and t[i] != 'e':
            c = t[i]; i += 1
        r = c.islower(); o = p if r else Vector((0, 0)); C = c.lower()
        if C == 'z': subs.append(cur); p = cur[0].copy(); cur = []; continue
        if C == 'm':
            p = o + Vector((num(), num())); cur = [p.copy()]; c = 'l' if r else 'L'; continue
        if C == 'l': p = o + Vector((num(), num()))
        elif C == 'h': p = Vector((o.x + num() if r else num(), p.y))
        elif C == 'v': p = Vector((p.x, o.y + num() if r else num()))
        elif C == 'c':
            a, b, e = (o + Vector((num(), num())) for _ in range(3)); s = p.copy()
            for k in range(1, 11):
                u = k / 10; cur.append(s*(1-u)**3 + a*3*u*(1-u)**2 + b*3*u*u*(1-u) + e*u**3)
            p = e.copy(); continue
        cur.append(p.copy())
    if cur: subs.append(cur)
    res = []
    for s in subs:
        q = []
        for v in s:
            if not q or (v - q[-1]).length > 1e-3: q.append(v)
        if (q[0] - q[-1]).length < 1e-3: q.pop()
        res.append([(v.x - 12, 12 - v.y) for v in q])
    return res
svg = open(SVG).read()
shape = {i: path(re.search(r'<path(?:(?!/>).)*?\sd="([^"]+)"(?:(?!<path).)*?id="%s"|<path(?:(?!/>).)*?id="%s"(?:(?!/>).)*?\sd="([^"]+)"' % (i, i), svg, re.S).group(1) or
                 re.search(r'<path(?:(?!/>).)*?id="%s"(?:(?!/>).)*?\sd="([^"]+)"' % i, svg, re.S).group(1)) for i in ('path8', 'path7', 'path3', 'path9')}

root = bpy.data.objects.new('root', None); sc.collection.objects.link(root)
def solid(name, subs, z0, z1, bevel, mat, res=4):
    cu = bpy.data.curves.new(name, 'CURVE'); cu.dimensions = '2D'; cu.fill_mode = 'BOTH'
    for s in subs:
        sp = cu.splines.new('POLY'); sp.points.add(len(s) - 1); sp.use_cyclic_u = True
        for q, v in zip(sp.points, s): q.co = (v[0], v[1], 0, 1)
    cu.extrude = (z1 - z0) / 2 - bevel; cu.bevel_depth = bevel; cu.bevel_resolution = res; cu.offset = -bevel
    ob = bpy.data.objects.new(name, cu); sc.collection.objects.link(ob); ob.location.z = (z0 + z1) / 2
    ob.parent = root; cu.materials.append(mat); return ob
def circle(r, n=180, c=(0, 0)): return [(c[0] + r*math.cos(2*math.pi*k/n), c[1] + r*math.sin(2*math.pi*k/n)) for k in range(n)]
def gear(n, r0, r1, c=(0, 0), phase=0):
    p = []
    for k in range(n):
        for u, r in ((-.36, r0), (-.17, r1), (.17, r1), (.36, r0)):
            a = 2*math.pi*(k + u + phase)/n; p.append((c[0] + r*math.cos(a), c[1] + r*math.sin(a)))
    return p
def lin(h): return tuple(((int(h[i:i+2], 16)/255 + .055)/1.055)**2.4 if int(h[i:i+2], 16) > 10 else int(h[i:i+2], 16)/255/12.92 for i in (0, 2, 4)) + (1,)
def mat(name, color, **k):
    m = bpy.data.materials.new(name); m.use_nodes = True; b = m.node_tree.nodes['Principled BSDF']
    b.inputs['Base Color'].default_value = lin(color)
    for a, v in k.items(): b.inputs[a.replace('_', ' ')].default_value = v
    return m
red = mat('red', 'E0242F', Roughness=.24, Coat_Weight=1, Coat_Roughness=.04)
white = mat('white', 'F7F7F8', Roughness=.28, Coat_Weight=.6, Coat_Roughness=.05)
redglass = mat('redglass', 'FF7A7E', Roughness=.06, IOR=1.12, Transmission_Weight=1, Emission_Color=lin('FF3B43'), Emission_Strength=.22)
blueglass = mat('blueglass', 'C4E4FF', Roughness=.03, IOR=1.1, Transmission_Weight=1, Emission_Color=lin('2E8BFF'), Emission_Strength=.09)
steel = mat('steel', 'E4E7EC', Metallic=1, Roughness=.27, Anisotropic=.6)
_t = steel.node_tree.nodes.new('ShaderNodeTangent'); _t.direction_type = 'RADIAL'; _t.axis = 'Z'
steel.node_tree.links.new(_t.outputs[0], steel.node_tree.nodes['Principled BSDF'].inputs['Tangent'])
blue = mat('blue', '1E86F5', Roughness=.25, Metallic=.1, Coat_Weight=1, Coat_Roughness=.05)

solid('red', shape['path3'], -3.4, 0, .16, red)
solid('F', shape['path9'], -3.4, .7, .16, white)
solid('redglass', shape['path7'], -3.4, 0, .2, redglass)
solid('blueglass', shape['path8'], -3.4, 0, .2, blueglass)
c = Vector((-4.1, 5.9)); g = c + Vector((.86, -.51)).normalized() * 5.667
th = math.atan2(g.y - c.y, g.x - c.x) / (2*math.pi)
steels = [solid('ring', [circle(11.0, 256, c), gear(54, 9.4, 8.65, c, th*54 + .5)], -6.8, -4.5, .12, steel, 3),
          solid('planet', [gear(20, 2.88, 3.65, g, th*20), circle(1.6, 96, g)], -5.9, -4.3, .1, steel, 3),
          solid('hub', [circle(1.2, 96, g)], -5.9, -3.9, .3, steel, 5)]
solid('plate', [circle(10.2, 200, c)], -7.2, -6.3, .05, blue, 2)
def line(name, subs, z, w, color, strength):
    m = mat(name, color, Emission_Color=lin(color), Emission_Strength=strength); cu = bpy.data.curves.new(name, 'CURVE'); cu.dimensions = '3D'
    for s in subs:
        sp = cu.splines.new('POLY'); sp.points.add(len(s) - 1); sp.use_cyclic_u = True
        for q, v in zip(sp.points, s): q.co = (v[0], v[1], z, 1)
    cu.bevel_depth = w; cu.bevel_resolution = 2; ob = bpy.data.objects.new(name, cu); sc.collection.objects.link(ob); ob.parent = root; cu.materials.append(m)
line('blueedge', shape['path8'], .02, .075, '6FC0FF', 1.6)
line('blueback', shape['path8'], -3.4, .05, '3F9BFF', .7)
line('rededge', shape['path7'], .02, .06, 'FFA5A8', 1.0)
# Upright, seen 22 degrees from the right and 18 from above.
root.matrix_world = Matrix.Rotation(math.radians(18), 4, 'X') @ Matrix.Rotation(math.radians(-22), 4, 'Y')
cam = bpy.data.cameras.new('cam'); co = bpy.data.objects.new('cam', cam); sc.collection.objects.link(co)
cam.lens = 92.07; cam.sensor_width = 36; co.location = (.5, -.35, 92); sc.camera = co
# Centres the object in the picture without changing the perspective.
cam.shift_x = -.0184; cam.shift_y = .1118
def light(loc, w, h, power, col=(1, 1, 1), at=(0, 0, 0)):
    l = bpy.data.lights.new('l', 'AREA'); l.shape = 'RECTANGLE'; l.size, l.size_y, l.energy, l.color = w, h, power, col
    o = bpy.data.objects.new('l', l); sc.collection.objects.link(o); o.location = loc
    globals()['last'] = o; o.rotation_euler = (Vector(at) - Vector(loc)).to_track_quat('-Z', 'Y').to_euler(); o.visible_camera = False
light((-18, 30, 34), 26, 14, 21000)
light((34, 8, 22), 8, 30, 9000, (.86, .93, 1))
light((-34, -10, 16), 8, 26, 5000, (1, .95, .92))
light((6, -34, 14), 34, 7, 6500, (.8, .9, 1))
light((0, 14, -26), 30, 16, 5000, (.55, .78, 1))
col = bpy.data.collections.new('steel')
for o in steels: col.objects.link(o)
for loc, w_, h_, e_ in (((-15, 36, 9), 10, 10, 13000), ((-34, 22, 14), 6, 20, 15000), ((14, 36, -4), 10, 6, 11000)):
    light(loc, w_, h_, e_ * .22); last.light_linking.receiver_collection = col
# The general lights would burn out the steel, which faces them: it gets a dimmed copy of each.
others = bpy.data.collections.new('others')
for o in list(sc.collection.objects):
    if o.type == 'CURVE' and o not in steels: others.objects.link(o)
for o in list(sc.collection.objects):
    if o.type == 'LIGHT' and o.light_linking.receiver_collection is None:
        o.light_linking.receiver_collection = others
        soft = o.copy(); soft.data = o.data.copy(); soft.data.energy *= .3
        sc.collection.objects.link(soft); soft.light_linking.receiver_collection = col
w = bpy.data.worlds.new('w'); sc.world = w; w.use_nodes = True
w.node_tree.nodes['Background'].inputs[0].default_value = (.30, .34, .40, 1); w.node_tree.nodes['Background'].inputs[1].default_value = .8

sc.render.engine = 'CYCLES'; cy = sc.cycles
try:
    pr = bpy.context.preferences.addons['cycles'].preferences; pr.compute_device_type = 'METAL'; pr.get_devices()
    for d in pr.devices: d.use = d.type == 'METAL'
    cy.device = 'GPU'
except Exception as e: print('CPU', e)
cy.samples = samples; cy.use_denoising = True; cy.max_bounces = 24; cy.transmission_bounces = 20; cy.transparent_max_bounces = 20
cy.film_transparent_glass = True; cy.film_transparent_roughness = .2; sc.render.film_transparent = True
sc.render.resolution_x = sc.render.resolution_y = size
sc.view_settings.view_transform = 'Khronos PBR Neutral'
sc.render.image_settings.file_format = 'PNG'; sc.render.image_settings.color_mode = 'RGBA'; sc.render.image_settings.color_depth = '16'
sc.render.filepath = out; bpy.ops.render.render(write_still=True)
