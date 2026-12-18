import cv2
import numpy as np

from filmtool import field


def _grass_with_line(p0, p1, width=6):
    img = np.zeros((720, 1280, 3), np.uint8)
    img[:] = (40, 150, 110)                                # grass (BGR)
    noise = np.random.default_rng(0).integers(-15, 15, img.shape)
    img = np.clip(img.astype(int) + noise, 0, 255).astype(np.uint8)
    cv2.line(img, p0, p1, (40, 60, 220), width)            # red paint
    return img


def test_finds_a_painted_line_but_not_a_red_jersey():
    img = _grass_with_line((100, 650), (1200, 560))
    img[300:420, 600:640] = (30, 30, 200)                  # a player in red
    top = np.full(1280, 200)
    boxes = np.array([[590, 280, 650, 440]], float)
    segs = field.paint_segments(img, boxes, top)
    assert len(segs) == 1
    x1, y1, x2, y2 = segs[0]
    assert min(x1, x2) < 200 and max(x1, x2) > 1100


def test_dashed_line_is_joined():
    img = _grass_with_line((100, 650), (1200, 560))
    for x in range(150, 1200, 120):                        # paint worn away in patches
        img[500:720, x:x + 30] = (40, 150, 110)
    segs = field.paint_segments(img, np.zeros((0, 4)), np.full(1280, 200))
    assert len(segs) == 1


def test_lines_must_stay_put_on_the_ground():
    real = np.array([[100, 650, 1200, 560]], float)
    steps = []
    for i in range(20):
        cam = np.array([3.0 * i, 0.0])                     # the camera pans; the paint moves with it
        fake = np.array([[100, 300 + 17 * i, 900, 320 + 23 * i]], float)   # a different one each time
        steps.append({"t": i / 2, "cam": cam, "lines": np.vstack([real + np.tile(cam, 2), fake])})
    out = field.field_lines(steps)
    assert all(len(x["lines"]) == 1 for x in out) and len(out) == 20

