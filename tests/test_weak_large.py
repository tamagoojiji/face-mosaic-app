"""大きいのに確信度の最大が低い枠（壁・料理・場面全体の誤検出）をぼかさない（weak_large）。"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from worker.engine import video as v  # noqa: E402

SHORT = 720
INFO = {"out_width": 720, "out_height": 1280, "fps": 30.0}


def track(tid, h, confs, x=100.0, frames=None):
    frames = frames or len(confs)
    box = {"x": x, "y": 100.0, "w": h * 0.75, "h": h}
    return {"id": tid, "first_frame": 0, "boxes": {i * 2: dict(box) for i in range(frames)},
            "confs": list(confs), "med_h": h, "med_conf": sorted(confs)[len(confs) // 2], "med_box": box}


def test_weak_large_rule():
    assert v.weak_large(track(1, 0.5 * SHORT, [0.45, 0.6, 0.5]), SHORT)          # 大きい・最大 0.6
    assert not v.weak_large(track(2, 0.5 * SHORT, [0.5, 0.7, 0.6]), SHORT)       # 最大 0.7 は顔の可能性を残す
    assert not v.weak_large(track(3, 0.1 * SHORT, [0.42, 0.45, 0.44]), SHORT)    # 小さい顔は対象外
    assert not v.weak_large(track(4, 0.5 * SHORT, [0.9, 0.92]), SHORT)           # 大きく写った本物の顔


def test_decide_and_review_skip_weak_large():
    ts = [track(0, 0.1 * SHORT, [0.9] * 3), track(1, 0.6 * SHORT, [0.45, 0.6, 0.5], x=300.0),
          track(2, 0.6 * SHORT, [0.6, 0.75, 0.7], x=500.0)]
    keep, blur = v.decide(ts, [], {}, {}, SHORT)
    assert blur == {0, 2}
    ids = [i["id"] for i in v.review_lists(INFO, ts, keep, 720)["blur"]]
    assert 1 not in ids and 0 in ids


def test_weak_large_is_drop_not_keep():
    # keep のままだと、その上に来た他の顔の補間枠を消してしまう（filled_track_boxes の on_keep）
    ts = [track(0, 0.1 * SHORT, [0.9] * 3), track(1, 0.6 * SHORT, [0.55, 0.6, 0.58])]
    v.classify_tracks_global(ts, SHORT, "background", v.FACE_KEEP_RATIO, v.FACE_MIN_FRAC)
    assert ts[1]["action"] == "drop" and ts[1]["reason"] == "weak_large"


def test_nothing_changes_without_large_weak_tracks():
    ts = [track(0, 0.1 * SHORT, [0.9] * 3), track(1, 0.05 * SHORT, [0.42, 0.44, 0.43])]
    keep, blur = v.decide(ts, [], {}, {}, SHORT)
    assert blur == {0, 1}
