"""カット対応（枠がカットをまたがない・最初の検出より前へ伸ばす）とテロップ保護（白文字＋黒縁を元の画素で戻す）。ffmpeg 不要。"""
import cv2
import numpy as np

from worker.engine import video
from worker.engine.mosaic import mosaic_face, restore_telop


def track(tid, frames, x=100.0):
    boxes = {f: {"x": x, "y": 50.0, "w": 40.0, "h": 40.0, "conf": 0.9} for f in frames}
    return {"id": tid, "action": "blur", "boxes": boxes}


def test_lead_frames_before_first_detection():
    (_t, filled), = video.filled_track_boxes([track(1, [10, 12])], n_frames=40, detect_every=1)
    assert min(filled) == 10 - video.LEAD_FRAMES


def test_boxes_do_not_cross_cuts():
    # カットが 10 と 14: 10〜13 の場面のトラックは 9 以前にも 14 以降にも出ない
    (_t, filled), = video.filled_track_boxes([track(1, [11, 12])], n_frames=40, detect_every=1, cuts=[10, 14])
    assert sorted(filled) == [10, 11, 12, 13]


def test_no_interpolation_across_cut():
    # カット検出より前の tracks.json を想定: 1 本のトラックがカット（5）をまたいでいても、その隙間は埋めない
    (_t, filled), = video.filled_track_boxes([track(1, [2, 8])], n_frames=40, detect_every=1, cuts=[5])
    assert sorted(filled) == [0, 1, 2] + list(range(8, 8 + video.HOLD_TAIL_FRAMES + 1))


def _frame_with_text(fill=(255, 255, 255), edge=(0, 0, 0), bg=(128, 128, 128)):
    """地の上に、縁取り（4 画素）つきの文字列を 1 行。色は引数で変える。"""
    m = np.zeros((400, 900), np.uint8)
    cv2.putText(m, "TELOP TEXT HERE", (40, 220), cv2.FONT_HERSHEY_SIMPLEX, 2.6, 255, 6)
    ring = cv2.dilate(m, np.ones((9, 9), np.uint8))
    img = np.full((400, 900, 3), bg, np.uint8)
    img[ring > 0] = edge
    img[m > 0] = fill
    return img, m > 0


BOX = {"x": 380, "y": 130, "w": 130, "h": 130}   # 文字列のまん中に置いた顔の枠


def _restored_ratio(fill, edge, bg=(128, 128, 128)):
    src, text = _frame_with_text(fill, edge, bg)
    arr = src.copy()
    mosaic_face(arr, BOX, 0, "blur")
    inner = np.zeros_like(text)
    inner[BOX["y"] + 20:BOX["y"] + BOX["h"] - 20, BOX["x"] + 20:BOX["x"] + BOX["w"] - 20] = True
    px = text & inner
    assert px.sum() > 200
    before = (np.abs(arr[px].astype(int) - np.array(fill)).max(axis=1) <= 25).mean()
    restore_telop(arr, src, [BOX])
    after = (np.abs(arr[px].astype(int) - np.array(fill)).max(axis=1) <= 25).mean()
    # 文字から離れた地の所はぼけたまま
    near = cv2.dilate((src != np.array(bg, np.uint8)).any(axis=2).astype(np.uint8), np.ones((13, 13), np.uint8)) > 0
    far = inner & ~near
    assert far.sum() > 50 and (arr[far] != np.array(bg, np.uint8)).any(axis=1).mean() > 0.9
    return before, after


def test_telop_restored_any_color():
    # 白＋黒縁／赤＋白縁／青＋白縁／黄＋茶縁／暗い赤＋明るい縁: ぼかすと消え、戻すと残る
    for fill, edge in (((255, 255, 255), (0, 0, 0)), ((230, 30, 30), (255, 255, 255)), ((30, 50, 200), (255, 255, 255)),
                       ((250, 220, 60), (90, 50, 10)), ((110, 5, 5), (255, 215, 150))):
        before, after = _restored_ratio(fill, edge)
        assert before < 0.2 and after > 0.9, (fill, edge, before, after)


def test_plain_white_not_restored():
    # 縁取りも並びも無い白（壁・服・歯など）は戻さない
    src = np.full((300, 300, 3), 120, np.uint8)
    src[100:200, 100:200] = 255
    arr = src.copy()
    box = {"x": 90, "y": 90, "w": 120, "h": 120}
    mosaic_face(arr, box, 0, "blur")
    assert not restore_telop(arr, src, [box])


def test_shapes_only_inside_face_not_restored():
    # 顔の枠の中だけにある線（眉・目・口に見立てた 5 本）は、外に文字の並びが無いので戻さない
    src = np.full((400, 600, 3), 190, np.uint8)
    for x in (230, 270, 310, 350):
        cv2.line(src, (x, 170), (x + 25, 170), (30, 30, 30), 5)
    cv2.line(src, (260, 240), (340, 240), (30, 30, 30), 5)
    arr = src.copy()
    box = {"x": 200, "y": 120, "w": 200, "h": 180}
    mosaic_face(arr, box, 0, "blur")
    assert not restore_telop(arr, src, [box])
