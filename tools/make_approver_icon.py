"""Build the native AEDT Builder Approver mark. Requires Pillow at build time only."""
from math import copysign, cos, sin, tau
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ASSETS = Path(__file__).resolve().parent / "assets"
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
PNG_SIZES = (32, 64, 128, 256, 1024)
# One coordinate system for all exports. Construct shapes at high resolution
# and downsample each size directly to keep subpixel edges clean.
SCALE = 12
CANVAS = (128 * SCALE,) * 2


def pt(x, y):
    return round(x * SCALE), round(y * SCALE)


def polygon(vertices):
    mask = Image.new("L", CANVAS)
    ImageDraw.Draw(mask).polygon([pt(x, y) for x, y in vertices], fill=255)
    return mask


def squircle(inset):
    """Continuous-curvature tile, with a narrow polished edge."""
    def offset(v):
        return 64 + (64 - inset) * copysign(abs(v) ** 0.44, v)

    return polygon((offset(cos(i * tau / 960)), offset(sin(i * tau / 960))) for i in range(960))


def gradient(top, bottom):
    return Image.composite(Image.new("RGB", CANVAS, bottom), Image.new("RGB", CANVAS, top),
                           Image.linear_gradient("L").resize(CANVAS))


def glow(image, x, y, radius, color, strength):
    # Localized radial lights can extend past the tile edges.
    light = Image.new("L", CANVAS)
    ramp = Image.radial_gradient("L").point(lambda v: strength * 255 * max(0, 1 - v / 180) ** 2)
    light.paste(ramp.resize(pt(2 * radius, 2 * radius)), pt(x - radius, y - radius))
    image.paste(color, mask=light)


def shield():
    """Rounded shoulders, a single roofline and a softly tapered point."""
    half = [(64, 17)]
    for control1, control2, end in (
        ((69, 17), (79, 24), (99, 29)),
        ((104, 30.25), (106, 33), (106, 38)),
        ((106, 70), (101, 89), (69, 108)),
        ((65.8, 109.9), (65.4, 110), (64, 110)),
    ):
        start = half[-1]
        for j in range(1, 81):
            t = j / 80
            u = 1 - t
            half.append(tuple(u**3*a + 3*u*u*t*b + 3*u*t*t*c + t**3*d
                              for a, b, c, d in zip(start, control1, control2, end)))
    return polygon(half + [(128-x, y) for x, y in reversed(half)])


def tick(width):
    line = [(43, 61), (58, 76), (86, 47)]
    mark = Image.new("L", CANVAS)
    draw = ImageDraw.Draw(mark)
    draw.line([pt(x, y) for x, y in line], width=round(width * SCALE), fill=255)
    r = width / 2
    for x, y in line:
        draw.ellipse([pt(x-r, y-r), pt(x+r, y+r)], fill=255)
    return mark


def draw_icon(compact=False):
    base = gradient("#9EF6D7", "#034C43")
    face = gradient("#00A670", "#00634E")
    glow(face, 16, 7, 126, "#54ECC0", .94)
    glow(face, 123, 8, 98, "#08A6AF", .84)
    glow(face, 109, 123, 110, "#048367", .98)
    glow(face, 4, 117, 84, "#009DA3", .77)
    if not compact:
        # Two arcs of reflected light sweep behind the foreground shield.
        for center, color, strength in (
            ((-21, -25), "#99FFE2", .24), ((153, 154), "#3AEBAA", .40)
        ):
            cx, cy = center
            depth = Image.new("L", CANVAS)
            draw = ImageDraw.Draw(depth)
            for step in range(121):
                radius = 120 - step * .4
                draw.ellipse([pt(cx-radius, cy-radius), pt(cx+radius, cy+radius)],
                             fill=round(strength * 255 * (1 - step / 120)**2))
            face.paste(color, mask=depth)
    base.paste(face, mask=squircle(3.2))
    shape = shield()
    if not compact:
        # A cool reflection along the upper edge and a short cast shadow.
        shadow = ImageChops.offset(shape, 0, 4*SCALE).filter(ImageFilter.GaussianBlur(5*SCALE))
        base.paste("#003228", mask=shadow.point(lambda v: v * .58))
        base.paste("#52CAB3", mask=ImageChops.offset(shape, 0, 2*SCALE))
        base.paste("#FFFFFF", mask=ImageChops.offset(shape, 0, -SCALE))
    plate = gradient("#FFFFFF", "#D5FFF0")
    if not compact:
        right = polygon([(64, 17), (110, 17), (110, 111), (64, 111)])
        plate.paste(gradient("#F2FFFC", "#89DFD5"), mask=right)
        glow(plate, 10, 78, 70, "#8AFCD9", .55)
    base.paste(plate, mask=shape)
    mark = tick(15 if compact else 12)
    if not compact:
        base.paste("#FFFFFF", mask=ImageChops.offset(mark, 0, SCALE))
    base.paste(gradient("#00986E", "#003A34"), mask=mark)
    base.putalpha(squircle(2))
    return base


def main():
    ASSETS.mkdir(parents=True, exist_ok=True)
    master = draw_icon()
    silhouette = master.getchannel("A")
    # Keep a color bleed beyond the silhouette so the softened edge never
    # picks up black pixels when the alpha and color use different filters.
    master = master.convert("RGB")
    compact = draw_icon(compact=True).convert("RGB")
    frames = {}
    for size in sorted(set(ICO_SIZES + PNG_SIZES)):
        source = compact if size < 32 else master
        frame = source.resize((size, size), Image.Resampling.LANCZOS)
        # A monotone tile mask avoids the faint 'ghost' edge Lanczos
        # can leave outside the silhouette on contrasting desktops.
        alpha = silhouette.resize(frame.size, Image.Resampling.BILINEAR)
        frame.paste("#000000", mask=alpha.point(lambda a: 0 if a else 255))
        frame.putalpha(alpha)
        frames[size] = frame
        if size in PNG_SIZES:
            frame.save(ASSETS / f"aedt_builder_approver_{size}.png", optimize=True)
    frames[256].save(
        ASSETS / "aedt_builder_approver.ico",
        sizes=[(n, n) for n in ICO_SIZES],
        append_images=[frames[n] for n in ICO_SIZES if n < 256],
    )


if __name__ == "__main__":
    main()
