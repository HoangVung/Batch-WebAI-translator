"""Check that a localized edit changes no pixels outside its approved rectangles."""
import argparse
import json

from PIL import Image, ImageChops, ImageDraw


def verify(original, edited, rectangles):
    with Image.open(original) as before, Image.open(edited) as after:
        before.load()
        after.load()
        if before.size != after.size:
            raise ValueError("Image dimensions changed.")
        allowed_modes = {"1", "L", "LA", "P", "RGB", "RGBA"}
        if before.mode not in allowed_modes or after.mode not in allowed_modes:
            raise ValueError("Unsupported pixel modes. Use a lossless comparison for this mode.")
        dpi = before.info.get("dpi")
        dest_dpi = after.info.get("dpi")
        if dpi and (not dest_dpi or len(dpi) != len(dest_dpi) or any(
            abs(x - y) > 0.1 for x, y in zip(dpi, dest_dpi)
        )):
            raise ValueError("Declared DPI was not preserved.")
        width, height = before.size
        outside = Image.new("L", before.size, 255)
        draw = ImageDraw.Draw(outside)
        for x0, y0, x1, y1 in rectangles:
            if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
                raise ValueError("Rectangle is outside the image or has no area.")
            draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=0)

        bands = ImageChops.difference(before.convert("RGBA"), after.convert("RGBA")).split()
        changes = Image.new("L", before.size)
        for band in bands:
            changes = ImageChops.lighter(changes, band)
        changed_bbox = changes.getbbox()
        if changed_bbox is None:
            raise ValueError("No pixels changed; keep the existing page.")
        unexpected_bbox = ImageChops.multiply(changes, outside).getbbox()
        if unexpected_bbox is not None:
            raise ValueError(f"Pixels changed outside allowed rectangles: {unexpected_bbox}")
        return {"size": [width, height], "changed_bbox": changed_bbox, "rectangles": len(rectangles)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original")
    parser.add_argument("edited")
    parser.add_argument(
        "--rect", action="append", type=int, nargs=4, required=True,
        metavar=("X0", "Y0", "X1", "Y1"),
        help="Allowed region; right and bottom coordinates are exclusive. Repeat as needed.",
    )
    args = parser.parse_args()
    try:
        result = verify(args.original, args.edited, args.rect)
    except (OSError, ValueError) as error:
        parser.exit(1, f"FAIL: {error}\n")
    print(json.dumps({"ok": True, **result}))


if __name__ == "__main__":
    main()
