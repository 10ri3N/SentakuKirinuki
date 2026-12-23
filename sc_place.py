# -*- coding: utf-8 -*-
"""選択切り抜き: AviUtl2 の再生ウィンドウが、窓のどこにあるかを調べる

本体はプレビューの位置を教えてくれないので、効果 (sc_main.lua) に目印の板を一瞬だけ描かせ、窓の画から読み取り、そこから外側の枠を探す。"""
import ctypes as C, os, time
from ctypes import wintypes as W
import cv2
import numpy as np
u32, g32 = C.WinDLL("user32"), C.WinDLL("gdi32")
P = C.c_void_p
for f, r, a in ((u32.GetDC, P, [P]), (u32.ReleaseDC, C.c_int, [P, P]), (u32.PrintWindow, W.BOOL, [P, P, W.UINT]), (u32.GetClientRect, W.BOOL, [P, P]),
                (u32.GetWindowThreadProcessId, W.DWORD, [P, P]), (u32.SetThreadDpiAwarenessContext, P, [P]), (g32.CreateCompatibleDC, P, [P]), (g32.CreateCompatibleBitmap, P, [P, C.c_int, C.c_int]),
                (g32.SelectObject, P, [P, P]), (g32.DeleteObject, W.BOOL, [P]), (g32.DeleteDC, W.BOOL, [P]), (g32.GetDIBits, C.c_int, [P, P, W.UINT, W.UINT, P, P, W.UINT])):
    f.restype, f.argtypes = r, a
DICT = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_250)


def owner(hwnd):
    p = W.DWORD(); u32.GetWindowThreadProcessId(hwnd, C.byref(p)); return p.value


def capture(hwnd):
    """窓の中身。ほかの窓に隠れていても撮れる"""
    r = W.RECT(); u32.GetClientRect(hwnd, C.byref(r)); w, h = r.right, r.bottom
    if w < 8 or h < 8:
        return None
    dc = u32.GetDC(hwnd); m = g32.CreateCompatibleDC(dc); b = g32.CreateCompatibleBitmap(dc, w, h); old = g32.SelectObject(m, b)
    ok = u32.PrintWindow(hwnd, m, 3); g32.SelectObject(m, old)
    a = np.zeros((h, w, 4), np.uint8); bi = (C.c_int32 * 10)(40, w, -h, 1 | 32 << 16)
    ok = ok and g32.GetDIBits(m, b, 0, h, a.ctypes.data, bi, 0)
    g32.DeleteObject(b); g32.DeleteDC(m); u32.ReleaseDC(hwnd, dc)
    return a[..., :3] if ok else None


def grid(w, h, n):
    """目印の並べ方。1 つがほぼ正方形になる (列, 行)"""
    c = max(1, round((n * w / h) ** 0.5)); r = max(1, round(c * h / w))
    while c * r > 250:
        c, r = max(1, c - 1), max(1, round((c - 1) * h / w))
    return c, r


def board(path, w, h, n):
    c, r = grid(w, h, n); s = 80; a = np.full((r * s, c * s), 255, np.uint8)
    for k in range(c * r):
        y, x = k // c * s + 10, k % c * s + 10
        a[y:y + 60, x:x + 60] = cv2.aruco.generateImageMarker(DICT, k, 60)
    if not os.path.exists(path):
        ok, b = cv2.imencode(".png", a); b.tofile(path)


def find(gray, w, h, n):
    """戻り値: (オブジェクトの 0-1 の座標 → 窓の座標 の行列, 見えている範囲)"""
    c, r = grid(w, h, n)
    q = cv2.aruco.DetectorParameters(); q.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX; q.minMarkerPerimeterRate = 0.01
    pts, ids, _ = cv2.aruco.ArucoDetector(DICT, q).detectMarkers(gray)
    if ids is None:
        return None
    A, B = [], []
    for p, k in zip(pts, ids.ravel()):
        if k < c * r:
            x, y = k % c, k // c
            A += [[(x + a) / c, (y + b) / r] for a, b in ((.125, .125), (.875, .125), (.875, .875), (.125, .875))]; B += p[0].tolist()
    if len(A) < min(4, c * r) * 4:
        return None
    A, B = np.array(A, np.float64), np.array(B, np.float64)
    H, ok = cv2.findHomography(A, B, cv2.RANSAC, 2.0)
    if H is None or ok.mean() < 0.6:
        return None
    flat = cv2.estimateAffine2D(A[ok.ravel() > 0], B[ok.ravel() > 0], method=cv2.LMEDS)[0]      # 奥行きの無い置き方なら、ずれにくい式にする
    if flat is not None and np.abs(A @ flat[:, :2].T + flat[:, 2] - B)[ok.ravel() > 0].max() < 1.5:
        H = np.vstack([flat, [0, 0, 1]])
        if abs(H[0, 1]) + abs(H[1, 0]) < 1.5:
            H[0, 1] = H[1, 0] = 0
    # 見えている範囲: 目印の白黒と窓の画が合う所
    sh = gray.shape; s = 80
    ideal = np.full((r * s, c * s), 255, np.uint8)
    for k in range(c * r):
        ideal[k // c * s + 10:k // c * s + 70, k % c * s + 10:k % c * s + 70] = cv2.aruco.generateImageMarker(DICT, k, 60)
    M = H @ np.diag([1 / (c * s), 1 / (r * s), 1])
    T = np.array([[1, 0, .5], [0, 1, .5], [0, 0, 1.]]); M = np.linalg.inv(T) @ M @ T
    I = cv2.warpPerspective(ideal, M, sh[::-1], flags=cv2.INTER_AREA); on = cv2.warpPerspective(np.full_like(ideal, 255), M, sh[::-1]) > 127
    if not on.any():
        return None
    q = B[ok.ravel() > 0]; near = np.zeros(sh, bool)          # 白と黒の明るさは、目印が読めた範囲で決める
    near[max(0, int(q[:, 1].min())):int(q[:, 1].max()) + 1, max(0, int(q[:, 0].min())):int(q[:, 0].max()) + 1] = True
    b, w_ = near & on & (I < 20), near & on & (I > 235)
    if not b.any() or not w_.any():
        return None
    lo, hi = np.median(gray[b]), np.median(gray[w_])
    err = np.abs(gray.astype(np.float32) - (lo + (hi - lo) * I / 255.0)) < max(20, (hi - lo) * 0.3)
    kind = [on & (I < 20), on & (I > 235)]                    # 白い所と黒い所の両方が合う列・行だけを、見えているとみなす
    y0, y1, x0, x1 = 0, sh[0], 0, sh[1]
    for _ in range(3):
        for ax in (1, 0):
            ok = np.zeros(((y1 - y0), (x1 - x0))[1 - ax], bool); bad = ok.copy()
            for k in kind:
                k = k[y0:y1, x0:x1]; n = k.sum(ax); g = (k & err[y0:y1, x0:x1]).sum(ax); ok |= n > 0; bad |= (n > 3) & (g < 0.55 * n)
            v = np.where(ok & ~bad)[0]
            if not len(v):
                return None
            if ax:
                y0, y1 = y0 + v[0], y0 + v[-1] + 1
            else:
                x0, x1 = x0 + v[0], x0 + v[-1] + 1
    return H, [int(x0), int(y0), int(x1), int(y1)]


def pane(img, rect):
    """映像の見えている範囲から外へ探し、再生ウィンドウ全体 (映像・音量・シークバー・再生ボタン) の範囲を返す
    ウィンドウの境目は「1 画素の枠線」のすぐ外に「3〜14 画素の仕切り」が、端から端までまっすぐ続く"""
    a = img.astype(np.int16); h, w = a.shape[:2]; x0, y0, x1, y1 = rect

    def edge(v, start, end, step):           # v: 境目と平行な 1 列ごとの (色, 揃っているか)
        k = start
        while 0 <= k + 4 * step < end if step > 0 else k + 4 * step >= 0:
            c, ok = v; n = 1
            if ok[k] and np.abs(c[k] - c[k - step]).max() > 3:
                while 0 <= k + n * step < end and ok[k + n * step] and np.abs(c[k + n * step] - c[k + step]).max() <= 1:
                    n += 1
                if 4 <= n <= 15 and np.abs(c[k + step] - c[k]).max() > 8:
                    return k
            k += step
        return None

    def lines(b):                            # b: (列, 境目に沿った画素, 色)
        m = np.median(b, 1); return m, np.abs(b - m[:, None]).max(2).max(1) <= 2
    cx, cy = lines(a[y0:y1].transpose(1, 0, 2)), lines(a[:, x0:x1])
    l, r = edge(cx, min(x0, w - 1), w, -1), edge(cx, x1, w, 1); t, b = edge(cy, min(y0, h - 1), h, -1), edge(cy, y1, h, 1)
    return [0 if l is None else l + 1, 0 if t is None else t + 1, w if r is None else r, h if b is None else b]


def locate(hwnd, w, h, n, wait=0.9):
    """目印が映るのを待って読み取る"""
    u32.SetThreadDpiAwarenessContext(P(-4)); end = time.time() + wait; last = None
    while time.time() < end:
        g = capture(hwnd); r = None if g is None else find(cv2.cvtColor(g, cv2.COLOR_BGR2GRAY), w, h, n)
        if r and last and np.abs(r[0] - last[0]).max() < 0.5:      # 2 回続けて同じ所に見えたら決める
            return {"H": r[0].ravel().tolist(), "rect": pane(g, r[1]), "seen": r[1], "size": [g.shape[1], g.shape[0]]}
        last = r
        time.sleep(0.01)
    return None
