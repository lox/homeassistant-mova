"""Render the LiDAX cloud snapshot without publishing raw map records."""

import json
import re
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from .cloud import CloudError


def _parts(batch, prefix):
    keys = sorted(
        int(k.split(".")[1]) for k in batch if re.fullmatch(prefix + r"\.[0-9]{1,5}", k)
    )
    if keys != list(range(len(keys))) or len(keys) > 4096:
        raise ValueError
    text = "".join(batch[f"{prefix}.{i}"] for i in keys)
    offset = int(batch.get(prefix + ".info", 0))
    if not 0 <= offset <= len(text) or len(text) > 4_194_304:
        raise ValueError
    return text[:offset], text[offset:]


def active_slot(inventory):
    current = [slot for slot, active in inventory.items() if active]
    return current[0] if len(current) == 1 else None


def render_map(batch, inventory, was_dual=False):
    try:
        # A second slot can be empty. Never overlay one yard's track on another.
        maps = [
            json.loads(item)
            for part in _parts(batch, "MAP")
            if part.strip()
            for item in json.loads(part)
        ]
        non_empty = [m for m in maps if m["mowingAreas"]["value"]]
        dual = len(non_empty) > 1 or len(inventory) > 1
        active = active_slot(inventory)
        if len(non_empty) == 1 and "mapIndex" not in non_empty[0]:
            # Only a single confirmed inventory row identifies an unnumbered lawn.
            if was_dual or dual:
                return {"maps": {}, "dual": True}
            if active is None:
                return {**_render_lawn(non_empty[0], batch), "maps": {}, "zone_ids": []}
            non_empty[0]["mapIndex"] = active
        lawns = {}
        for lawn in non_empty:
            index = lawn.get("mapIndex")
            if type(index) is int and index in (0, 1):
                # Two records claiming one slot identify neither lawn.
                lawns[index] = lawn if index not in lawns else None
    except (
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        OverflowError,
        RecursionError,
        AttributeError,
    ) as exc:
        raise CloudError("Invalid map") from exc

    confirmed = (
        len(lawns) == len(non_empty)
        and lawns.keys() == inventory.keys()
        and active is not None
    )
    track = batch if not was_dual and not dual and (confirmed or not inventory) else {}
    slots = {}
    for index, lawn in lawns.items():
        if lawn is None:
            continue
        try:
            slots[index] = _render_lawn(lawn, track)
        except CloudError:
            continue  # A broken boundary must not hide the other lawn.
    result = {"maps": slots}
    if dual:
        result["dual"] = True
    if confirmed and active in slots:
        result.update(slots[active], dual=dual)
    elif len(slots) == 1 and not inventory and not dual and not was_dual:
        # Older firmware may not report MAPL. Keep the image, never infer a command target.
        result.update(next(iter(slots.values())), zone_ids=[])
    return result


def _render_lawn(lawn, batch):
    try:
        groups = []
        zone_ids = set()
        for key in ("mowingAreas", "forbiddenAreas", "paths"):
            paths = []
            for index, record in lawn[key]["value"]:
                points = [(int(p["x"]), -int(p["y"])) for p in record["path"]]
                if len(points) < (2 if key == "paths" else 3) or record.get(
                    "shapeType", 0
                ) not in (0, 1):
                    raise ValueError
                paths.append(points)
                if key == "mowingAreas" and type(index) is int and 0 < index < 100:
                    # The saved map indexes zones from one; the app mows these.
                    # Odd indices only lose their button, not the whole map.
                    zone_ids.add(index)
            groups.append(paths)
        zones, exclusions, links = groups
        area = float(lawn["totalArea"])
        if not 0 < area < 1_000_000:
            raise ValueError
        xs, ys = zip(*(p for group in groups for path in group for p in path))
        left, top = min(xs), min(ys)
        width, height = max(xs) - left, max(ys) - top
        if max(map(abs, (*xs, *ys))) > 1_000_000 or min(width, height) <= 0:
            raise ValueError
    except (
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        OverflowError,
        RecursionError,
    ) as exc:
        raise CloudError("Invalid map") from exc

    scale = min(1110 / width, 1000 / height)

    def project(point):
        x, y = point
        return round(600 + (x - left - width / 2) * scale), round(
            545 + (y - top - height / 2) * scale
        )

    image = Image.new("RGB", (1200, 1200), "#f8f7f0")
    draw = ImageDraw.Draw(image)
    for zone in zones:
        draw.polygon(list(map(project, zone)), "#cbe5c3", "#245843", 5)
    for link in links:
        draw.line(list(map(project, link)), "#cd7912", 12)

    # MOVA sometimes clears the first chunk but leaves a partial saved trail.
    # Keep complete coordinate pairs, never join over a pen-up marker.
    try:
        head, tail = _parts(batch, "M_PATH")
        trail = tail or head
    except (ValueError, TypeError, KeyError, OverflowError):
        trail = ""
    prev = None
    drawn = False
    for x, y in re.findall(r"\[(-?\d{1,5}),(-?\d{1,5})\]", trail):
        if (x, y) == ("32767", "-32768"):
            prev = None
            continue
        point = project((int(x) * 10, -int(y) * 10))
        if not (0 <= point[0] < 1200 and 0 <= point[1] < 1070):
            prev = None
            continue
        if prev is not None:
            draw.line([prev, point], "#186c99", 3)
            drawn = True
        prev = point
    for zone in exclusions:
        draw.polygon(list(map(project, zone)), "#ffc9b4", "#b83c23", 5)
    font = ImageFont.load_default(size=40)
    for x, color, label in [
        (50, "#186c99", "Saved track" if drawn else "No track"),
        (510, "#b83c23", "No-go"),
        (855, "#cd7912", "Link"),
    ]:
        draw.rounded_rectangle((x, 1093, x + 64, 1107), 7, fill=color)
        draw.text((x + 83, 1100), label, font=font, fill="#153c32", anchor="lm")
    if drawn:
        draw.text(
            (600, 1160),
            "Track may be partial",
            font=ImageFont.load_default(size=32),
            fill="#48635a",
            anchor="mm",
        )
    output = BytesIO()
    image.save(output, format="PNG")
    return {
        "png": output.getvalue(),
        "mapped": round(area, 2),
        "zones": len(zones),
        "zone_ids": sorted(zone_ids),
        "exclusions": len(exclusions),
        "paths": len(links),
    }
