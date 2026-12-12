"""Sticker shapes and the ffmpeg filter chain that cuts a clip into them.

Every shape has two modes:
  fill - the clip is scaled up and cropped so it covers the whole shape (no empty space).
  fit  - the whole clip is kept at its own aspect ratio; the shape is cut out of the clip
         itself and everything else stays transparent.
"""
import math
import re

PI = "3.14159265358979"
MAX_ZOOM = 6.0

# base -> (button label, canvas width, canvas height)
SHAPES = {
    "square":    ("◻️ Square", 512, 512),
    "rectangle": ("▭ Rectangle", 512, 288),
    "portrait":  ("▯ Portrait", 288, 512),
    "rounded":   ("▢ Rounded", 512, 512),
    "squircle":  ("🔲 Squircle", 512, 512),
    "circle":    ("⚪ Circle", 512, 512),
    "oval":      ("🥚 Oval", 512, 512),
    "diamond":   ("🔶 Diamond", 512, 512),
    "triangle":  ("🔺 Triangle", 512, 512),
    "pentagon":  ("⬟ Pentagon", 512, 512),
    "hexagon":   ("⬢ Hexagon", 512, 512),
    "octagon":   ("🛑 Octagon", 512, 512),
    "star":      ("⭐ Star", 512, 512),
    "burst":     ("✴️ Burst", 512, 512),
    "heart":     ("❤️ Heart", 512, 512),
    "flower":    ("🌸 Flower", 512, 512),
    "moon":      ("🌙 Moon", 512, 512),
    "plus":      ("➕ Plus", 512, 512),
}
MODES = {
    "fill": "🎯 Fill the shape",
    "fit": "🫥 Transparent (keep whole clip)",
}
MODE_HELP = (
    "*Fill* – the clip is cropped to the shape and fills it completely.\n"
    "*Transparent* – the clip keeps its own proportions and is cut into the shape; "
    "everything outside stays transparent."
)

# Shapes saved by earlier versions of the bot.
LEGACY = {
    "square": ("square", "fit"), "rectangle": ("rectangle", "fit"),
    "rounded": ("rounded", "fill"), "rounded_fit": ("rounded", "fit"),
    "circle": ("circle", "fit"), "circle_fill": ("circle", "fill"),
    "oval": ("oval", "fit"), "heart": ("heart", "fit"), "star": ("star", "fit"),
}

ALIASES = {
    "hex": "hexagon", "love": "heart", "round": "rounded", "roundrect": "rounded",
    "ellipse": "oval", "rect": "rectangle", "landscape": "rectangle", "vertical": "portrait",
    "story": "portrait", "stories": "portrait", "penta": "pentagon", "octa": "octagon",
    "cross": "plus", "crescent": "moon", "seal": "burst", "sun": "burst", "rhombus": "diamond",
    "squarish": "squircle", "tri": "triangle", "circular": "circle", "round2": "circle",
}
MODE_ALIASES = {
    "fill": "fill", "cover": "fill", "full": "fill",
    "fit": "fit", "transparent": "fit", "contain": "fit", "keep": "fit", "ratio": "fit",
}


def normalize(value):
    """Return (base, mode) for a stored/typed shape value, or None if invalid."""
    value = (value or "").strip().lower()
    if ":" in value:
        base, mode = value.split(":", 1)
        if base in SHAPES and mode in MODES:
            return base, mode
        return None
    return LEGACY.get(value)


def make(base, mode):
    return f"{base}:{mode}"


def label(value):
    parsed = normalize(value) or ("square", "fit")
    base, mode = parsed
    name = SHAPES[base][0].split(" ", 1)[1]
    return f"{name} · {'Fill' if mode == 'fill' else 'Transparent'}"


def parse_crop_caption(caption):
    """Parse a caption like 'crop heart fill x30 y70 zoom1.5 now'.

    Returns None when the caption does not start with 'crop', else a dict:
    base, mode, now (skip the area picker), fx, fy (0..1 position), zoom (>=1) -- any may be None.
    """
    text = (caption or "").lower().replace("/crop", "crop", 1)
    words = "".join(c if c.isalnum() else " " for c in text).split()
    if not words or words[0] != "crop":
        return None
    info = {"base": None, "mode": None, "now": False, "fx": None, "fy": None, "zoom": None}
    m = re.search(r"\bzoom\s*(\d+(?:\.\d+)?)", text) or re.search(r"\bz\s*(\d+(?:\.\d+)?)", text)
    if m:
        info["zoom"] = max(1.0, min(float(m.group(1)), MAX_ZOOM))
    for axis, key in (("x", "fx"), ("y", "fy")):
        m = re.search(rf"\b{axis}\s*(\d{{1,3}})\b", text)
        if m:
            info[key] = max(0, min(int(m.group(1)), 100)) / 100
    for w in words[1:]:
        w = ALIASES.get(w, w)
        if w in SHAPES and info["base"] is None:
            info["base"] = w
        elif w in MODE_ALIASES and info["mode"] is None:
            info["mode"] = MODE_ALIASES[w]
        elif w == "now":
            info["now"] = True
        elif w == "left":
            info["fx"] = 0.0
        elif w == "right":
            info["fx"] = 1.0
        elif w == "top":
            info["fy"] = 0.0
        elif w == "bottom":
            info["fy"] = 1.0
    return info


def window_geometry(sw, sh, base, fx, fy, zoom):
    """Crop window inside a sw x sh source: (left, top, width, height), shape-proportioned."""
    _, cw, ch = SHAPES[base]
    ww = min(sw, sh * cw / ch)
    wh = ww * ch / cw
    ww, wh = ww / zoom, wh / zoom
    left = (sw - ww) * fx
    top = (sh - wh) * fy
    return round(left), round(top), round(ww), round(wh)


# ── expressions (ffmpeg geq) ─────────────────────────────────────────────────
U, V, R, TH, M = "ld(1)", "ld(2)", "ld(3)", "ld(4)", "ld(5)"
S = "(min(W,H)/2)"  # pixels per shape unit


def _coords(kind, k=1.0, c=0.0):
    """Store u,v (shape coordinates) in ld(1), ld(2) and rho in ld(3)."""
    if kind == "bbox":
        u = "(X+0.5-W/2)/(W/2)"
        v = "(Y+0.5-H/2)/(H/2)"
    else:  # uniform: shape's unit circle touches the shorter side
        u = f"(X+0.5-W/2)/{S}*{k}"
        v = f"(Y+0.5-H/2)/{S}*{k}+({c})"
    return f"st(1,{u});st(2,{v});st(3,hypot({U},{V}));"


def _angle(extra="0"):
    """Angle measured clockwise from 'up', kept positive (adds one full turn)."""
    return f"st(4,atan2({U},-{V})+2*{PI}+({extra}));"


def _alpha(sd):
    return f"255*clip(({sd})*{S}+0.5,0,1)"


def _poly(n, extra_angle="0", k=1.0, c=0.0):
    p = f"(2*{PI}/{n})"
    pre = _coords("uniform", k, c) + _angle(extra_angle) + f"st(5,mod({TH},{p}));"
    sd = f"cos({PI}/{n})-{R}*cos({M}-{PI}/{n})"
    return pre + _alpha(sd)


def _star(n, ri, k=1.0, c=0.0):
    p = 2 * math.pi / n
    sin_h, cos_h = math.sin(p / 2), math.cos(p / 2)
    pre = _coords("uniform", k, c) + _angle() + f"st(5,mod({TH},{p:.8f}));"
    phi = f"({p / 2:.8f}-abs({M}-{p / 2:.8f}))"
    num = ri * sin_h
    den = f"(cos({phi})*{ri * sin_h:.8f}-sin({phi})*{ri * cos_h - 1:.8f})"
    return pre + _alpha(f"({num:.8f}/{den}-{R})*0.6")


def mask_expression(base):
    """geq alpha expression (0..255) for a shape on a frame of size W x H, or None."""
    if base in ("square", "rectangle", "portrait"):
        return None
    if base == "rounded":
        r = "min(W,H)*0.14"
        dx = f"max(abs(X+0.5-W/2)-(W/2-({r})),0)"
        dy = f"max(abs(Y+0.5-H/2)-(H/2-({r})),0)"
        return f"255*clip(({r})+0.5-hypot({dx},{dy}),0,1)"
    if base == "squircle":
        return _coords("bbox") + _alpha(f"1-pow(pow(abs({U}),4)+pow(abs({V}),4),0.25)")
    if base == "circle":
        return _coords("uniform") + _alpha(f"1-{R}")
    if base == "oval":
        return _coords("bbox") + _alpha(f"1-{R}")
    if base == "diamond":
        return _coords("bbox") + _alpha(f"(1-abs({U})-abs({V}))*0.7071")
    if base == "triangle":
        return _coords("bbox") + _alpha(f"min(1-{V},(({V}+1)/2-abs({U}))*0.894)")
    if base == "pentagon":
        return _poly(5, k=0.9045, c=-0.0955)
    if base == "hexagon":
        return _poly(6)
    if base == "octagon":
        return _poly(8, extra_angle=f"{PI}/8", k=0.9239)
    if base == "star":
        return _star(5, 0.40, k=0.9045, c=-0.0955)
    if base == "burst":
        return _star(12, 0.84)
    if base == "heart":
        # Classic implicit heart (x²+y²-1)³ - x²y³ <= 0, scaled to fill the unit box.
        pre = _coords("uniform", 1.138, 0) + f"st(6,{U});st(7,-{V}+0.118);"
        f = "(pow(pow(ld(6),2)+pow(ld(7),2)-1,3)-pow(ld(6),2)*pow(ld(7),3))"
        return pre + _alpha(f"-{f}*2.2")
    if base == "flower":
        pre = _coords("uniform") + _angle()
        return pre + _alpha(f"(0.72+0.28*cos(6*{TH})-{R})*0.6")
    if base == "moon":
        pre = _coords("uniform")
        return pre + _alpha(f"min(1-{R},hypot({U}-0.5,{V}+0.12)-0.78)")
    if base == "plus":
        pre = _coords("uniform")
        return pre + _alpha(f"min(max(0.36-abs({U}),0.36-abs({V})),min(1-abs({U}),1-abs({V})))")
    return None


def build_video_filter(value, window=None):
    """Filter for ffmpeg that cuts the clip into the shape and outputs transparent yuva420p.

    Returns either a plain -vf chain (shapes without a cut-out) or a -filter_complex graph
    that ends in the [out] label (check with is_complex()). The mask is computed on a single
    frame and then repeated, so the expensive per-pixel maths runs once, not once per frame.
    """
    base, mode = normalize(value) or ("square", "fit")
    _, w, h = SHAPES[base]
    mask = mask_expression(base)
    if window is not None:  # hand-picked area: pan (fx, fy in 0..1) and zoom into the clip
        fx, fy, z = window
        sc = f"max({w}/iw,{h}/ih)*{z:.4f}"
        geometry = [f"scale=w='ceil(iw*{sc})':h='ceil(ih*{sc})':flags=lanczos:eval=init",
                    f"crop={w}:{h}:x='(iw-ow)*{fx:.4f}':y='(ih-oh)*{fy:.4f}'"]
        pad = None
    elif mode == "fill":
        geometry = [f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,crop={w}:{h}"]
        pad = None
    else:
        geometry = [f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos:force_divisible_by=2"]
        pad = f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black@0"
    if not mask:
        chain = ["fps=30"] + geometry + ["format=rgba"] + ([pad] if pad else []) + ["format=yuva420p"]
        return ",".join(chain)
    head = "[0:v]" + ",".join(["fps=30"] + geometry + ["format=rgba"]) + ",split[a][b]"
    make_mask = (f"[b]trim=end_frame=1,format=yuva444p,geq=lum='0':cb='128':cr='128':a='{mask}',alphaextract,"
                 "loop=loop=-1:size=1:start=0,setpts=N/30/TB[m]")
    tail = "[a][m]alphamerge,format=rgba" + (f",{pad}" if pad else "") + ",format=yuva420p[out]"
    return ";".join([head, make_mask, tail])


def is_complex(graph):
    return graph.startswith("[0:v]")
