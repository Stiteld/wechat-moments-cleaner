#!/usr/bin/env python3
"""Offline self-test for the screenshot-analysis half of the cleaner.

No WeChat window, network, or screenshot is needed. A synthetic white canvas
has the WeChat-blue trash-can template drawn at a known location plus several
blue distractors. find_trash() must return the right-most exact template.
"""
from __future__ import annotations

import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from vision_ops import TRASH_TEMPLATE, analyze_array, find_trash, time_column_bands  # noqa: E402


def draw_template(canvas: np.ndarray, x0: int, y0: int) -> None:
    for dy, row in enumerate(TRASH_TEMPLATE):
        for dx, ch in enumerate(row):
            if ch == "#":
                canvas[y0 + dy, x0 + dx] = (78, 102, 148)


def main() -> int:
    # 891x1218 = observed WeChat album window; white-ish background.
    canvas = np.full((1218, 891, 3), 246, dtype=np.int16)
    # Blue distractors: a solid block and a few single-pixel glyph fragments.
    canvas[300:304, 300:330] = (75, 105, 160)
    canvas[340:346, 150:170] = (75, 105, 160)
    # Two visually identical trash glyphs: the right-most is the real button.
    draw_template(canvas, 120, 340)
    draw_template(canvas, 500, 335)
    # A non-blue trash-like dark shape must not match.
    for dy, row in enumerate(TRASH_TEMPLATE):
        for dx, ch in enumerate(row):
            if ch == "#":
                canvas[600 + dy, 300 + dx] = (150, 150, 150)

    found = find_trash(canvas)
    assert found is not None, "trash not found in synthetic screenshot"
    assert (found["x"], found["y"]) == (507, 343), found
    assert found["iou"] == 1.0, found

    # Year separators must be wider than date bands; tiny date-like text is found.
    blank = np.full((1218, 891, 3), 246, dtype=np.int16)
    blank[860:889, 66:126] = 60   # a small date band
    bands = time_column_bands(blank)
    assert any(b["kind"] == "date" for b in bands), bands
    # Responsive layout: same UI in a user-resized 790x1135 window.
    blank2 = np.full((1135, 790, 3), 246, dtype=np.int16)
    blank2[842:871, 42:102] = 60
    bands2 = time_column_bands(blank2)
    assert any(b["kind"] == "date" and b["center_y"] == 856 for b in bands2), bands2
    assert find_trash(blank2) is None
    # Left time-column content check: a YEAR heading alone (orphan rows whose
    # date label disappeared with an earlier deletion) still means content
    # remains; "今天" alone means the album is empty.
    orphan = np.full((1309, 929, 3), 246, dtype=np.int16)
    orphan[632:663, 81:145] = 60     # 今天 (taller, 64x31)
    orphan[894:931, 40:167] = 60     # 2016年 year heading (127x37)
    jo = analyze_array(orphan)
    assert jo["state"] == "list", jo["state"]
    assert jo["today_band"] is not None and jo["top_date"] is None, jo
    assert jo["has_time_label"] is True and jo["no_post_visible"] is False, jo
    empty = np.full((1309, 929, 3), 246, dtype=np.int16)
    empty[632:663, 81:145] = 60     # only 今天
    je = analyze_array(empty)
    assert je["state"] == "list" and je["has_time_label"] is False and je["no_post_visible"] is True, je
    print("selftest OK", found)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
