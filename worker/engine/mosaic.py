"""顔のモザイク（色補正なし）。

~/dev/tools/photo-retouch/retouch.py の mosaic_face と、それが使うぼかし関数をコピーしたもの
（2026-10-24）。変更点は1つだけ: 既定を「ブロック粗め＝顔ごとに block=max(4, round(w/4))」にした
（DESIGN 2節）。
"""

import functools
import math

import cv2
import numpy as np
from PIL import Image


def _box_sizes(sigma, n=3):
    w_ideal = math.sqrt(12.0 * sigma * sigma / n + 1.0)
    wl = int(math.floor(w_ideal))
    if wl % 2 == 0:
        wl -= 1
    wl = max(wl, 1)
    wu = wl + 2
    m_ideal = (12.0 * sigma * sigma - n * wl * wl - 4.0 * n * wl - 3.0 * n) / (-4.0 * wl - 4.0)
    m = int(round(m_ideal))
    return [wl if i < m else wu for i in range(n)]


def _box_blur_axis(a, r, axis):
    if r < 1:
        return a
    n = a.shape[axis]
    r = min(r, max(n - 1, 1))
    pad = [(0, 0)] * a.ndim
    pad[axis] = (r + 1, r)
    ap = np.pad(a, pad, mode="edge")
    c = np.cumsum(ap, axis=axis, dtype=np.float32)
    zshape = list(c.shape)
    zshape[axis] = 1
    c = np.concatenate([np.zeros(zshape, dtype=np.float32), c], axis=axis)
    sl_hi = [slice(None)] * a.ndim
    sl_lo = [slice(None)] * a.ndim
    sl_hi[axis] = slice(2 * r + 1, 2 * r + 1 + n)
    sl_lo[axis] = slice(0, n)
    return ((c[tuple(sl_hi)] - c[tuple(sl_lo)]) / float(2 * r + 1)).astype(np.float32)


def _box_gauss(a, sigma):
    mean = float(a.mean())
    x = (a - mean).astype(np.float32)
    for w in _box_sizes(sigma):
        r = (w - 1) // 2
        x = _box_blur_axis(x, r, 0)
        x = _box_blur_axis(x, r, 1)
    return (x + mean).astype(np.float32)


def gaussian_blur(a, sigma):
    if sigma < 0.4:
        return a.copy()
    h, w = a.shape
    k = 1
    if sigma > 6.0:
        k = int(max(1, min(8, sigma // 4)))
    if k > 1:
        sw, sh = max(4, w // k), max(4, h // k)
        small = np.asarray(Image.fromarray(a, "F").resize((sw, sh), Image.BILINEAR),
                           dtype=np.float32)
        blurred = _box_gauss(small, sigma / k)
        return np.asarray(Image.fromarray(blurred, "F").resize((w, h), Image.BILINEAR),
                          dtype=np.float32)
    return _box_gauss(a, sigma)


def smoothstep(x, lo, hi):
    t = np.clip((x - lo) / (hi - lo), 0.0, 1.0)
    return (t * t * (3.0 - 2.0 * t)).astype(np.float32)


def _blur_rgb(region, sigma):
    """gaussian_blur と同じ「縮小→ぼかし→拡大」を cv2 で3色まとめて行う（動画の書き出しで毎コマ呼ばれるため）。"""
    h, w = region.shape[:2]
    k = int(max(1, min(8, sigma // 4))) if sigma > 6.0 else 1
    src = region.astype(np.float32)
    if k > 1:
        small = cv2.resize(src, (max(4, w // k), max(4, h // k)), interpolation=cv2.INTER_AREA)
        small = cv2.GaussianBlur(small, (0, 0), sigma / k, borderType=cv2.BORDER_REPLICATE)
        return cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
    return cv2.GaussianBlur(src, (0, 0), sigma, borderType=cv2.BORDER_REPLICATE)


@functools.lru_cache(maxsize=256)
def _grain(rh, rw):
    """すりガラスの微粒ノイズ（種が固定なので大きさごとに同じ）。"""
    rng = np.random.default_rng(20260921)
    grain = rng.uniform(-1.0, 1.0, size=(rh, rw)).astype(np.float32)
    grain = gaussian_blur(grain, 0.6)
    peak = float(np.abs(grain).max())
    if peak > 1e-6:
        grain *= 3.0 / peak
    grain.flags.writeable = False
    return grain


@functools.lru_cache(maxsize=256)
def _ellipse_mask(rh, rw):
    """楕円（縁はソフト）の重み。大きさごとに同じ。"""
    yy = (np.arange(rh, dtype=np.float32)[:, None] - (rh - 1) / 2.0) / (rh / 2.0)
    xx = (np.arange(rw, dtype=np.float32)[None, :] - (rw - 1) / 2.0) / (rw / 2.0)
    d = np.sqrt(xx * xx + yy * yy)
    mask = 1.0 - smoothstep(d, 0.8, 1.0)
    mask.flags.writeable = False
    return mask


def mosaic_face(arr8, box, block=0, style="pixel"):
    """顔矩形を 25% 拡大した楕円（縁は矩形幅の10%でソフト）内を隠す。

    style="pixel" … ブロック粗め（既定）。block=0 なら顔ごとに max(4, round(顔幅/4))。
    style="blur"  … すりガラス（顔幅の1/4のガウスぼかし＋微粒ノイズ）。
    戻り値は記録用の dict。領域が小さすぎて何もしなかったときは None。
    """
    H, W = arr8.shape[:2]
    x0 = int(math.floor(box["x"] - 0.25 * box["w"]))
    y0 = int(math.floor(box["y"] - 0.25 * box["h"]))
    x1 = int(math.ceil(box["x"] + 1.25 * box["w"]))
    y1 = int(math.ceil(box["y"] + 1.25 * box["h"]))
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(W, x1), min(H, y1)
    rw, rh = x1 - x0, y1 - y0
    if rw < 4 or rh < 4:
        return None

    region = arr8[y0:y1, x0:x1]
    info = {}

    if style == "pixel":
        b = block if block > 0 else max(4, int(round(box["w"] / 4.0)))
        b = max(2, min(b, rw, rh))
        small = Image.fromarray(region).resize(
            (max(1, rw // b), max(1, rh // b)), Image.BOX)
        fill = np.asarray(small.resize((rw, rh), Image.NEAREST), dtype=np.float32)
        info["block"] = b
    else:
        sigma = max(3.0, 0.25 * box["w"])
        fill = _blur_rgb(region, sigma) + _grain(rh, rw)[:, :, None]
        np.clip(fill, 0.0, 255.0, out=fill)
        info["sigma"] = round(sigma, 2)

    mask = _ellipse_mask(rh, rw)[:, :, None]

    arr8[y0:y1, x0:x1] = np.rint(
        region.astype(np.float32) * (1.0 - mask) + fill * mask).astype(np.uint8)
    return info


# ---------------------------------------------------------------- テロップ保護（色を問わない）

TELOP_SIDE = 540       # 判定はこの短辺まで縮めた画で行う（速さのため。文字の線は縮めても残る）
TELOP_R = 2            # 縮めた画での細かさの目安（画素）
TELOP_CONTRAST = 80    # 線とそのまわりの差（RGB の最大値か最小値で）がこれ以上
TELOP_STROKE = 0.36    # 線らしさ: 線幅÷√面積 がこれ以下（丸いかたまり＝顔は 0.5 前後）
TELOP_COLOR = 60       # 同じ行の文字とみなす色の差（RGB の平均の最大差）
TELOP_COLOR_IN = 45    # 顔の枠の中のかたまりを文字とみなすときの色の差（厳しめ）
TELOP_ENCLOSED = 0.8   # かたまりの 1〜2 画素外側の輪のうち、かたまりと強く違う画素の割合がこれ以上（全周が縁取りで囲まれている）
TELOP_GAP = 0.8        # 隣の文字との間隔（文字の大きさ比）がこれ以内
TELOP_COLOR_SHORT = 30 # 短い行（顔の枠の中の線も並びに数える）ときの色の差（さらに厳しめ）
TELOP_MIN_RUN = 4      # 連なりの数（自分を含む・顔の枠の中のものも数える）
TELOP_MIN_OUTER = 2    # そのうち顔の枠の外にある数
TELOP_MAX_SEEDS = 600


def _telop_layer(resp, ch, rgb, rois, boxes):
    """1 つの見方（明るい線／暗い線）で、ぼかす範囲 rois に掛かる文字の画素を返す。resp は線とまわりの差。"""
    r = TELOP_R
    mask = (resp >= TELOP_CONTRAST).astype(np.uint8)
    # 4 近傍でつなぐ（1 画素の細い縁取りで仕切られた文字の中身と外側の影が、斜めにつながらないように）
    n, labels, stats, cent = cv2.connectedComponentsWithStats(mask, connectivity=4)
    if n < 1 + TELOP_MIN_RUN:
        return None
    area = stats[1:, cv2.CC_STAT_AREA].astype(np.float32)
    x0 = stats[1:, cv2.CC_STAT_LEFT].astype(np.float32)
    y0 = stats[1:, cv2.CC_STAT_TOP].astype(np.float32)
    w = stats[1:, cv2.CC_STAT_WIDTH].astype(np.float32)
    h = stats[1:, cv2.CC_STAT_HEIGHT].astype(np.float32)
    x1, y1 = x0 + w, y0 + h
    size = np.maximum(w, h)
    cx, cy = cent[1:, 0], cent[1:, 1]
    inside = np.zeros(n - 1, bool)   # 中心が顔の枠の中
    for b in boxes:
        inside |= (cx >= b["x"]) & (cx <= b["x"] + b["w"]) & (cy >= b["y"]) & (cy <= b["y"] + b["h"])
    target = np.zeros(n - 1, bool)   # ぼかす範囲に掛かる
    for qx0, qy0, qx1, qy1 in rois:
        target |= (x1 > qx0) & (x0 < qx1) & (y1 > qy0) & (y0 < qy1)
    target &= (area >= 3) & (size <= 40 * r)
    if not target.any():
        return None

    flat = labels.ravel()
    # 線幅 ≒ 2×面積÷周の長さ（周＝かたまりの縁の画素数）
    edge = (mask & ~cv2.erode(mask, np.ones((3, 3), np.uint8))).ravel().astype(bool)
    perim = np.bincount(flat[edge], minlength=n)[1:].astype(np.float32)
    stroke = 2.0 * area / np.maximum(perim, 1.0)
    # 全周が囲まれているか: すぐ外側の輪で、かたまりの平均との差が大きい画素の割合
    chf = ch.astype(np.float32)
    mean = (np.bincount(flat, weights=chf.ravel(), minlength=n) / np.maximum(np.bincount(flat, minlength=n), 1)).astype(np.float32)
    # 縁取りが細い文字（1〜2 画素）もあるので、1 画素外側の輪と 2 画素外側の輪のどちらかで囲まれていればよい
    labf = labels.astype(np.float32)
    near1 = cv2.dilate(labf, np.ones((3, 3), np.uint8))
    near2 = cv2.dilate(labf, np.ones((5, 5), np.uint8))
    enclosed = np.zeros(n - 1, bool)
    for near, ring in ((near1, (near1 > 0) & (mask == 0)), (near2, (near2 > 0) & (near1 == 0))):
        rl = near[ring].astype(np.int64)
        strong = np.abs(chf[ring] - mean[rl]) >= 0.75 * TELOP_CONTRAST
        enclosed |= (np.bincount(rl, weights=strong, minlength=n)
                     / np.maximum(np.bincount(rl, minlength=n), 1))[1:] >= TELOP_ENCLOSED
    target &= enclosed
    if not target.any():
        return None
    # 文字らしい線（顔の枠の中にあるものも含める。枠の外かどうかは outer で持つ）
    seed = enclosed & (area >= 2 * r * r) & (size >= 3 * r) & (size <= 40 * r) \
        & (stroke / np.sqrt(area) <= TELOP_STROKE)
    if int((seed & ~inside).sum()) < TELOP_MIN_OUTER:
        return None
    si = np.nonzero(seed)[0]
    if len(si) > TELOP_MAX_SEEDS:
        si = si[np.argsort(-area[si])[:TELOP_MAX_SEEDS]]
    col = np.stack([np.bincount(flat, weights=rgb[:, :, c].ravel(), minlength=n)[1:] for c in range(3)], axis=1)
    col = (col / np.maximum(area, 1.0)[:, None]).astype(np.float32)
    sx0, sx1, sy0, sy1, ssize, scol, sstroke = x0[si], x1[si], y0[si], y1[si], size[si], col[si], stroke[si]
    souter = ~inside[si]

    def in_text_run(t, pool, col_tol, size_rng, stroke_rng, min_outer):
        """t が文字列の一部か。pool は並びに数える線（si の中の真偽）。"""
        # 同じ行の文字の候補: 色が近く、上下が重なり、自分より極端に小さくない線（自分は除く）
        ov = np.minimum(y1[t], sy1) - np.maximum(y0[t], sy0)
        mate = pool & (si != t) & (np.abs(scol - col[t]).max(axis=1) <= col_tol) \
            & (ov >= 0.5 * np.minimum(h[t], sy1 - sy0)) & (ssize >= size[t] / 1.3)
        if int((mate & souter).sum()) < min_outer:
            return False
        med = float(np.median(ssize[mate]))
        mate &= (ssize >= size_rng[0] * med) & (ssize <= size_rng[1] * med)   # 大きさがそろったものだけ
        if int((mate & souter).sum()) < min_outer:
            return False
        # 線幅がそろっている（同じ書体の文字は線の太さが同じ。顔の肌のような太いかたまりはここで外れる）
        sw = float(np.median(sstroke[mate]))
        mate &= (sstroke >= stroke_rng[0] * sw) & (sstroke <= stroke_rng[1] * sw)
        if int((mate & souter).sum()) < min_outer or not 0.45 * sw <= stroke[t] <= stroke_rng[1] * sw:
            return False
        # 行の帯（文字の上端・下端）に収まること
        top, bot = float(np.median(sy0[mate])), float(np.median(sy1[mate]))
        if y0[t] < top - 0.35 * med or y1[t] > bot + 0.35 * med:
            return False
        # 文字列＝すき間なく並んだ線の連なり: 自分を含め、隣との間隔が TELOP_GAP×文字の大きさ 以内で続くもの。
        # その連なりに TELOP_MIN_RUN 個以上あり、うち min_outer 個以上が顔の枠の外にあること
        ax0 = np.append(sx0[mate], x0[t])
        ax1 = np.append(sx1[mate], x1[t])
        aout = np.append(souter[mate], False)
        me = np.zeros(len(ax0), bool)
        me[-1] = True
        order = np.argsort(ax0)
        ax0, ax1, aout, me = ax0[order], ax1[order], aout[order], me[order]
        reach = np.maximum.accumulate(ax1)
        run = np.concatenate([[0], np.cumsum(ax0[1:] - reach[:-1] > TELOP_GAP * med)])
        mine = run == run[me][0]
        return int(mine.sum()) >= TELOP_MIN_RUN and int((mine & aout).sum()) >= min_outer

    keep = []
    everything = np.ones(len(si), bool)
    for t in np.nonzero(target)[0]:
        # ①長い行: 顔の枠の外だけで 3 つ以上連なる（許容はゆるめ）
        # ②短い行・顔が行の大半を覆う行: 枠の中の線も並びに数えるが、枠の外に 2 つ以上あり、色・大きさ・線幅を厳しくそろえる
        if in_text_run(t, souter, TELOP_COLOR_IN if inside[t] else TELOP_COLOR, (0.6, 1.6), (0.65, 1.5), 3) \
                or in_text_run(t, everything, TELOP_COLOR_SHORT, (0.7, 1.45), (0.75, 1.35), TELOP_MIN_OUTER):
            keep.append(t + 1)
    if not keep:
        return None
    lut = np.zeros(n, np.uint8)
    lut[keep] = 1
    return lut[labels]


def telop_mask(rgb, boxes, rois):
    """テロップ（縁取り・影つきの文字）のうち、ぼかす範囲 rois に掛かる画素を 0/1 で返す。色は問わない。rgb は TELOP_SIDE に縮めた画。

    文字とみなす条件: ①線の形で、まわりと強く分かれている（RGB の最大値・最小値それぞれで、明るい線と暗い線を拾う）
    ②全周が縁取り・影で囲まれている ③同じ行に、同じ色・大きさ・線幅の線がすき間なく 4 つ以上連なり、うち 2 つ以上が顔の枠 boxes の外にある。
    顔の枠の中だけにあるもの（眉・目・歯・ハイライト）は ③ で外れる。boxes・rois は rgb の座標。"""
    k = np.ones((10 * TELOP_R + 1, 10 * TELOP_R + 1), np.uint8)
    text = None
    for ch in (rgb.max(axis=2), rgb.min(axis=2)):
        for op in (cv2.MORPH_TOPHAT, cv2.MORPH_BLACKHAT):
            layer = _telop_layer(cv2.morphologyEx(ch, op, k), ch, rgb, rois, boxes)
            if layer is not None:
                text = layer if text is None else text | layer
    return text


def restore_telop(arr8, src8, boxes):
    """mosaic_face で隠した範囲のうち、テロップの画素を元のコマ src8 から戻す（文字をモザイクの上に載せ直す）。

    boxes はそのコマでモザイクを掛けた顔の枠すべて。文字の並びを見るので、顔の枠の上下に余白を足した横いっぱいの帯で探す。"""
    H, W = arr8.shape[:2]
    rois = []
    for b in boxes:
        x0 = max(0, int(math.floor(b["x"] - 0.25 * b["w"])))
        y0 = max(0, int(math.floor(b["y"] - 0.25 * b["h"])))
        x1 = min(W, int(math.ceil(b["x"] + 1.25 * b["w"])))
        y1 = min(H, int(math.ceil(b["y"] + 1.25 * b["h"])))
        if x1 - x0 >= 4 and y1 - y0 >= 4:
            rois.append((x0, y0, x1, y1))
    if not rois:
        return False
    sc = min(1.0, TELOP_SIDE / float(min(H, W)))
    pad = int(round(12 * TELOP_R / sc))
    by0 = max(0, min(q[1] for q in rois) - pad)
    by1 = min(H, max(q[3] for q in rois) + pad)
    band = src8[by0:by1]
    if sc < 1.0:
        band = cv2.resize(band, (max(2, int(round(W * sc))), max(2, int(round((by1 - by0) * sc)))),
                          interpolation=cv2.INTER_AREA)
    m = telop_mask(band,
                   [{"x": b["x"] * sc, "y": (b["y"] - by0) * sc, "w": b["w"] * sc, "h": b["h"] * sc} for b in boxes],
                   [(q[0] * sc, (q[1] - by0) * sc, q[2] * sc, (q[3] - by0) * sc) for q in rois])
    if m is None:
        return False
    # 文字＋境目の 1 画素を元の大きさに戻し、縁を少しぼかしてなじませる
    m = cv2.dilate(m, np.ones((3, 3), np.uint8)).astype(np.float32)
    if sc < 1.0:
        m = cv2.resize(m, (W, by1 - by0), interpolation=cv2.INTER_LINEAR)
    m = cv2.GaussianBlur(m, (0, 0), 0.6)
    done = False
    for x0, y0, x1, y1 in rois:
        mm = m[y0 - by0:y1 - by0, x0:x1, None]
        if not mm.any():
            continue
        arr8[y0:y1, x0:x1] = np.rint(
            arr8[y0:y1, x0:x1].astype(np.float32) * (1.0 - mm) + src8[y0:y1, x0:x1].astype(np.float32) * mm
        ).astype(np.uint8)
        done = True
    return done
