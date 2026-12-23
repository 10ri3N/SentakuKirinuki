# -*- coding: utf-8 -*-
"""選択切り抜き: 画の中から切り抜けそうな物を見つける。人物は、身に着けている物・持っている物まで 1 つにまとめる"""
import os
HERE = os.path.dirname(os.path.abspath(__file__))
PEOPLE = "person. girl. boy. anime character."
ITEMS = ["bag. backpack. shoulder strap. hat. umbrella. glasses. scarf. headphones.", "guitar. sword. gun. phone. book. cup. stick. helmet. ribbon. camera."]
THINGS = "animal. car. bicycle. train. chair. plant. food. toy."
NAMES = {"bag": "鞄", "backpack": "鞄", "shoulder strap": "肩ひも", "hat": "帽子", "umbrella": "傘", "glasses": "眼鏡", "scarf": "襟巻き", "headphones": "ヘッドホン",
         "guitar": "ギター", "sword": "剣", "gun": "銃", "phone": "電話", "book": "本", "cup": "カップ", "stick": "棒", "helmet": "ヘルメット", "ribbon": "リボン", "camera": "カメラ",
         "animal": "動物", "car": "車", "bicycle": "自転車", "train": "列車", "chair": "椅子", "plant": "植物", "food": "食べ物", "toy": "おもちゃ"}


class Finder:
    """名前で物を探す AI (Grounding DINO)"""

    @staticmethod
    def exists():
        return all(os.path.exists(os.path.join(HERE, "dino", f)) for f in ("model.safetensors", "vocab.txt"))

    def __init__(self, dev):
        import torch
        from safetensors.torch import load_file
        from transformers import BertTokenizer, GroundingDinoConfig, GroundingDinoForObjectDetection, GroundingDinoImageProcessor, GroundingDinoProcessor
        self.torch, self.dev = torch, dev
        m = GroundingDinoForObjectDetection(GroundingDinoConfig())
        left = m.load_state_dict(load_file(os.path.join(HERE, "dino", "model.safetensors")), strict=False)
        if left.unexpected_keys or any("bbox_embed" not in k and "class_embed" not in k for k in left.missing_keys):
            raise RuntimeError("物を見つける AI を正しく読み込めません")
        m.bbox_embed = torch.nn.ModuleList([m.bbox_embed[0]] * 6)      # 6 段で共有される重み。読み込みでは 1 段目にしか入らない
        m.model.decoder.bbox_embed = m.bbox_embed
        m.model.decoder.class_embed = m.class_embed
        self.m = m.eval().to(dev)
        self.p = GroundingDinoProcessor(GroundingDinoImageProcessor(), BertTokenizer(os.path.join(HERE, "dino", "vocab.txt"), do_lower_case=True))

    def boxes(self, rgb, text, least):
        """[(名前, 点数, 枠)] を点数の高い順に。同じ物を囲む枠は 1 つにする"""
        i = self.p(images=rgb, text=text, return_tensors="pt").to(self.dev)
        with self.torch.inference_mode():
            r = self.p.post_process_grounded_object_detection(self.m(**i), i.input_ids, threshold=least, text_threshold=0.2, target_sizes=[rgb.shape[:2]])[0]
        out = []
        for b, s, n in sorted(zip(r["boxes"].tolist(), r["scores"].tolist(), r["text_labels"]), key=lambda x: -x[1]):
            if n and all(iou(b, q[2]) < 0.75 for q in out):
                out.append((n, s, b))
        return out


def iou(a, b):
    w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0
    return w * h / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - w * h)


def find(ai, finder, rgb):
    """切り抜けそうな物の一覧 [{name, mask (True/False), body, parts, score, box}]。人物の mask は持ち物込み"""
    import cv2, numpy as np
    h, w = rgb.shape[:2]
    ppl = finder.boxes(rgb, PEOPLE, 0.3)
    items = [x for t in ITEMS for x in finder.boxes(rgb, t, 0.3)]
    things = finder.boxes(rgb, THINGS, 0.36)
    every = [("person", *x) for x in ppl] + [("item", *x) for x in items] + [("thing", *x) for x in things]
    if not every:
        return []
    got = []
    for (kind, name, s, b), (m, q) in zip(every, ai.by_box(rgb, [x[3] for x in every])):
        a = m.mean()
        if q < 0.6 or a < 2e-4 or a > 0.8 or m[2:-2, 2:-2].mean() > 0.97:       # 画面いっぱいの壁などは候補にしない
            continue
        got.append({"kind": kind, "name": name, "score": s * q, "box": b, "mask": m, "area": int(m.sum())})
    cover = lambda a, b: np.count_nonzero(a["mask"] & b["mask"]) / max(1, a["area"])         # a のうち b に入っている割合
    out = []
    for g in sorted((g for g in got if g["kind"] == "person"), key=lambda g: -g["area"]):      # 顔だけ・上半身だけは全身に含める
        if all(cover(g, o) < 0.7 for o in out):
            out.append(g)
    people = out[:]
    for p in people:
        p.update(body=p["mask"], parts=[], name="人物")
    el = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * max(3, max(h, w) // 160) + 1,) * 2)
    for g in sorted((g for g in got if g["kind"] == "item"), key=lambda g: -g["score"]):
        best, top = None, 0
        for p in people:
            if g["area"] > 0.8 * p["area"]:
                continue
            fat = p.setdefault("fat", cv2.dilate(p["body"].astype(np.uint8), el) > 0)
            near = np.count_nonzero(g["mask"] & fat) / g["area"]
            x0, y0, x1, y1 = p["box"]; bx = g["box"]; ix = max(0, min(x1, bx[2]) - max(x0, bx[0])) * max(0, min(y1, bx[3]) - max(y0, bx[1])) / ((bx[2] - bx[0]) * (bx[3] - bx[1]))
            v = near + ix
            if near > 0.03 and ix > 0.35 and v > top:
                best, top = p, v
        g["name"] = NAMES.get(next((k for k in sorted(NAMES, key=len, reverse=True) if k in g["name"]), ""), "物")
        if best:
            best["parts"].append(g)
        elif all(cover(g, o) < 0.6 for o in out):
            out.append(g)
    for p in people:
        p["mask"] = join(p["body"], p["parts"])
        p["names"] = list(dict.fromkeys(g["name"] for g in p["parts"] if np.count_nonzero(g["mask"] & ~p["body"]) > 0.3 * g["area"] or g["score"] > 0.5))      # 画面に出す名前
    for g in sorted((g for g in got if g["kind"] == "thing"), key=lambda g: -g["score"]):
        if all(cover(g, o) < 0.6 and cover(o, g) < 0.6 for o in out):
            g["name"] = NAMES.get(next((k for k in NAMES if k in g["name"]), ""), "物"); out.append(g)
    return out


def join(body, parts):
    """体と持ち物を合わせ、持ち物のまわりに残る細いすき間 (肩ひもなど) を埋める"""
    import cv2, numpy as np
    m = body.copy(); h, w = m.shape
    for g in parts:
        m |= g["mask"]
    r = max(3, round(max(h, w) / 90))
    el = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1,) * 2)
    for g in parts:
        x0, y0, x1, y1 = [int(v) for v in g["box"]]; x0, y0, x1, y1 = max(0, x0 - r), max(0, y0 - r), min(w, x1 + r), min(h, y1 + r)
        c = np.pad(m[y0:y1, x0:x1], r, mode="edge").astype(np.uint8)
        m[y0:y1, x0:x1] |= cv2.morphologyEx(c, cv2.MORPH_CLOSE, el)[r:-r, r:-r] > 0
    return m
