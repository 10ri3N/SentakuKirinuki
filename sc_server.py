# -*- coding: utf-8 -*-
"""選択切り抜き: AviUtl2 のパネル (SelectCutoutPanel.aux2) の中身を出し、切り抜き結果を作る常駐プログラム

パネルが起動し、画面 (sc_ui.html) を出す。cache/server.txt に、つなぎ先の番号を書く。
結果は work/<動画と番号>/<作業>/out_<版>/ に置き、list.txt の版を書き換える。描き直しはパネルが頼む。
AviUtl2 が終了するか、1 分使わないと自分で終わり、GPU のメモリを空ける。
"""
import argparse, ctypes, glob, json, os, re, shutil, socket, struct, sys, threading, time, traceback, uuid, zlib
from ctypes import wintypes as W
from concurrent.futures import ThreadPoolExecutor
import cv2
import numpy as np
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
import sc_ai, sc_find, sc_place
from sc_ai import HERE, TW, TH

CACHE, WORK = os.path.join(HERE, "cache"), os.path.join(HERE, "work")
IDLE = 60                       # 使わないままこの秒数たったら終わる
MAX_FRAMES = 12000              # 一度に扱うコマ数の上限
FRAMES_LIMIT = 10 << 30         # 作業用の画 (作り直せる) を消し始める容量
COLORS = [(64, 156, 255), (255, 170, 60), (90, 220, 140), (230, 90, 200), (240, 230, 80), (120, 220, 255)]
k32 = ctypes.WinDLL("kernel32")
k32.OpenProcess.restype = W.HANDLE
k32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
k32.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
k32.CloseHandle.argtypes = [W.HANDLE]


def write(path, data):
    """途中まで書かれたファイルを読まれないよう、別名で書いてから置き換える"""
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data.encode("utf-8") if isinstance(data, str) else data)
    for _ in range(50):
        try:
            return os.replace(tmp, path)
        except PermissionError:      # 相手が読んでいる最中
            time.sleep(0.01)
    os.replace(tmp, path)


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def alive(pid):
    h = k32.OpenProcess(0x100000, False, pid)
    if not h:
        return False
    r = k32.WaitForSingleObject(h, 0)
    k32.CloseHandle(h)
    return r == 0x102


def log(*a):
    s = time.strftime("%m-%d %H:%M:%S ") + " ".join(map(str, a))
    if sys.stdout:
        print(s, flush=True)
    try:
        with open(os.path.join(CACHE, "engine.log"), "a", encoding="utf-8") as f:
            f.write(s + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- 作業データ
def imread(path, flag):
    try:
        return cv2.imdecode(np.fromfile(path, np.uint8), flag)
    except (OSError, cv2.error):
        return None


def imwrite(path, a, *opt):
    ok, b = cv2.imencode(os.path.splitext(path)[1], a, list(opt))
    write(path, b.tobytes())


def png(path, a):
    imwrite(path, a, cv2.IMWRITE_PNG_COMPRESSION, 1)


class Project:
    """1 本の動画の 1 区間の作業 (コマの画・指定・マスク)"""
    lock = threading.RLock()

    def __init__(self, root):
        self.root, self.id = root, os.path.basename(root)
        t = read(os.path.join(root, "meta.json"))
        self.meta = json.loads(t) if t else {}
        self.thumbs = None

    def save(self):
        write(os.path.join(self.root, "meta.json"), json.dumps(self.meta, ensure_ascii=False))

    @property
    def n(self):
        return len(self.meta["ticks"])

    def frame_path(self, i):
        return os.path.join(self.root, "frames", "%06d.jpg" % i)

    def rgb(self, i):
        a = imread(self.frame_path(i), cv2.IMREAD_COLOR)
        if a is None:
            raise RuntimeError("作業用の画がありません。オブジェクトを選び直してください")
        return a[..., ::-1].copy()

    __getitem__ = rgb

    def mask_path(self, o, i):
        return os.path.join(self.root, "obj%d" % o, "%06d.png" % i)

    def key_path(self, o, i, k=None):
        return os.path.join(self.root, "key%d" % o, "%06d%s.png" % (i, "" if k is None else "_c%d" % k))

    def objs(self):
        return {int(k): v for k, v in self.meta["objects"].items()}

    # --- 取り込み
    def covers(self, r):
        old = self.meta.get("ticks") or []
        if not old or not os.path.exists(self.frame_path(0)) or not os.path.exists(self.frame_path(len(old) - 1)):
            return False
        step = 1 / self.meta["fps"]
        end = self.meta.get("end")         # 素材の終わりまで読んである
        return bool(r["raw"]) or old[0] <= r["t0"] + step * 1.5 and (old[-1] >= r["t1"] - step * 2.5 or end is not None and r["t1"] <= end)

    def load(self, r, prog):
        """依頼の範囲のコマを取り出す。すでにある範囲より広ければ取り直し、これまでの指定をずらして引き継ぐ"""
        m = self.meta
        old = m.get("ticks") or []
        if self.covers(r):
            return
        if r["raw"]:
            t0 = t1 = 0
        else:
            t0, t1 = r["t0"], r["t1"]
            if old:
                t0, t1 = min(t0, old[0]), max(t1, old[-1])
        tmp = os.path.join(self.root, "frames_new")
        shutil.rmtree(tmp, ignore_errors=True); os.makedirs(tmp)
        th = []
        if r["raw"]:
            a = np.fromfile(r["file"], np.uint8).reshape(r["h"], r["w"], 4)
            al = a[..., 3:].astype(np.float32) / 255
            a = (a[..., :3] * al + 128 * (1 - al)).astype(np.uint8)       # 透明な所は灰色にして見せる
            k = min(1, 3840 / max(a.shape[:2]))
            if k < 1:
                a = cv2.resize(a, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
            imwrite(os.path.join(tmp, "000000.jpg"), a[..., ::-1], cv2.IMWRITE_JPEG_QUALITY, 97)
            ticks, fps, size = [0.0], 30.0, a.shape[:2]; th.append(sc_ai.thumb(a))
        else:
            v = sc_ai.Video(r["file"], t0, t1, (r["w"], r["h"]))
            try:
                fps = float(v.s.average_rate or v.s.base_rate or 30)
                total = max(1, (t1 - t0) * fps)
                if total > MAX_FRAMES:
                    raise RuntimeError("オブジェクトが長すぎます (約 %d 分)。切り抜きたい辺りだけに分割してから選んでください" % round((t1 - t0) / 60))
                size = [None]
                with ThreadPoolExecutor(6) as pool:
                    jobs = []

                    def each(f):
                        a = v.rgb(f, sc_ai.MAXDIM)
                        size[0] = a.shape[:2]
                        th.append(sc_ai.thumb(a))
                        jobs.append(pool.submit(imwrite, os.path.join(tmp, "%06d.jpg" % (len(th) - 1)), a[..., ::-1], cv2.IMWRITE_JPEG_QUALITY, 95))
                        while len(jobs) > 24:
                            jobs.pop(0).result()
                        prog(min(0.99, len(th) / total), "動画を読み込み中")
                    v.scan(each)
                    for j in jobs:
                        j.result()
                size = size[0]
                ticks = [v.time(i) for i in range(len(v.ticks))]
            finally:
                v.close()
        off = min(range(len(ticks)), key=lambda i: abs(ticks[i] - old[0])) if old else 0
        n = len(ticks)
        with self.lock:
            if old:
                self.shift(off, len(old), n)
            else:
                m.update(objects={}, drop={"colors": [], "tol": 20}, clean=True, ver=0)
            m.update(file=r["file"], name="画像" if r["raw"] else os.path.basename(r["file"]), raw=r["raw"], fps=fps, ticks=ticks, end=t1, height=size[0], width=size[1])
            shutil.rmtree(os.path.join(self.root, "frames"), ignore_errors=True)
            os.replace(tmp, os.path.join(self.root, "frames"))
            np.save(os.path.join(self.root, "thumbs.npy"), np.stack(th))
            self.thumbs = None
            self.save()
            if old and m["ver"]:
                self.listing()

    def shift(self, off, n0, n):
        for o, v in self.meta["objects"].items():
            v["segs"] = [[0, n - 1]] if v["segs"] == [[0, n0 - 1]] else [[a + off, b + off] for a, b in v["segs"]]
            v["keys"] = {str(int(f) + off): k for f, k in v["keys"].items()}
            for d in ("obj", "key"):
                p = os.path.join(self.root, d + o)
                if off and os.path.isdir(p):
                    for f in sorted(os.listdir(p), reverse=off > 0):
                        os.replace(os.path.join(p, f), os.path.join(p, "%06d%s" % (int(f[:6]) + off, f[6:])))

    def th(self):
        if self.thumbs is None:
            self.thumbs = np.load(os.path.join(self.root, "thumbs.npy"))
        return self.thumbs

    # --- 指定
    def add_object(self):
        o = max(self.objs(), default=0) + 1
        self.meta["objects"][str(o)] = {"keys": {}, "segs": [[0, self.n - 1]], "tracked": False}
        for d in ("obj", "key"):
            shutil.rmtree(os.path.join(self.root, "%s%d" % (d, o)), ignore_errors=True)
            os.makedirs(os.path.join(self.root, "%s%d" % (d, o)))
        self.save()
        return o

    def del_object(self, o):
        self.meta["objects"].pop(str(o), None); self.save()
        for d in ("obj", "key"):
            shutil.rmtree(os.path.join(self.root, "%s%d" % (d, o)), ignore_errors=True)

    def key(self, o, f, make=False):
        k = self.meta["objects"][str(o)]["keys"]
        if make:
            return k.setdefault(str(f), {"pts": [], "box": None, "choice": None, "strokes": []})
        return k.get(str(f))

    def ncands(self, o, f):
        return sum(os.path.exists(self.key_path(o, f, k)) for k in range(3))

    def clear_key(self, o, f):
        self.meta["objects"][str(o)]["keys"].pop(str(f), None)
        for p in glob.glob(os.path.join(glob.escape(os.path.join(self.root, "key%d" % o)), "%06d*.png" % f)):
            os.remove(p)
        if not self.meta["objects"][str(o)]["tracked"] and os.path.exists(self.mask_path(o, f)):
            os.remove(self.mask_path(o, f))
        self.save()

    def set_prompt(self, o, f, pts, box):
        k = self.key(o, f, True)
        k.update(pts=pts, box=box, choice=None, roto=[], hist=[])
        for i in range(3):
            if os.path.exists(self.key_path(o, f, i)):
                os.remove(self.key_path(o, f, i))
        if pts or box:
            with AI.lock:
                v = [(self.wear(f, m), q) for m, q in AI.get().candidates(self.rgb(f), pts, box)]
            for i, (m, _) in enumerate(v):
                png(self.key_path(o, f, i), m)
            k["choice"] = max(range(len(v)), key=lambda i: v[i][1])
        elif not k["strokes"]:
            return self.clear_key(o, f)
        self.fix(o, f)

    def fix(self, o, f):
        """選んだ候補とブラシから、このコマの確定マスクを作る"""
        k = self.key(o, f)
        m = imread(self.key_path(o, f, k["choice"]), 0) if k["choice"] is not None else None
        if m is None:
            m = np.zeros((self.meta["height"], self.meta["width"]), np.uint8)
        for s in k["strokes"]:
            p, c = np.array(s["pts"], np.int32).reshape(-1, 1, 2), 255 if s["mode"] == "add" else 0
            if len(p) > 1:
                cv2.polylines(m, [p], False, c, max(1, s["size"]), cv2.LINE_AA)
            for x, y in (s["pts"][0], s["pts"][-1]):
                cv2.circle(m, (x, y), max(1, s["size"] // 2), c, -1, cv2.LINE_AA)
        png(self.key_path(o, f), m)
        png(self.mask_path(o, f), m)
        self.save()

    def stroke(self, o, f, s):
        k = self.key(o, f, True)
        if k["choice"] is None and not k["strokes"] and os.path.exists(self.mask_path(o, f)):
            shutil.copyfile(self.mask_path(o, f), self.key_path(o, f, 0))     # 追跡結果を直すときは、今の形を土台にする
            k["choice"] = 0
        k["strokes"].append(s)
        self.fix(o, f)

    def roto(self, o, f, s):
        """なぞって選ぶ・外す。1 本ごとに前の形を控えておき、戻せるようにする"""
        AI.get()
        now = self.now(o, f)
        if now is None and s["mode"] != "add":
            return
        with AI.lock:
            m = AI.get().brush(self.rgb(f), now, [x for x in (self.key(o, f) or {}).get("roto", []) if x] + [s])
            if now is None:
                m = self.wear(f, m)
        self.put(o, f, now, m, s)

    # --- 見つけた物から選ぶ
    def things(self, f):
        """このコマで見つけた物の一覧と、画の特徴"""
        with AI.lock:
            for k, t in enumerate(FOUND):
                if t["at"] == (self.id, f, self.meta["ticks"][f]):
                    FOUND.append(FOUND.pop(k)); return t
            ai = AI.get(); rgb = self.rgb(f)
            t = {"at": (self.id, f, self.meta["ticks"][f]), "e": ai.embed(rgb), "list": sc_find.find(ai, AI.finder, rgb) if AI.finder else [], "guess": None}
            FOUND.append(t); del FOUND[:-8]
            return t

    def shape(self, rgb, g):
        """見つけた物の仕上げの形。人物は、体と持ち物を別々に細かくしてから合わせる"""
        ai = AI.get()
        if "body" not in g:
            return ai.fine(rgb, g["mask"])
        m = ai.fine(rgb, g["body"])
        return self.dress(rgb, m, g)

    def dress(self, rgb, m, g):
        """人物のマスクに持ち物を足す"""
        if not self.meta.get("wear", True):
            return m
        for p in g["parts"]:
            m = np.maximum(m, AI.get().fine(rgb, p["mask"]))
        gap = sc_find.join(m > 127, g["parts"]) & (m <= 127) & g["mask"]
        return np.where(gap, 255, m).astype(np.uint8)

    def wear(self, f, m):
        """選んだ形が人物なら、身に着けている物も含める"""
        if not self.meta.get("wear", True) or not AI.finder:
            return m
        on = m > 127
        for g in self.things(f)["list"]:
            if g.get("parts"):
                both = np.count_nonzero(on & g["mask"])
                if both > 0.55 * g["area"] and both > 0.7 * np.count_nonzero(on):
                    return self.dress(self.rgb(f), m, g)
        return m

    def pick(self, o, f, d):
        """見つけた物を選ぶ・外す。もう一度選ぶと外れる"""
        with AI.lock:
            t = self.things(f); rgb = self.rgb(f)
            if d.get("k") is not None:
                g = t["list"][int(d["k"])]
            else:
                g = {"mask": self.guess(f, float(d["x"]), float(d["y"]))}
            if not g["mask"].any():
                return
            m = self.shape(rgb, g)
        now = self.now(o, f); on = m > 127
        how = d.get("mode", "toggle")
        if how == "toggle":
            how = "erase" if now is not None and np.count_nonzero(on & (now > 127)) > 0.8 * np.count_nonzero(on) else "add"
        if how == "add":
            out = m if now is None else np.maximum(m, now)
        elif now is None:
            return
        else:
            out = np.minimum(now, 255 - cv2.dilate(m, None, iterations=2))
        self.put(o, f, now, out, None)

    def guess(self, f, x, y):
        t = self.things(f); w, h = self.meta["width"], self.meta["height"]
        if not t["guess"] or t["guess"][0] != (int(x), int(y)):
            with AI.lock:
                t["guess"] = ((int(x), int(y)), AI.get().by_point(t["e"], x, y, w, h))
        return t["guess"][1]

    def now(self, o, f):
        """このコマの今の形 (指定か、追跡の結果)"""
        m = imread(self.key_path(o, f), 0) if self.key(o, f) else None
        if m is None and os.path.exists(self.mask_path(o, f)):
            m = imread(self.mask_path(o, f), 0)
        return m

    def put(self, o, f, now, m, s):
        """新しい形にする。前の形を控えておき、戻せるようにする"""
        k = self.key(o, f, True); h = k.setdefault("hist", [])
        if now is not None:
            png(self.hist_path(o, f, len(h)), now)
        h.append(now is not None)
        k.update(pts=[], box=None, choice=0, strokes=[], roto=k.get("roto", []) + [s])
        for i in (1, 2):
            if os.path.exists(self.key_path(o, f, i)):
                os.remove(self.key_path(o, f, i))
        png(self.key_path(o, f, 0), m)
        self.fix(o, f)

    def hist_path(self, o, f, n):
        return os.path.join(self.root, "key%d" % o, "%06d_h%d.png" % (f, n))

    def undo(self, o, f):
        k = self.key(o, f)
        if k and not k["strokes"] and k.get("hist"):
            had = k["hist"].pop(); q = self.hist_path(o, f, len(k["hist"])); k["roto"] = k["roto"][:-1]
            if not had:
                if self.meta["objects"][str(o)]["tracked"] and os.path.exists(self.mask_path(o, f)):
                    os.remove(self.mask_path(o, f))
                return self.clear_key(o, f)
            os.replace(q, self.key_path(o, f, 0))
            return self.fix(o, f)
        if k and k["strokes"]:
            k["strokes"].pop()
            if k["strokes"] or k["choice"] is not None:
                self.fix(o, f)
            else:
                self.clear_key(o, f)

    # --- 切り抜く区間
    def edit_segs(self, o, how, f, segs=None):
        v = self.meta["objects"][str(o)]; s = [list(x) for x in v["segs"]]; n = self.n
        at = next((x for x in s if x[0] <= f <= x[1]), None)
        if how == "in":                    # ここから: 区間の中なら始まりを詰め、外なら新しい区間を始める
            if at:
                at[0] = f
            else:
                s.append([f, min([a for a, _ in s if a > f], default=n) - 1])
        elif how == "out":
            if at:
                at[1] = f
            else:
                s.append([max([b for _, b in s if b < f], default=-1) + 1, f])
        elif how == "del":
            s = [x for x in s if x is not at]
        elif how == "all":
            s = [[0, n - 1]]
        elif how == "set":
            s = [[max(0, min(n - 1, int(a))), max(0, min(n - 1, int(b)))] for a, b in segs]
        out = []
        for a, b in sorted(x for x in s if x[0] <= x[1]):
            if out and a <= out[-1][1]:
                out[-1][1] = max(out[-1][1], b)
            else:
                out.append([a, b])
        v["segs"] = out
        self.save()

    def missing(self, o):
        """区間の中で、まだ追跡していないコマの数"""
        v = self.meta["objects"][str(o)]
        try:
            have = {int(f[:6]) for f in os.listdir(os.path.join(self.root, "obj%d" % o)) if f.endswith(".png")}
        except OSError:
            have = set()
        return sum(1 for a, b in v["segs"] for i in range(a, b + 1) if i not in have)

    def object_mask(self, o, i):
        if any(a <= i <= b for a, b in self.meta["objects"][str(o)]["segs"]):
            return imread(self.mask_path(o, i), 0) if os.path.exists(self.mask_path(o, i)) else None

    def alpha(self, i, rgb=None):
        """全部の対象を重ね、ゴミと背景の色を消した仕上がり。何も無ければ None"""
        m = None
        for o in self.objs():
            a = self.object_mask(o, i)
            if a is not None:
                m = a if m is None else np.maximum(m, a)
        if m is None or not m.any():
            return None
        if self.meta.get("clean", True):
            m = sc_ai.clean(m)
        if self.meta["drop"]["colors"]:
            m = drop_colors(self.rgb(i) if rgb is None else rgb, m, self.meta["drop"])
            if self.meta.get("clean", True):
                m = sc_ai.clean(m)
        return m

    def reset(self):
        """選んだ内容と反映した結果を全部消し、元の映像に戻す。版の番号は、前の結果と取り違えないよう続きから使う"""
        for o in list(self.objs()):
            self.del_object(o)
        self.meta["off"] = True; self.save(); self.listing()
        for p in glob.glob(os.path.join(self.root, "out_*")):
            shutil.rmtree(p, ignore_errors=True)

    # --- 追跡と反映
    def track(self, prog, stop, fine):
        with self.lock:
            v = {o: x for o, x in self.objs().items() if x["keys"] and x["segs"]}
        if not v:
            raise RuntimeError("先に切り抜きたいものを囲んでください。")
        cuts = sc_ai.find_cuts(self.th())
        total, done = sum(b - a + 1 for x in v.values() for a, b in x["segs"]), [0]
        for k, (o, x) in enumerate(v.items()):
            keys = {int(f): imread(self.key_path(o, int(f)), 0) for f in x["keys"]}
            keys = {f: m for f, m in keys.items() if m is not None and (m > 127).any()}
            if (self.meta.get("algo") or 0) < 4:   # 前の版で選んだコマは、画面の端の数行の形が正しくないので、そこだけ作り直す
                for f, m in keys.items():
                    with AI.lock:
                        keys[f] = AI.get().reborder(self.rgb(f), m)
                    png(self.key_path(o, f), keys[f])
            wrote = self.seen = set()
            with ThreadPoolExecutor(6) as pool:
                jobs = []

                def each(i, m):
                    if stop.is_set():
                        raise InterruptedError
                    wrote.add(i)
                    jobs.append(pool.submit(png, self.mask_path(o, i), m))
                    while len(jobs) > 24:
                        jobs.pop(0).result()
                    done[0] += 1
                    prog((0.75 * done[0] + 0.22 * (done[0] - len(wrote))) / total, "対象 %d を追跡中" % (k + 1))
                with AI.lock:
                    AI.get().track(self, x["segs"], keys, cuts, fine, each)
                for j in jobs:
                    j.result()
                jobs.clear()
                if not self.meta["raw"]:   # 端のちらつきを抑える
                    runs, step = [], [0]
                    for a, b in x["segs"]:
                        c = [a] + [i for i in sorted(cuts) if a < i <= b] + [b + 1]
                        runs += [(p, q - 1) for p, q in zip(c, c[1:])]

                    def save(i, m):
                        jobs.append(pool.submit(png, self.mask_path(o, i), m))
                        while len(jobs) > 24:
                            jobs.pop(0).result()

                    def tick():
                        if stop.is_set():
                            raise InterruptedError
                        step[0] += 1
                        prog(0.75 * done[0] / total + 0.22 * (done[0] - len(wrote) + step[0]) / total, "端をなめらかにしています")
                    with AI.lock:
                        AI.get().steady(self, runs, lambda i: imread(self.mask_path(o, i), 0), save, keys, tick)
                    for j in jobs:
                        j.result()
            d = os.path.join(self.root, "obj%d" % o)
            for f in os.listdir(d):        # 区間の外に残った前の結果は消す
                if int(f[:6]) not in wrote:
                    os.remove(os.path.join(d, f))
            self.meta["objects"][str(o)]["tracked"] = True; self.meta["algo"] = ALGO
            self.save()

    def bake(self, prog, stop):
        """仕上がりを書き出し、AviUtl2 に反映する"""
        ver = self.meta["ver"] + 1
        d = os.path.join(self.root, "out_%d" % ver)
        shutil.rmtree(d, ignore_errors=True); os.makedirs(d)
        need = sorted({i for x in self.objs().values() for a, b in x["segs"] for i in range(a, b + 1)})

        def one(i):
            if stop.is_set():
                raise InterruptedError
            m = self.alpha(i)
            if m is not None:
                png(os.path.join(d, "%06d.png" % i), m)
        with ThreadPoolExecutor(8) as pool:
            for k, _ in enumerate(pool.map(one, need)):
                prog(0.97 + 0.03 * k / max(1, len(need)), "AviUtl2 に反映中")
        n = self.n
        write(os.path.join(d, "index.bin"), b"SCI1" + struct.pack("<4i", n, TW, TH, 0) + np.array(self.meta["ticks"], "<f8").tobytes() + self.th().tobytes())
        self.meta["ver"] = ver; self.meta["off"] = False; self.save(); self.listing()
        for p in glob.glob(os.path.join(self.root, "out_*")):
            if int(p.rsplit("_", 1)[1]) < ver - 1:
                shutil.rmtree(p, ignore_errors=True)

    def listing(self):
        """sc_main.lua が読む一覧: 作業の番号, 始まり, 終わり, 版"""
        out = []
        for m in glob.glob(os.path.join(os.path.dirname(self.root), "*", "meta.json")):
            p = Project(os.path.dirname(m))
            if p.meta.get("ver") and not p.meta.get("off"):
                out.append("%s %.6f %.6f %d" % (p.id, p.meta["ticks"][0], p.meta["ticks"][-1], p.meta["ver"]))
        write(os.path.join(os.path.dirname(self.root), "list.txt"), "\n".join(out) + "\n")


def drop_colors(rgb, a, drop):
    """輪郭の近くに残った「指定した背景の色」を消す (髪のすき間から見える背景など)"""
    if not a.any():
        return a
    ys, xs = np.where(a > 0)
    r = max(12, int(np.hypot(np.ptp(xs), np.ptp(ys)) * 0.03))
    band = (a > 0) & ~(cv2.erode((a > 127).astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1,) * 2)) > 0)
    if not band.any():
        return a
    q = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB).astype(np.float32)[band]
    c = cv2.cvtColor(np.array([drop["colors"]], np.uint8), cv2.COLOR_RGB2LAB).astype(np.float32)[0]
    d = np.sqrt(((q[:, None] - c[None]) ** 2).sum(-1)).min(1)
    a = a.copy()
    a[band] = (a[band] * np.clip((d - drop["tol"]) / 4 + 0.5, 0, 1)).astype(np.uint8)
    return a


def find_project(r):
    """依頼の範囲と重なる作業。無ければ新しく作る"""
    base = os.path.join(WORK, r["key"])
    best, most = None, 0
    for m in glob.glob(os.path.join(base, "*", "meta.json")):
        t = Project(os.path.dirname(m)).meta["ticks"]
        k = 1 if r["raw"] else min(t[-1], r["t1"]) - max(t[0], r["t0"])
        if k > most:
            best, most = os.path.dirname(m), k
    if not best:
        best = os.path.join(base, uuid.uuid4().hex[:12])
        os.makedirs(best)
    return Project(best)


# ---------------------------------------------------------------- 状態
class AI:
    lock, inst, error, finder = threading.RLock(), None, None, None

    @classmethod
    def get(cls):
        if cls.error:
            raise HTTPException(503, "AI を使えません: " + cls.error)
        if not cls.inst:
            raise HTTPException(503, "AI を準備中です。少し待ってからもう一度お試しください。")
        return cls.inst

    @classmethod
    def load(cls):
        try:
            t = time.time(); m = sc_ai.Model()
            if sc_find.Finder.exists():
                try:
                    cls.finder = sc_find.Finder(m.dev)
                except Exception:          # 無くても、なぞる・指した所を選ぶことはできる
                    log(traceback.format_exc())
            cls.inst = m
            log("準備完了 %.1f 秒" % (time.time() - t), cls.inst.dev)
        except Exception as e:
            log(traceback.format_exc()); cls.error = str(e)[:200]


class Job:
    def __init__(self):
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.state = {"kind": None, "running": False, "progress": 0, "label": "", "error": None, "project": None}

    def start(self, kind, project, fn):
        with self.lock:
            if self.state["running"]:
                raise HTTPException(409, "ほかの処理が実行中です。")
            self.stop.clear()
            st = self.state = {"kind": kind, "running": True, "progress": 0, "label": "準備中", "error": None, "project": project}

        def prog(f, label):
            if self.stop.is_set():
                raise InterruptedError
            st["progress"], st["label"] = float(f), label

        def run():
            t = time.time()
            try:
                fn(prog, self.stop)
                log(kind, project, "%.1f 秒" % (time.time() - t))
            except InterruptedError:
                st["error"] = "中止しました。"
            except Exception as e:
                log(traceback.format_exc())
                s = getattr(e, "detail", None) or str(e) or type(e).__name__
                st["error"] = "GPU のメモリが足りません。ほかのソフトを閉じてからお試しください。" if "out of memory" in s.lower() else s[:300]
            st["running"] = False
        threading.Thread(target=run, daemon=True).start()


JOB = Job()
STATE = {"port": 0, "last": time.time(), "pids": set()}
PROJECTS = {}
FOUND = []                      # 見つけた物 (最近の 8 コマ)


# ---------------------------------------------------------------- 画面とのやり取り
app = FastAPI()
NOSTORE = {"Cache-Control": "no-store"}


@app.middleware("http")
async def guard(req: Request, call):
    # ほかの Web ページからは使えないようにする
    if req.headers.get("host") != "127.0.0.1:%d" % STATE["port"] or req.headers.get("sec-fetch-site", "none") not in ("none", "same-origin"):
        return JSONResponse({"detail": "forbidden"}, 403)
    STATE["last"] = time.time()
    return await call(req)


def proj(i):
    if i not in PROJECTS or not PROJECTS[i].meta:
        raise HTTPException(404, "作業が見つかりません。オブジェクトを選び直してください。")
    return PROJECTS[i]


def editable():
    if JOB.state["running"]:
        raise HTTPException(409, "処理が終わるまで変更できません。")


ALGO = 5                        # 追跡の作り方の版。古い版の結果は、開いたときに追い直す


def runs(v):
    """番号の集まり → [[始まり, 終わり]]"""
    out = []
    for i in sorted(v):
        if out and i == out[-1][1] + 1:
            out[-1][1] = i
        else:
            out.append([i, i])
    return out


def summary(p):
    m = p.meta
    return {"id": p.id, "name": m["name"], "width": m["width"], "height": m["height"], "fps": m["fps"], "frames": p.n, "t0": m["ticks"][0],
            "drop": m["drop"], "clean": m.get("clean", True), "wear": m.get("wear", True), "ver": m["ver"], "off": m.get("off", False), "old": m.get("algo") != ALGO and any(x["tracked"] for x in p.objs().values()),
            "objects": [{"id": o, "color": "#%02x%02x%02x" % COLORS[k % len(COLORS)], "segs": x["segs"], "tracked": x["tracked"], "missing": p.missing(o),
                         "keys": sorted(map(int, x["keys"])),
                         "prompts": {f: {"pts": v["pts"], "box": v["box"], "choice": v["choice"], "nstrokes": len(v["strokes"]) + len(v.get("hist", [])), "ncands": p.ncands(o, int(f))}
                                     for f, v in x["keys"].items()}} for k, (o, x) in enumerate(p.objs().items())]}


def image(a, kind=".webp"):
    ok, b = cv2.imencode(kind, a, [cv2.IMWRITE_WEBP_QUALITY, 92] if kind == ".webp" else [cv2.IMWRITE_PNG_COMPRESSION, 1])
    return Response(b.tobytes(), media_type="image/" + kind[1:], headers=NOSTORE)


@app.get("/")
def index():
    return HTMLResponse(read(os.path.join(HERE, "sc_ui.html")), headers=NOSTORE)


@app.get("/api/status")
def status():
    return {"model": {"ready": bool(AI.inst), "error": AI.error}, "job": {**JOB.state, "seen": runs(list(getattr(PROJECTS.get(JOB.state["project"]), "seen", ()))) if JOB.state["kind"] == "track" else []}}


@app.post("/api/job/cancel")
def cancel():
    JOB.stop.set()


@app.post("/api/open")
def open_project(r: dict):
    """選ばれたオブジェクトの作業を開く。読み込みが要るときは busy を返す"""
    if alive(int(r["pid"])):
        STATE["pids"].add(int(r["pid"]))
    if r.get("raw"):                       # 動画以外は、効果 (sc_main.lua) が今の画を書き出している
        if not re.fullmatch(r"[0-9]+_[0-9A-Za-z_-]+", r["eff"]):
            raise HTTPException(400)
        r = parse(read(os.path.join(CACHE, "eff", r["eff"] + ".txt")))
        if not r or not os.path.exists(r["file"]):
            raise HTTPException(425, "オブジェクトの画を待っています。")
    elif not re.fullmatch(r"[0-9a-z_]+", r["key"]) or not os.path.exists(r["file"]):
        raise HTTPException(404, "素材の動画が見つかりません。")
    if JOB.state["running"]:               # 切り抜いている最中の作業は、そのまま開ける
        q = PROJECTS.get(JOB.state["project"])
        if JOB.state["kind"] != "open" and q and q.meta and os.path.basename(os.path.dirname(q.root)) == r["key"] and q.covers(r):
            return {"id": q.id, "busy": False}
        raise HTTPException(409, "ほかの処理が終わるのを待っています。")
    p = find_project(r)
    p = PROJECTS.setdefault(p.id, p)
    if p.covers(r):
        return {"id": p.id, "busy": False}

    def run(prog, stop):
        try:
            p.load(r, prog)
        except Exception:
            if not p.meta:
                shutil.rmtree(p.root, ignore_errors=True); PROJECTS.pop(p.id, None)
            raise
    JOB.start("open", p.id, run)
    return {"id": p.id, "busy": True}


@app.get("/api/project/{i}")
def get(i: str):
    return {**summary(proj(i)), "ticks": proj(i).meta["ticks"]}


@app.get("/api/project/{i}/frame/{f}")
def frame(i: str, f: int, v: str = ""):
    q = proj(i).frame_path(f)
    if not os.path.exists(q):
        raise HTTPException(404)
    return FileResponse(q, media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})


@app.get("/api/project/{i}/overlay/{f}")
def overlay(i: str, f: int):
    p = proj(i); out = None
    for k, o in enumerate(p.objs()):
        m = p.object_mask(o, f)
        if m is None:
            continue
        m = (m > 127).astype(np.uint8)
        if out is None:
            out = np.zeros((*m.shape, 4), np.uint8)
        r, g, b = COLORS[k % len(COLORS)]
        out[m > 0] = (b, g, r, 110)
        cv2.drawContours(out, cv2.findContours(m, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)[0], -1, (b, g, r, 255), max(1, m.shape[1] // 640))
    return Response(status_code=204) if out is None else image(out, ".png")


@app.get("/api/project/{i}/cut/{f}")
def cutout(i: str, f: int, w: int = 0):
    p = proj(i); rgb = p.rgb(f); a = p.alpha(f, rgb)
    a = np.dstack([rgb[..., ::-1], np.zeros(rgb.shape[:2], np.uint8) if a is None else a])
    if 0 < w < a.shape[1]:
        a = cv2.resize(a, (w, round(a.shape[0] * w / a.shape[1])), interpolation=cv2.INTER_AREA)
    return image(a)


def outline(m):
    """輪郭を [[x, y, x, y, ...], ...] で"""
    c = cv2.findContours(m.astype(np.uint8), cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)[0]
    e = max(m.shape) / 1600
    return [cv2.approxPolyDP(x, e, True).ravel().tolist() for x in c if cv2.contourArea(x) > 12 * e]


@app.get("/api/project/{i}/things/{f}")
def things(i: str, f: int):
    p = proj(i); AI.get(); wear = p.meta.get("wear", True); out = []
    for k, g in enumerate(p.things(f)["list"]):
        parts = g.get("names", []) if wear else []
        m = g["mask"] if wear or "body" not in g else g["body"]
        out.append({"k": k, "name": g["name"], "parts": parts, "area": int(m.sum()), "box": [round(v) for v in g["box"]], "poly": outline(m)})
    return JSONResponse({"list": out, "finder": bool(AI.finder)}, headers=NOSTORE)


@app.get("/api/project/{i}/guess/{f}")
def guess(i: str, f: int, x: float, y: float):
    p = proj(i); AI.get()
    return JSONResponse({"poly": outline(p.guess(f, x, y))}, headers=NOSTORE)


@app.post("/api/board")
def board(d: dict):
    """プレビューの位置合わせに使う目印の板"""
    w, h, n = int(d["w"]), int(d["h"]), max(4, min(120, int(d["n"])))
    c, r = sc_place.grid(w, h, n); path = os.path.join(CACHE, "board_%dx%d.png" % (c, r)); sc_place.board(path, w, h, n)
    return {"path": path}


@app.post("/api/locate")
def locate(d: dict):
    h = int(d["hwnd"])
    if sc_place.owner(h) not in STATE["pids"]:
        raise HTTPException(400)
    return sc_place.locate(h, int(d["w"]), int(d["h"]), max(4, min(120, int(d["n"])))) or {"H": None}


@app.get("/view")
def view():
    return HTMLResponse(read(os.path.join(HERE, "sc_view.html")), headers=NOSTORE)


@app.get("/api/project/{i}/cand/{o}/{f}/{k}")
def cand(i: str, o: int, f: int, k: int):
    """候補の小さな見本。見比べやすいよう、全候補が収まる同じ範囲を切り出す"""
    p = proj(i); m = [imread(p.key_path(o, f, j), 0) for j in range(3) if os.path.exists(p.key_path(o, f, j))]
    if k >= len(m):
        raise HTTPException(404)
    bgr = p.rgb(f)[..., ::-1]; on = m[k] > 127
    a = (bgr * 0.25 + 10).astype(np.uint8); a[on] = bgr[on]
    cv2.drawContours(a, cv2.findContours(on.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0], -1, (255, 162, 90), max(2, a.shape[1] // 400))
    ys, xs = np.where(np.max(m, 0) > 127)
    if len(ys):
        a = a[max(0, ys.min() - 20):ys.max() + 20, max(0, xs.min() - 20):xs.max() + 20]
    s = 240 / max(a.shape[:2])
    return image(cv2.resize(a, (max(1, int(a.shape[1] * s)), max(1, int(a.shape[0] * s))), interpolation=cv2.INTER_AREA))


@app.post("/api/project/{i}/edit")
def edit(i: str, d: dict):
    """指定の変更。戻り値は新しい状態"""
    p = proj(i); editable()
    with p.lock:
        how, o, f, out = d["do"], d.get("obj"), int(d.get("frame", 0)), {}
        f = max(0, min(p.n - 1, f))
        if how == "object":
            out["obj"] = p.add_object()
        elif how == "remove":
            p.del_object(o)
        elif how == "prompt":
            AI.get()
            p.set_prompt(o, f, [[float(x), float(y), int(l)] for x, y, l in d["pts"]], d["box"] and [float(v) for v in d["box"]])
        elif how == "choose":
            p.key(o, f)["choice"] = int(d["k"]); p.fix(o, f)
        elif how == "stroke":
            p.stroke(o, f, {"mode": "erase" if d["mode"] == "erase" else "add", "size": max(1, min(400, int(d["size"]))),
                            "pts": [[int(x), int(y)] for x, y in d["pts"]][:5000]})
        elif how == "roto":
            p.roto(o, f, {"mode": "erase" if d["mode"] == "erase" else "add", "size": max(3, min(400, int(d["size"]))),
                          "pts": [[int(x), int(y)] for x, y in d["pts"]][:5000]})
        elif how == "pick":
            p.pick(o, f, d)
        elif how == "wear":
            p.meta["wear"] = bool(d["on"]); p.save()
        elif how == "undo":
            p.undo(o, f)
        elif how == "clear":
            p.clear_key(o, f)
        elif how == "segs":
            p.edit_segs(o, d["how"], f, d.get("segs"))
        elif how == "clean":
            p.meta["clean"] = bool(d["on"]); p.save()
        elif how == "drop":
            dr = p.meta["drop"]
            if "remove" in d:
                del dr["colors"][int(d["remove"]):int(d["remove"]) + 1]
            if "tol" in d:
                dr["tol"] = max(4, min(60, float(d["tol"])))
            if "x" in d:
                a = p.rgb(f); x, y = int(d["x"]), int(d["y"])
                dr["colors"] = (dr["colors"] + [[int(v) for v in np.median(a[max(0, y - 1):y + 2, max(0, x - 1):x + 2].reshape(-1, 3), 0)]])[-12:]
            p.save()
        else:
            raise HTTPException(400)
        return {**summary(p), **out}


@app.post("/api/project/{i}/reset")
def reset(i: str):
    p = proj(i); editable()
    with p.lock:
        p.reset()
        return summary(p)


@app.post("/api/project/{i}/track")
def track(i: str, d: dict):
    p = proj(i); AI.get()

    def run(prog, stop):
        p.track(prog, stop, bool(d.get("fine", True)))
        p.bake(prog, stop)
    JOB.start("track", i, run)


@app.post("/api/project/{i}/bake")
def bake(i: str):
    p = proj(i); JOB.start("bake", i, p.bake)


# ---------------------------------------------------------------- 起動
def parse(text):
    if not text or not text.rstrip().endswith("end"):
        return None
    r = dict(l.split("=", 1) for l in text.splitlines() if "=" in l)
    for k in ("w", "h", "pid", "raw"):
        r[k] = int(r[k])
    for k in ("t0", "t1", "cur"):
        r[k] = float(r[k])
    if not re.fullmatch(r"[0-9a-z_]+", r["key"]):
        return None
    return r


def trim():
    """作業用の画 (作り直せる) を古い順に消して、容量を抑える。指定と結果は消さない"""
    v = []
    for d in glob.glob(os.path.join(WORK, "*", "*", "frames")):
        try:
            v.append((os.path.getmtime(os.path.join(os.path.dirname(d), "meta.json")), sum(e.stat().st_size for e in os.scandir(d)), d))
        except OSError:
            pass
    total = sum(s for _, s, _ in v)
    for _, s, d in sorted(v):
        if total < FRAMES_LIMIT:
            break
        shutil.rmtree(d, ignore_errors=True); total -= s
    for f in glob.glob(os.path.join(CACHE, "raw", "*")):
        if time.time() - os.path.getmtime(f) > 3600:
            os.remove(f)


def main():
    import uvicorn
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int, default=0); ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args()
    for d in (WORK, os.path.join(CACHE, "raw"), os.path.join(CACHE, "eff")):
        os.makedirs(d, exist_ok=True)
    k32.CreateMutexW.restype = W.HANDLE
    mutex = k32.CreateMutexW(None, False, "SelectCutoutServer_%08x" % zlib.crc32(HERE.lower().encode("utf-8")))
    if not mutex or k32.GetLastError() == 183:
        return                             # すでに動いている
    with socket.socket() as s:
        s.bind(("127.0.0.1", a.port)); STATE["port"] = s.getsockname()[1]
    log("起動", STATE["port"])
    threading.Thread(target=uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=STATE["port"], log_config=None)).run, daemon=True).start()
    threading.Thread(target=AI.load, daemon=True).start()
    trim()
    pids, beat = STATE["pids"], 0
    if a.pid:
        pids.add(a.pid)
    while not pids or any(alive(p) for p in list(pids)):
        if JOB.state["running"]:
            STATE["last"] = time.time()
        if time.time() - STATE["last"] > IDLE:
            break
        try:
            write(os.path.join(CACHE, "server.txt"), str(STATE["port"]))
        except OSError:
            pass
        time.sleep(1)
    try:
        os.remove(os.path.join(CACHE, "server.txt"))
    except OSError:
        pass
    os._exit(0)


if __name__ == "__main__":
    main()
