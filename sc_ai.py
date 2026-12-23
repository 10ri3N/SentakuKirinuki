# -*- coding: utf-8 -*-
"""選択切り抜き: 動画の読み込みと、SAM 2.1 による輪郭の抽出・追跡"""
import glob, os
os.environ.setdefault("HF_HUB_OFFLINE", "1")
HERE = os.path.dirname(os.path.abspath(__file__))
TW, TH = 32, 18                 # コマの照合に使う縮小画像 (sc_main.lua と同じにすること)
MAXDIM = 1920                   # 作業用の画とマスクの最大の長辺


class Video:
    """使う範囲のコマを順に読む"""

    def __init__(self, path, t0, t1, size):
        import av
        self.av, self.path = av, path
        self.c = av.open(path)
        self.s = self.c.streams.video[0]
        self.s.thread_type = "AUTO"
        self.tb = float(self.s.time_base)
        self.t0, self.t1, self.size = t0, t1, size
        self.rot = None
        self.ticks = []                    # 各コマの時刻 (動画の目盛り)
        first = None
        for p in self.c.demux(self.s):     # 先頭のコマの時刻を 0 秒とする
            if p.pts is not None:
                first = p.pts if first is None else min(first, p.pts)
                if p.pts > first + 2 / self.tb:
                    break
        self.first = first or 0

    def rgb(self, f, dim=None):
        """dim: 長辺の上限"""
        if self.rot is None:
            r = int(getattr(f, "rotation", 0) or 0) % 360
            w, h = f.width, f.height
            ow, oh = self.size
            # AviUtl2 側が回転を反映しているかは、オブジェクトの縦横比で判断する
            self.rot = r if r in (90, 270) and abs(ow / oh - h / w) < abs(ow / oh - w / h) else 0
        w, h = f.width, f.height
        k = min(1, dim / max(w, h)) if dim else 1
        a = f.to_ndarray(format="rgb24", width=round(w * k), height=round(h * k), interpolation="AREA")
        if self.rot:
            import numpy as np
            a = np.ascontiguousarray(np.rot90(a, self.rot // 90))
        return a

    def frames(self, a, b):
        """目盛り a..b のコマを順に読む"""
        self.c.seek(max(0, int(a)), stream=self.s, backward=True)
        got = False
        for f in self.c.decode(self.s):
            if f.pts is None or f.pts < a and not got:
                continue
            if f.pts > b:
                return
            got = True
            yield f

    def scan(self, each):
        lo = self.first + (self.t0 - 0.1) / self.tb
        hi = self.first + (self.t1 + 0.1) / self.tb
        for f in self.frames(lo, hi):
            self.ticks.append(f.pts)
            each(f)
        if not self.ticks:                 # 範囲が素材の終わりを越えているときは最後の数コマ
            end = self.first + float((self.s.duration or 0))
            for f in self.frames(end - 1 / self.tb, 1e18):
                self.ticks.append(f.pts)
                each(f)
        if not self.ticks:
            raise RuntimeError("動画のコマを読み込めません")

    def time(self, i):
        return (self.ticks[i] - self.first) * self.tb

    def close(self):
        self.c.close()


def Shared(base):
    """追うものが複数あっても、1 コマの下ごしらえは 1 回で済ませるための共有の置き場"""
    class Cache(base):
        def cache_vision_features(self, i, v):
            while len(self._vision_features) >= self.max_vision_features_cache_size:
                self._vision_features.pop(next(iter(self._vision_features)))
            self._vision_features[i] = v
    return Cache


class Tone:
    """選んだコマで、その色が選んだ所と外のどちらに多いか (正なら選んだ所)"""
    def __init__(self, pairs):
        import cv2, numpy as np
        h = [np.zeros((16, 32, 32), np.float32) for _ in range(2)]
        for im, m in pairs:
            m = cv2.resize(m.astype(np.uint8), im.shape[1::-1], interpolation=cv2.INTER_NEAREST) > 0
            q = self.bins(im)
            for c, z in zip(h, (m, ~m)):
                np.add.at(c, tuple(x[z] for x in q), 1)
        for k, c in enumerate(h):
            c /= max(1, c.sum())
            for ax in range(3):
                c = (np.roll(c, 1, ax) + 2 * c + np.roll(c, -1, ax)) / 4
            h[k] = c + 2e-5
        self.t = np.clip(np.log(h[0] / h[1]), -3, 3)

    @staticmethod
    def bins(im):
        import cv2
        v = cv2.cvtColor(im, cv2.COLOR_RGB2LAB).astype(int)
        return v[..., 0] // 16, v[..., 1] // 8, v[..., 2] // 8

    def __call__(self, im):
        return self.t[self.bins(im)]


class Model:
    def __init__(self):
        import torch
        from transformers import Sam2VideoModel, Sam2VideoProcessor
        from transformers.utils import logging
        logging.disable_progress_bar(); logging.set_verbosity_error()
        self.torch = torch
        self.dev = "cpu"
        if torch.cuda.is_available():
            try:                           # 古い世代の GPU は、見つかっても計算できないことがある
                torch.nn.functional.conv2d(torch.ones(1, 1, 4, 4, device="cuda"), torch.ones(1, 1, 3, 3, device="cuda")).sum().item(); self.dev = "cuda"
            except RuntimeError:
                pass
        if self.dev == "cpu":
            raise RuntimeError("NVIDIA製GPU（GTX 16 / RTX 20 以降）が必要です")
        self.dtype = torch.bfloat16
        name = self.find()

        class Sam2(Sam2VideoModel):        # 開発版の transformers は、共有されたバッファをパラメータとして探して失敗する
            def get_parameter(self, target):
                try:
                    return super().get_parameter(target)
                except AttributeError:
                    return self.get_buffer(target)
        self.m = Sam2.from_pretrained(name, dtype=self.dtype).to(self.dev).eval()
        a, b = self.m.shared_image_embedding.positional_embedding, self.m.prompt_encoder.shared_embedding.positional_embedding
        if not torch.equal(a, b):
            raise RuntimeError("SAM 2.1 のモデルを正しく読み込めません")
        self.p = Sam2VideoProcessor.from_pretrained(name)
        from transformers import Sam2Model

        class Sam2Image(Sam2Model):
            def get_parameter(self, target):
                try:
                    return super().get_parameter(target)
                except AttributeError:
                    return self.get_buffer(target)
        self.im = Sam2Image.from_pretrained(name, dtype=self.dtype).to(self.dev).eval()      # 拡大して見直す用
        self.mean = torch.tensor([0.485, 0.456, 0.406], device=self.dev).view(3, 1, 1)
        self.std = torch.tensor([0.229, 0.224, 0.225], device=self.dev).view(3, 1, 1)

    @staticmethod
    def find():
        own = os.path.join(HERE, "model")
        if os.path.exists(os.path.join(own, "config.json")):
            return own
        hub = os.environ.get("HF_HUB_CACHE") or os.path.join(os.environ.get("HF_HOME") or os.path.expanduser("~/.cache/huggingface"), "hub")
        for size in ("large", "base-plus", "small", "tiny"):
            for d in glob.glob(os.path.join(hub, "models--facebook--sam2.1-hiera-" + size, "snapshots", "*")):
                if os.path.exists(os.path.join(d, "model.safetensors")):
                    return d
        raise RuntimeError("SAM 2.1 のモデルが見つかりません")

    def image(self, a):
        return self.torch.from_numpy(a).to(self.dev).permute(2, 0, 1).float() / 255

    def brush(self, rgb, prev, strokes):
        """なぞった線から輪郭を選ぶ (After Effects のロトブラシのような操作)。最後の線の近くだけが変わる

        prev: 今のマスク (無ければ None)、strokes: [{mode: add|erase, pts, size}] 最後が新しい線"""
        import cv2, numpy as np
        h, w = rgb.shape[:2]
        new = strokes[-1]; add = new["mode"] == "add"

        def draw(s, k=1.0):
            m = np.zeros((h, w), np.uint8); t = max(2, int(s["size"] * k))
            p = np.array(s["pts"], np.int32).reshape(-1, 1, 2)
            if len(p) > 1:
                cv2.polylines(m, [p], False, 1, t)
            for x, y in (s["pts"][0], s["pts"][-1]):
                cv2.circle(m, (int(x), int(y)), max(1, t // 2), 1, -1)
            return m > 0

        def sample(s, n):                  # 線の上に、等しい間隔で点を取る
            p = np.array(s["pts"], np.float32)
            d = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(p, axis=0).T))]) if len(p) > 1 else np.zeros(1)
            n = 1 if d[-1] < 4 else min(n, 2 + int(d[-1] / (0.03 * max(h, w))))
            at = [d[-1] / 2] if n == 1 else np.linspace(0.04, 0.96, n) * d[-1]
            return [[float(np.interp(a, d, p[:, 0])), float(np.interp(a, d, p[:, 1]))] for a in at] if len(p) > 1 else [p[0].tolist()]

        def inside(m, n):                  # マスクの内側の深い所から点を取る (線が無いとき)
            d = cv2.distanceTransform((m > 127).astype(np.uint8), cv2.DIST_L2, 5); d[line] = 0; r = []
            for _ in range(n):
                y, x = np.unravel_index(int(d.argmax()), d.shape)
                if d[y, x] < 3:
                    break
                r.append([float(x), float(y)]); cv2.circle(d, (int(x), int(y)), int(d[y, x] * 1.5) + 2, 0, -1)
            return r

        def pick(points, want, avoid):     # 候補のうち、want を含み avoid を含まないもの
            best, top = None, -9
            for m, s in self.candidates(rgb, points, None):
                b = m > 127
                v = s + 5 * min(0.97, b[want].mean() if want.any() else 1) - 1.5 * (b[avoid].mean() if avoid.any() else 0)
                if v > top:
                    best, top = m, v
            return best

        def touching(m, at):               # at に触れているひとかたまりだけを残す
            _, lb = cv2.connectedComponents(m.astype(np.uint8), connectivity=8)
            ids = np.unique(lb[at & m]); return np.isin(lb, ids[ids > 0])

        line, core = draw(new), draw(new, 0.35)
        none = np.zeros((h, w), bool)
        # 同じ所をなぞり直したら、前の反対の線は無かったことにする
        strokes = [s for s in strokes[:-1] if s["mode"] == new["mode"] or not (draw(s) & line).any()] + [new]
        fg = [s for s in strokes if s["mode"] == "add"][-6:]; bg = [s for s in strokes if s["mode"] != "add"][-6:]
        fp = [q for s in fg for q in sample(s, 5)]; bp = [q for s in bg for q in sample(s, 4)]
        if prev is None or not (prev > 127).any():
            prev = np.zeros((h, w), np.uint8)
            if not add:
                return prev
            m = pick([[*q, 1] for q in sample(new, 8)] + [[*q, 0] for q in bp], line, none)
            m = np.where(touching(m > 127, line) | (m <= 127), m, 0).astype(np.uint8)
            m[core] = 255
            return m
        if len(fg) - add < 1:              # 囲んで選んだ形や追跡の結果を直すとき
            fp = inside(prev, 4) + fp
        on = prev > 127
        fm = np.any([draw(s, 0.35) for s in fg], 0) if fg else none
        bm = np.any([draw(s, 0.35) for s in bg], 0) if bg else none
        both = pick([[*q, 1] for q in fp] + [[*q, 0] for q in bp], fm, bm)       # 全部の線に合う形
        if add:
            part = pick([[*q, 1] for q in sample(new, 6)] + [[*q, 0] for q in bp], line, bm)        # この線の所だけの形
            out = prev.copy()
            for m in (both, part):
                g = touching(((m > 127) | core) & ~on, line)
                if g.sum() < max(3 * on.sum(), 0.05 * h * w) and not (g & bm).any():
                    out = np.where(g | ((m > 0) & cv2.dilate(g.astype(np.uint8), None).astype(bool)), np.maximum(out, m), out)
            out[core] = 255
        else:
            part = pick([[*q, 1] for q in sample(new, 6)] + [[*q, 0] for q in fp], line, fm)
            cut = none.copy()
            for m in (both <= 127, part > 127):
                g = touching((m | core) & on, line)
                if g.sum() < 0.45 * on.sum() and not (g & fm).any():
                    cut |= g
            out = prev.copy(); out[cut | core] = 0
            el = lambda r: cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1,) * 2)
            r = max(3, round(max(h, w) / 320))             # 外した所のふちに残る細い線も消す
            near = cv2.dilate((cut | core).astype(np.uint8), el(r)) > 0
            body = cv2.morphologyEx((out > 127).astype(np.uint8), cv2.MORPH_OPEN, el(r))
            out[near & ~(cv2.dilate(body, el(1)) > 0)] = 0
        return out

    def candidates(self, rgb, points, box):
        """1 コマの点と枠から、候補を 3 つ作る。戻り値: [(マスク, 点数)] を小さい順に"""
        torch, F = self.torch, self.torch.nn.functional
        h, w = rgb.shape[:2]
        kw = {}
        k = torch.tensor([1024 / w, 1024 / h], device=self.dev)
        if points:
            kw["input_points"] = torch.tensor([[[p[:2] for p in points]]], device=self.dev, dtype=torch.float32) * k
            kw["input_labels"] = torch.tensor([[[int(p[2]) for p in points]]], device=self.dev, dtype=torch.int32)
        if box:
            kw["input_boxes"] = torch.tensor([[box]], device=self.dev, dtype=torch.float32) * k.repeat(2)
        with torch.inference_mode():
            x = self.image(rgb)
            i = F.interpolate(x[None], (1024, 1024), mode="bilinear", antialias=True, align_corners=False)
            o = self.im(pixel_values=((i - self.mean) / self.std).to(self.dtype), multimask_output=True, **kw)
            low = o.pred_masks.float().reshape(-1, 1, 1, *o.pred_masks.shape[-2:])
            v = [(self.refine(self.zoom(m, x, False), x), float(q)) for m, q in zip(low, o.iou_scores.float().reshape(-1))]
        return sorted(v, key=lambda c: int((c[0] > 127).sum()))

    def embed(self, rgb):
        """画の特徴。同じ画で何度も選ぶときに使い回す"""
        torch, F = self.torch, self.torch.nn.functional
        with torch.inference_mode():
            i = F.interpolate(self.image(rgb)[None], (1024, 1024), mode="bilinear", antialias=True, align_corners=False)
            return self.im.get_image_embeddings(((i - self.mean) / self.std).to(self.dtype))

    def by_point(self, e, x, y, w, h):
        """1 点が指す物。大きさの違う候補から、はっきりしているものを選ぶ"""
        torch, F = self.torch, self.torch.nn.functional
        with torch.inference_mode():
            o = self.im(image_embeddings=e, input_points=torch.tensor([[[[x * 1024 / w, y * 1024 / h]]]], device=self.dev, dtype=torch.float32),
                        input_labels=torch.ones((1, 1, 1), dtype=torch.int32, device=self.dev), multimask_output=True)
            m = o.pred_masks.float().reshape(1, -1, *o.pred_masks.shape[-2:]); q = o.iou_scores.float().reshape(-1)
            a = (m[0] > 0).float().mean((1, 2)); q = q - (a > 0.7).float() - (a < 1e-4).float() + 0.15 * a.sqrt()
            k = int(q.argmax())
            return (F.interpolate(m[:, k:k + 1], (h, w), mode="bilinear", align_corners=False)[0, 0] > 0).cpu().numpy()

    def fine(self, rgb, mask):
        """大まかな形を、元の画の輪郭に合わせた濃淡のあるマスクにする"""
        torch, F = self.torch, self.torch.nn.functional
        with torch.inference_mode():
            x = self.image(rgb)
            low = F.interpolate(torch.from_numpy(mask).to(self.dev)[None, None].float(), (256, 256), mode="area") * 16 - 8
            return self.refine(self.zoom(low, x), x)

    def by_box(self, rgb, boxes, e=None):
        """枠ごとの大まかな形: [(True/False の形, 点数)]"""
        torch, F = self.torch, self.torch.nn.functional
        h, w = rgb.shape[:2]; e = e or self.embed(rgb); out = []
        k = torch.tensor([1024 / w, 1024 / h] * 2, device=self.dev)
        with torch.inference_mode():
            for i in range(0, len(boxes), 32):
                b = torch.tensor([boxes[i:i + 32]], device=self.dev, dtype=torch.float32) * k
                o = self.im(image_embeddings=e, input_boxes=b, multimask_output=False)
                m = F.interpolate(o.pred_masks.float().reshape(-1, 1, *o.pred_masks.shape[-2:]), (h, w), mode="bilinear", align_corners=False)[:, 0] > 0
                out += list(zip(m.cpu().numpy(), o.iou_scores.float().reshape(-1).tolist()))
        return out

    def track(self, frames, segs, keys, cuts, fine, each):
        """frames[i] は RGB の画。keys: {コマ: 確定したマスク}。segs の区間だけを追い、each(番号, マスク) を呼ぶ
        cuts: 場面が切り替わった最初のコマの番号"""
        torch, F = self.torch, self.torch.nn.functional
        import cv2, numpy as np
        from transformers.models.sam2_video.modeling_sam2_video import Sam2VideoInferenceCache, Sam2VideoInferenceSession
        h, w = next(iter(keys.values())).shape
        me = self

        class Lazy:
            full = (None, None)

            def __len__(self):
                return frames.n

            def __getitem__(self, i):
                x = me.image(frames[i])
                self.full = (i, x)
                x = F.interpolate(x[None], (1024, 1024), mode="bilinear", antialias=True, align_corners=False)[0]
                return ((x - me.mean) / me.std).to(me.dtype)
        lazy = Lazy()

        share = Shared(Sam2VideoInferenceCache)(self.dev, self.dev, 8)
        kept = {i: m > 127 for i, m in keys.items()}
        fw = 480 if w >= h else max(32, round(480 * w / h)); fh = 480 if h > w else max(32, round(480 * h / w))
        k3, least = np.ones((3, 3), np.uint8), 0.0002 * fw * fh
        gx, gy = np.meshgrid(np.arange(fw, dtype=np.float32), np.arange(fh, dtype=np.float32))
        dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)

        class Thing:
            """追っているひとつのかたまり"""
            def __init__(self, i, mask, part=False):
                self.s = Sam2VideoInferenceSession(None, h, w, me.dev, me.dev, me.dev, me.dtype)
                self.s.processed_frames, self.s.cache = lazy, share
                self.key, self.part, self.lost = i, part, 0
                self.put(i, mask)

            def put(self, i, mask):        # このコマの正しい形を覚えさせる
                me.p.add_inputs_to_inference_session(self.s, frame_idx=i, obj_ids=1, original_size=(h, w), input_masks=mask)
                self.forget(); self.step(i)

            def step(self, i):
                o = me.m(self.s, frame_idx=i, reverse=i < self.key)
                d = self.s.output_dict_per_obj[0]["non_cond_frame_outputs"]     # 参照されない古い記憶を捨てる
                for k in [k for k in d if abs(k - i) > 20]:
                    del d[k]
                self.low = o.pred_masks.float().reshape(1, 1, *o.pred_masks.shape[-2:])
                self.lost = 0 if bool((self.low > 0).any()) else self.lost + 1
                return self.low

            def forget(self):              # 選び直したコマや場面の切り替わりでは、直前までの動きの記憶を使わない
                self.s.output_dict_per_obj[0]["non_cond_frame_outputs"].clear()

        def small(low):
            return (F.interpolate(low, (fh, fw), mode="bilinear", align_corners=False)[0, 0] > 0).cpu().numpy()

        def view(i):
            x = lazy.full[1] if lazy.full[0] == i else self.image(frames[i])
            return (F.interpolate(x[None], (fh, fw), mode="area")[0].permute(1, 2, 0) * 255).byte().cpu().numpy()

        def split(m):
            """離れたかたまりに分ける。大きい順に 8 つまで。細かい残りは、いちばん大きいものと一緒に扱う"""
            n, l, st, _ = cv2.connectedComponentsWithStats(m.astype(np.uint8))
            top = sorted((k for k in range(1, n) if st[k, 4] > 0.0005 * m.size), key=lambda k: -st[k, 4])[:8]
            if len(top) < 2:
                return [m]
            v = [l == k for k in top]
            v[0] = m & ~np.any(v[1:], 0)
            return v

        class Run:
            """選んだ形から、前か後ろへ 1 コマずつ追う。途中で落とした部分は拾い直す"""
            def __init__(self, i, tone):
                self.tone = tone
                self.things = [Thing(i, m) for m in split(kept[i])]
                self.fresh(i, kept[i])

            def fresh(self, i, mask=None): # 拾い直しの手がかりを、このコマから数え直す
                now = small(self.low()) if mask is None else cv2.resize(mask.astype(np.uint8), (fw, fh), interpolation=cv2.INTER_NEAREST) > 0
                self.img, self.past = view(i), [(i, now)]
                self.age = np.where(now, 1, -1).astype(np.float32) * (1 if mask is None else 100)     # 正: 選ばれ続けた長さ、負: 外れ続けた長さ

            def low(self):
                return torch.cat([t.low for t in self.things]).max(0, keepdim=True)[0]

            def cut(self, i):              # 場面の切り替わり
                self.things = [t for t in self.things if not t.part]
                for t in self.things:
                    t.forget(); t.step(i)
                self.fresh(i)
                return self.low()

            def next(self, i):
                for t in self.things:
                    t.step(i)
                self.things = [t for t in self.things if not (t.part and t.lost > 5)]
                low = self.low(); now = small(low); img = view(i)
                f = dis.calc(cv2.cvtColor(img, cv2.COLOR_RGB2GRAY), cv2.cvtColor(self.img, cv2.COLOR_RGB2GRAY), None)
                mx, my = gx + f[..., 0], gy + f[..., 1]
                age = cv2.remap(self.age, mx, my, cv2.INTER_NEAREST)
                was = cv2.remap(self.img, mx, my, cv2.INTER_LINEAR)
                same = cv2.blur(np.abs(was.astype(np.int16) - img).max(2).astype(np.float32), (5, 5)) < 14
                # ほかから離れた所に急に現れ、しかも前から背景として見えていたもの: 似た別の物なので使わない
                n, l = cv2.connectedComponents(now.astype(np.uint8)); bad = np.zeros((fh, fw), np.float32)
                for q in range(1, n):
                    z = l == q
                    if not (age[z] > 0).any() and ((age[z] <= -3) & same[z]).mean() > 0.6:
                        bad[z] = 1
                if bad.any():
                    now &= bad == 0; bad = torch.from_numpy(cv2.dilate(bad, np.ones((5, 5), np.uint8)) * (~now)).to(me.dev)[None, None]
                    low = torch.where(F.interpolate(bad, low.shape[-2:], mode="bilinear", align_corners=False) > 0.3, low.clamp(max=-8), low)
                # 直前まで選ばれていて、見た目も変わらずそこに在るのに外れた所
                lost = ((age >= 3) & ~now & same).astype(np.uint8)
                n, l, st, _ = cv2.connectedComponentsWithStats(cv2.morphologyEx(lost, cv2.MORPH_OPEN, k3))
                for q in range(1, n):
                    if st[q, 4] < least or len(self.things) >= 16 or self.tone(img)[l == q].mean() < 0:
                        continue           # 色が選んだものより背景に近い: 正しく外れただけ
                    c = cv2.dilate((l == q).astype(np.uint8), k3) & lost
                    m = cv2.resize(c.astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR) > 0.5
                    t = self.check(i, m)
                    if t is not None:
                        self.things.append(t); now |= small(t.low); low = torch.maximum(low, t.low)
                self.age = np.where(now, np.maximum(age, 0) + 1, np.minimum(age, 0) - 1).astype(np.float32); self.img = img
                self.past = (self.past + [(i, now)])[-6:]
                return low

            def check(self, i, m):
                """時間を逆にたどって、本当に選んだものの一部だったかを確かめる"""
                t = Thing(i, m, True); a = max(1, int(small(t.low).sum())); v = [self.past[-z] for z in (1, 3, 6) if z <= len(self.past)]
                for n, (j, was) in enumerate(v):
                    o = me.m(t.s, frame_idx=j, reverse=j < i)
                    b = small(o.pred_masks.float().reshape(1, 1, *o.pred_masks.shape[-2:])); size = int(b.sum())
                    if n and size < 0.1 * a:
                        continue           # もっと前には、まだ現れていなかった
                    if size < 0.35 * a or int((b & was).sum()) < 0.8 * size:
                        return None
                t.forget(); t.step(i)
                return t

        def show(low, i):
            x = lazy.full[1] if lazy.full[0] == i else self.image(frames[i])
            each(i, self.refine(self.zoom(low, x) if fine else low, x))

        with torch.inference_mode():
            for a, b in segs:
                ks = [i for i in sorted(keys) if a <= i <= b]
                if ks:
                    tone = Tone([(view(i), kept[i]) for i in ks])
                    r = Run(ks[0], tone)
                    each(ks[0], keys[ks[0]])
                    for i in range(ks[0] + 1, b + 1):
                        if i in keys:
                            r = Run(i, tone); each(i, keys[i])     # 直したコマの形が正しいので、そこから追い始める
                        else:
                            show(r.cut(i) if i in cuts else r.next(i), i)
                    if ks[0] > a:
                        r = Run(ks[0], tone)
                        for i in range(ks[0] - 1, a - 1, -1):
                            show(r.cut(i) if i + 1 in cuts else r.next(i), i)
                else:                      # 指定の無い区間: ほかの区間で選んだ見た目を手がかりに探す
                    ids = sorted(sorted(keys, key=lambda i: min(abs(i - a), abs(i - b)))[:4])
                    t = Thing(ids[0], kept[ids[0]])
                    for i in ids[1:]:
                        t.put(i, kept[i])
                    t.key = a
                    for i in range(a, b + 1):
                        if i in cuts:
                            t.forget()
                        show(t.step(i), i)

    def steady(self, frames, runs, load, save, keys, tick):
        """端のちらつきを抑える。前後 6 コマの形を、映像の動きに合わせて重ね、多数派を採る
        runs: 場面が続いている範囲 [(最初, 最後)]、load(i)/save(i, m): マスクの読み書き、keys: 選んだコマ (大きくは変えない)"""
        import cv2, numpy as np, threading
        from concurrent.futures import ThreadPoolExecutor
        torch, F = self.torch, self.torch.nn.functional
        R, own = 6, threading.local()

        def get(i):
            a = frames[i]; h, w = a.shape[:2]; k = min(1, 960 / max(h, w))
            g = cv2.cvtColor(cv2.resize(a, (max(32, round(w * k)), max(32, round(h * k))), interpolation=cv2.INTER_AREA), cv2.COLOR_RGB2GRAY)
            return a, load(i), g

        def flow(a, b):
            if not hasattr(own, "dis"):
                own.dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
            return own.dis.calc(a, b, None)

        with ThreadPoolExecutor(6) as pool, torch.inference_mode():
            for a, b in runs:
                near, jobs = {}, {}
                for i in range(a, b + 1):
                    for k in range(i, min(b, i + R) + 1):
                        if k not in near and k not in jobs:
                            jobs[k] = pool.submit(get, k)
                    for k in [k for k in jobs if k <= min(b, i + R)]:
                        im, m, g = jobs.pop(k).result()
                        near[k] = (torch.from_numpy(np.dstack([im, m])).to(self.dev).permute(2, 0, 1).float(), g, m)
                    for k in [k for k in near if k < i - R]:
                        del near[k]
                    x, g, m = near[i]; h, w = x.shape[1:]
                    if m.any() or any(v[2].any() for v in near.values()):
                        y0, x0 = torch.meshgrid(torch.arange(h, device=self.dev) + 0.5, torch.arange(w, device=self.dev) + 0.5, indexing="ij")
                        v = [x[3]]
                        for k, f in [(k, pool.submit(flow, g, near[k][1])) for k in near if k != i]:
                            f = torch.from_numpy(f.result()).to(self.dev).permute(2, 0, 1)[None]
                            u = F.interpolate(f, (h, w), mode="bilinear", align_corners=False)[0]
                            q = torch.stack([(x0 + u[0] * (w / g.shape[1])) / w * 2 - 1, (y0 + u[1] * (h / g.shape[0])) / h * 2 - 1], -1)
                            p = F.grid_sample(near[k][0][None], q[None], mode="bilinear", padding_mode="border", align_corners=False)[0]
                            # 同じ見た目の所だけを数に入れる。それ以外は今のコマのまま
                            ok = (F.avg_pool2d((p[:3] - x[:3]).abs().amax(0)[None, None], 5, 1, 2)[0, 0] < 14) & (q.abs().amax(-1) <= 1)
                            v.append(torch.where(ok, p[3], x[3]))
                        n = len(v); s = torch.stack(v).sort(0)[0]; c = n // 4
                        o = s[n // 2 - c:n // 2 + c + 1].mean(0) if n > 2 else x[3]
                        if i in keys:      # 自分で選んだコマは、端のごく近くだけをならす
                            z = (x[3] > 127).float()[None, None]; e = 11
                            band = F.max_pool2d(z, e, 1, e // 2) + F.max_pool2d(1 - z, e, 1, e // 2) > 1.5
                            o = torch.where(band[0, 0], o, x[3])
                        m = o.round().clamp(0, 255).byte().cpu().numpy()
                    save(i, m); tick()

    def zoom(self, low, x, keep=True):
        """選んだもののまわりだけを拡大してもう一度見せ、細かい輪郭を得る。戻り値は元の画と同じ大きさ"""
        torch, F = self.torch, self.torch.nn.functional
        h, w = x.shape[1:]
        full = F.interpolate(low, (h, w), mode="bilinear", align_corners=False)
        m = full[0, 0] > 0
        area = int(m.sum())
        if area < 64:
            return full
        ys, xs = torch.where(m.any(1))[0], torch.where(m.any(0))[0]
        x0, x1, y0, y1 = int(xs[0]), int(xs[-1]) + 1, int(ys[0]), int(ys[-1]) + 1
        pad = int(max(x1 - x0, y1 - y0) * 0.08) + 16
        a, b, c, d = max(0, x0 - pad), max(0, y0 - pad), min(w, x1 + pad), min(h, y1 + pad)
        if (c - a) * (d - b) > 0.85 * w * h:
            return full                    # 画面いっぱいなら拡大する意味が無い
        crop = F.interpolate(x[None, :, b:d, a:c], (1024, 1024), mode="bilinear", antialias=True, align_corners=False)
        old = full[:, :, b:d, a:c]
        kx, ky = 1024 / (c - a), 1024 / (d - b)
        box = torch.tensor([[[(x0 - a) * kx, (y0 - b) * ky, (x1 - a) * kx, (y1 - b) * ky]]], device=self.dev, dtype=torch.float32)
        hint = F.interpolate(torch.sigmoid(old), (256, 256), mode="bilinear", antialias=True, align_corners=False)
        o = self.im(pixel_values=((crop - self.mean) / self.std).to(self.dtype), input_boxes=box,
                    input_masks=((hint - 0.5) * 20).to(self.dtype), multimask_output=False)
        new = F.interpolate(o.pred_masks.float().reshape(1, 1, *o.pred_masks.shape[-2:]), old.shape[-2:], mode="bicubic", align_corners=False)
        # 元の形から大きく外れた結果は使わない (別の物に乗り移るのを防ぐ)
        n = int((new > 0).sum()); both = int(((new > 0) & (old > 0)).sum())
        if both < 0.75 * (n + area - both):
            return full
        if keep:
            new = new + old.clamp(-4, 4)       # 見直しが迷った所 (体に掛けた鞄など) は、元の形に従う。穴や半透明を作らないため
        k = max(2, max(h, w) // 200)       # まとまって消えた所 (持っている鞄など) は、元の形を残す
        lost = ((old > 0) & (new <= 0)).float()
        core = 1 - F.max_pool2d(1 - lost, 2 * k + 1, 1, k)
        if float(core.sum()) > 0:
            new = torch.where(F.max_pool2d(core, 4 * k + 1, 1, 2 * k) > 0, torch.maximum(new, old), new)
        out = torch.full_like(full, -20.0)
        out[:, :, b:d, a:c] = new
        return out

    def extend(self, on):
        """端の数行を捨て、すぐ内側の輪郭の向きをそのまま外へ延ばす。戻り値は輪郭からの距離 (内側が正)"""
        import cv2, numpy as np
        e = edge(on.shape); g = 2 * e; q = on[e:-e, e:-e].astype(np.uint8)
        far = lambda a: cv2.distanceTransform(cv2.copyMakeBorder(a, 1, 1, 1, 1, cv2.BORDER_REPLICATE), cv2.DIST_L2, 5)[1:-1, 1:-1]
        s = far(q) - far(1 - q); k = np.arange(e, 0, -1, dtype=np.float32)[:, None]
        for _ in range(2):                 # 上下、左右
            s = np.vstack([s[:1] + (s[:1] - s[g:g + 1]) / g * k, s, s[-1:] + (s[-1:] - s[-g - 1:-g]) / g * k[::-1]]).T
        return self.torch.from_numpy(np.ascontiguousarray(s.clip(-6, 6), np.float32)).to(self.dev)[None, None]

    def border(self, b):
        """画面の端の数行は判定が弱く、半透明になったり角が欠けたりする。元の判定と、内側の輪郭を延ばした形を合わせて決め直す"""
        e = edge(b.shape[2:])
        if min(b.shape[2:]) <= 8 * e:
            return b
        out = (self.extend((b[0, 0] > 0).cpu().numpy()) + 2 * b.clamp(-3.2, 3)) * 2
        out[:, :, e:-e, e:-e] = b[:, :, e:-e, e:-e]
        return out

    def reborder(self, rgb, m):
        """前の版で作った、端の数行の形が正しくないマスクを直す"""
        e = edge(m.shape)
        if min(m.shape) <= 8 * e or not (m > 127).any():
            return m
        with self.torch.inference_mode():
            out = self.refine(self.extend(m > 127), self.image(rgb)).copy()
        out[e:-e, e:-e] = m[e:-e, e:-e]
        return out

    def refine(self, low, x):
        """粗いマスクの縁を、元の画の輪郭に合わせる (カラーのガイデッドフィルタ)"""
        torch, F = self.torch, self.torch.nn.functional
        h, w = x.shape[1:]
        if float(low.max()) <= 0:
            return torch.zeros((h, w), dtype=torch.uint8).numpy()
        p = torch.sigmoid(self.border(F.interpolate(low, (h, w), mode="bicubic", align_corners=False)) * 1.5)
        r = max(2, round(max(h, w) / 256 * 0.8))
        I = x[None]
        n = 2 * r + 1

        def box(a):
            a = F.avg_pool2d(F.pad(a, (r, r, 0, 0), mode="replicate"), (1, n), 1)
            return F.avg_pool2d(F.pad(a, (0, 0, r, r), mode="replicate"), (n, 1), 1)
        mi, mp = box(I), box(p)
        cov = box(I * p) - mi * mp
        ij = [(0, 0), (0, 1), (0, 2), (1, 1), (1, 2), (2, 2)]
        v = box(torch.cat([I[:, a:a + 1] * I[:, b:b + 1] for a, b in ij], 1)) - torch.cat([mi[:, a:a + 1] * mi[:, b:b + 1] for a, b in ij], 1)
        e = 1e-3
        rr, rg, rb, gg, gb, bb = [v[:, i:i + 1] + (e if a == b else 0) for i, (a, b) in enumerate(ij)]
        i0, i1, i2 = gg * bb - gb * gb, gb * rb - rg * bb, rg * gb - gg * rb
        i3, i4, i5 = rr * bb - rb * rb, rb * rg - rr * gb, rr * gg - rg * rg
        det = rr * i0 + rg * i1 + rb * i2
        c0, c1, c2 = cov[:, 0:1], cov[:, 1:2], cov[:, 2:3]
        A = torch.cat([i0 * c0 + i1 * c1 + i2 * c2, i1 * c0 + i3 * c1 + i4 * c2, i2 * c0 + i4 * c1 + i5 * c2], 1) / det
        b = mp - (A * mi).sum(1, keepdim=True)
        q = (box(A) * I).sum(1, keepdim=True) + box(b)
        q = (q - 0.5) * 2 + 0.5
        # 輪郭から離れた所は元のマスクのまま (中に穴や、外に粉が出ないように)
        k = max(1, r // 2)
        soft = lambda a: F.avg_pool2d(F.max_pool2d(a.float(), 2 * k + 1, 1, k), 3, 1, 1, count_include_pad=False)
        q = torch.maximum(torch.minimum(q, soft(p > 0.5)), 1 - soft(p <= 0.5)).clamp(0, 1)
        return (q[0, 0] * 255 + 0.5).to(torch.uint8).cpu().numpy()


def edge(shape):
    """端の弱い所の幅"""
    return max(3, round(max(shape) / 200))


def thumb(a):
    import cv2, numpy as np
    g = (a.astype(np.float32) @ np.array([0.2126, 0.7152, 0.0722], np.float32))
    return np.clip(cv2.resize(g, (TW, TH), interpolation=cv2.INTER_AREA) + 0.5, 0, 255).astype(np.uint8)


def find_cuts(th):
    """場面が切り替わった最初のコマ。前後の動きに比べて急に変わった所を探す"""
    import numpy as np
    a = np.stack(th).astype(np.float32).reshape(len(th), -1)
    d = np.abs(a[1:] - a[:-1]).mean(1)
    z = a - a.mean(1, keepdims=True)
    z /= np.sqrt((z * z).sum(1, keepdims=True)) + 1e-3
    c = (z[1:] * z[:-1]).sum(1)
    out = set()
    for i in range(len(d)):
        near = np.delete(d[max(0, i - 6):i + 7], min(i, 6))
        if d[i] > 8 and c[i] < 0.8 and d[i] > 3 * (np.median(near) if len(near) else 0):
            out.add(i + 1)
    return out


def clean(m):
    """離れた小さなゴミと、中の小さな穴を消す。大きい物と一緒に選んだ小さい物まで消さないよう、ゴミの大きさに上限を置く"""
    import cv2, numpy as np
    area = int((m > 127).sum())
    if not area:
        return m
    n, lab, st, _ = cv2.connectedComponentsWithStats((m > 0).astype(np.uint8), connectivity=8)
    drop = st[:, cv2.CC_STAT_AREA] < max(30, min(area * 0.01, m.size * 0.0003)); drop[0] = False
    if drop.any():
        m = np.where(drop[lab], 0, m).astype(np.uint8)
    n, lab, st, _ = cv2.connectedComponentsWithStats((m < 255).astype(np.uint8), connectivity=4)
    fill = st[:, cv2.CC_STAT_AREA] < max(20, area * 0.0005); fill[0] = False
    if fill.any():
        m = np.where(fill[lab], 255, m).astype(np.uint8)
    return m
