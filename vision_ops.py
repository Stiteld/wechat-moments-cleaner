#!/usr/bin/env python3
"""Screenshot analysis for the WeChat Moments self-album cleaner.

The WeChat Moments surface on Windows is rendered by a native child window,
so UI Automation only exposes the empty browser shell.  This helper therefore
works on the screenshot pixels:

* classify the current screen as list / cover list / post detail;
* locate the blue trash-can glyph next to the timestamp below a post;
* find text bands in the left-hand time column (date rows vs. year rows).

Usage: python vision_ops.py <screenshot.png>
Output: one line of JSON.
"""
from __future__ import annotations

import json
import sys

import numpy as np
from PIL import Image


def components(mask: np.ndarray):
    """8-connected components -> (area, x0, y0, x1, y1)."""
    ys, xs = np.nonzero(mask)
    remaining = set(zip(xs.tolist(), ys.tolist()))
    found = []
    while remaining:
        todo = [remaining.pop()]
        comp = list(todo)
        while todo:
            x, y = todo.pop()
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    q = (x + dx, y + dy)
                    if q in remaining:
                        remaining.remove(q)
                        todo.append(q)
                        comp.append(q)
        cx = [p[0] for p in comp]
        cy = [p[1] for p in comp]
        found.append((len(comp), min(cx), min(cy), max(cx), max(cy)))
    return found


TRASH_TEMPLATE = [
    ".....#####.....",
    "......###......",
    "###############",
    "###############",
    "..###########..",
    "..###########..",
    "..###.###.###..",
    "..###.###.###..",
    "..###.###.###..",
    "..###.###.###..",
    "..###.###.###..",
    "..###.###.###..",
    "..###.###.###..",
    "..###########..",
    "..###########..",
    "..###########..",
    "...#########...",
]
TRASH_REF = np.array([[c == "#" for c in row] for row in TRASH_TEMPLATE], dtype=bool)


def find_trash(a: np.ndarray):
    """Return the centre of the blue trash glyph below the post text.

    The trash glyph is a 15x17 px antialiased WeChat-blue icon.  A blue
    public-account name in the timestamp line is also blue and can have a
    similar pixel count, so a component is accepted only when its binary
    shape matches the known trash-can silhouette (IoU >= 0.85).  This also
    prevents clicking a blue link instead of the trash when a page is only
    partially loaded.
    """
    h, w = a.shape[:2]
    mask = (a[:, :, 2] - a[:, :, 0] > 10) & (a[:, :, 0] < 180)
    mask[:250, :] = False
    # The trash glyph follows the timestamp text on the left; ignore anything
    # far across the window (e.g. thumbnails/comment dots on the right).
    mask[:, min(w, max(700, int(w * 0.86))):] = False
    cands = []
    for area, x0, y0, x1, y1 in components(mask):
        w, h = x1 - x0 + 1, y1 - y0 + 1
        if not (13 <= w <= 17 and 15 <= h <= 19 and 130 <= area <= 200):
            continue
        # Rasterize the component over its own bounding box.
        # (Recompute the tiny component's pixels from the global mask.)
        sub = mask[y0:y1 + 1, x0:x1 + 1]
        if sub.shape != TRASH_REF.shape:
            continue
        inter = int(np.logical_and(sub, TRASH_REF).sum())
        union = int(np.logical_or(sub, TRASH_REF).sum())
        iou = inter / union if union else 0.0
        if iou >= 0.85:
            cands.append((iou, area, (x0 + x1) // 2, (y0 + y1) // 2,
                          x0, y0, w, h))
    if not cands:
        return None
    # The real trash icon is the right-most blue glyph on the timestamp line.
    # A partially loaded detail page can briefly show a blue account-name
    # glyph whose silhouette accidentally looks similar; picking the
    # right-most matching glyph avoids clicking that link.
    cands.sort(key=lambda c: (c[2], c[0]), reverse=True)
    best = cands[0]
    return {"x": int(best[2]), "y": int(best[3]), "candidates": len(cands),
            "area": int(best[1]), "w": int(best[6]), "h": int(best[7]),
            "iou": round(float(best[0]), 3)}


def time_column_bands(a: np.ndarray):
    """Find dark text bands in the left-hand date/month column.

    Rows such as '2016年' are year separators (wide, bold); rows such as
    '14 1月' or '今天' are small date bands.  The first small band is '今天'
    (the camera/compose row).  The next small band is the date label of the
    topmost post.  Year separators and the cover/banner region are ignored.
    """
    h, w = a.shape[:2]
    gray = a.sum(axis=2) / 3.0
    # The date column is on the left and the thumbnail/content column starts
    # just to its right.  These fractions were calibrated at both 891x1218 and
    # 790x1135; they intentionally exclude the thumbnail edge at ~19% width.
    x0, x1 = max(0, int(w * 0.02)), int(w * 0.18)
    sub = gray[:, x0:x1]
    mask = sub < 125
    counts = mask.sum(axis=1)
    ys = np.flatnonzero(counts > 2)
    runs = []
    for y in ys:
        y = int(y)
        if runs and y - runs[-1][1] <= 4:
            runs[-1][1] = y
        else:
            runs.append([y, y])
    bands = []
    for y0, y1 in runs:
        band = mask[y0:y1 + 1]
        xs = np.flatnonzero(band.any(axis=0)) + x0
        w, h = int(xs.max() - xs.min() + 1), y1 - y0 + 1
        if y0 < 75:              # app tab strip
            continue
        if h > 80:               # cover photo / large media
            continue
        if h < 8:
            continue
        if w > 95 or h > 36:
            kind = "year"        # e.g. 2018年
        elif w >= 40 and h >= 20:
            kind = "date"        # e.g. 今天, 14 1月
        else:
            kind = "fragment"
        bands.append({"x0": int(xs.min()), "x1": int(xs.max()),
                      "y0": y0, "y1": y1, "w": w, "h": h, "kind": kind})
    date_bands = [b for b in bands if b["kind"] == "date"]
    for i, b in enumerate(date_bands):
        b["date_index"] = i
        b["center_y"] = (b["y0"] + b["y1"]) // 2
    return bands


def analyze_array(a):
    """Classify a screenshot passed as an (H, W, 3) RGB array."""
    a = np.asarray(a).astype(int)
    h, w = a.shape[:2]
    # Detail page: back arrow at the far left of the title bar, mostly-white
    # content.  Cover-list page: dark/colourful cover image in the top area.
    arrow_dark = int((a[88:126, 28:78].sum(axis=2) < 300).sum())
    top_mean = float(a[110:500, 100:800].mean())
    if top_mean < 150:
        state = "list_cover"
    elif arrow_dark > 20:
        state = "detail"
    else:
        state = "list"
    out = {"state": state, "width": w, "height": h}
    if state == "detail":
        out["trash"] = find_trash(a)
    else:
        bands = time_column_bands(a)
        out["time_bands"] = bands
        dates = [b for b in bands if b["kind"] == "date"]
        years = [b for b in bands if b["kind"] == "year"]
        # "今天" is the compose block (a little taller/wider than a real date
        # label).  A post may lose its date/month label after earlier same-day
        # posts are deleted, so a YEAR heading on the left also proves that
        # content remains below it.  Do not assume the first date band is
        # necessarily "今天": after scrolling it may be a real post date.
        today_bands = [b for b in dates if b["h"] >= 31 and b["w"] >= 60]
        post_dates = [b for b in dates if b not in today_bands]
        out["today_band"] = today_bands[0] if today_bands else None
        out["post_date_labels"] = post_dates
        out["has_time_label"] = bool(post_dates or years)
        out["top_date"] = post_dates[0] if post_dates else None
        # Content exists if ANY post date/month label OR a year separator
        # remains in the left-hand time column.  "今天" alone (empty album)
        # does not count as remaining content.
        out["no_post_visible"] = not out["has_time_label"]
    return out


def analyze(path: str):
    """Classify a screenshot file."""
    return analyze_array(np.asarray(Image.open(path).convert("RGB")).astype(int))


if __name__ == "__main__":
    print(json.dumps(analyze(sys.argv[1]), ensure_ascii=False))
