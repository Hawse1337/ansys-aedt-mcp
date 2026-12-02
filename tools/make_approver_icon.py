"""Regenerate the Builder Approver's document-and-check icon with Pillow."""
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

# Artwork coordinates are in points on a 128 × 128 canvas.
SCALE = 12
CANVAS = (128 * SCALE, 128 * SCALE)
ASSETS = Path(__file__).resolve().parent / "assets"
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)


def pt(x, y):
    return round(x * SCALE), round(y * SCALE)


def rounded_box(left, top, right, bottom, radius):
    mask = Image.new("L", CANVAS)
    ImageDraw.Draw(mask).rounded_rectangle(
        [pt(left, top), pt(right, bottom)], radius=radius * SCALE, fill=255
    )
    return mask


def gradient(top, bottom):
    ramp = Image.linear_gradient("L").resize(CANVAS)
    return Image.composite(Image.new("RGB", CANVAS, bottom), Image.new("RGB", CANVAS, top), ramp)


def draw_icon():
    tile = rounded_box(1, 1, 127, 127, 29)
    artwork = gradient("#203E51", "#101E33")

    back = rounded_box(22, 24, 87, 101, 10).rotate(
        10, resample=Image.Resampling.BICUBIC, center=pt(54, 62)
    )
    artwork.paste(gradient("#53D4C3", "#198284"), mask=back)

    # A folded corner makes the front sheet recognizable at taskbar scale.
    front = rounded_box(34, 25, 105, 104, 11)
    ImageDraw.Draw(front).polygon(
        [pt(78, 24.9), pt(106, 24.9), pt(106, 53)], fill=0
    )
    shadow = ImageChops.offset(front, -SCALE, 3 * SCALE).filter(ImageFilter.GaussianBlur(3 * SCALE))
    artwork.paste("#133843", mask=shadow.point(lambda value: value * 0.55))
    artwork.paste(gradient("#DEFFF4", "#76E4C3"), mask=front)

    fold = Image.new("L", CANVAS)
    ImageDraw.Draw(fold).polygon(
        [pt(x, y) for x, y in (
            (78, 25), (105, 52), (86, 51), (83, 50.5), (80.5, 49),
            (79, 46.5), (78.5, 43),
        )], fill=255
    )
    fold = ImageChops.multiply(front, fold)
    fold_shadow = ImageChops.offset(fold, 0, SCALE).filter(ImageFilter.GaussianBlur(SCALE))
    artwork.paste("#399C8B", mask=ImageChops.multiply(front, fold_shadow))
    artwork.paste(gradient("#F3FFF8", "#D1FFEB"), mask=fold)

    # Rounded terminals keep the mark open and readable in the 16 px frame.
    draw = ImageDraw.Draw(artwork)
    check = [(49, 68.5), (61.5, 81), (87.5, 57.5)]
    stroke = 9
    draw.line([pt(*p) for p in check], width=stroke * SCALE, fill="#10494B", joint="curve")
    radius = stroke / 2
    for x, y in check:
        draw.ellipse([pt(x - radius, y - radius), pt(x + radius, y + radius)], fill="#10494B")

    artwork.putalpha(tile)
    return artwork


def main():
    ASSETS.mkdir(parents=True, exist_ok=True)
    artwork = draw_icon()
    for size in (32, 64, 128, 256, 1024):
        frame = artwork.resize((size, size), Image.Resampling.LANCZOS)
        frame.save(ASSETS / f"aedt_builder_approver_{size}.png", optimize=True)
    artwork.save(
        ASSETS / "aedt_builder_approver.ico", sizes=[(s, s) for s in ICO_SIZES],
    )


if __name__ == "__main__":
    main()
