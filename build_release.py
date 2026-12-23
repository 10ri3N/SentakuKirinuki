# -*- coding: utf-8 -*-
"""配布用 zip を作る (先に panel/build.bat で組み立てておく)。  python build_release.py"""
import os, re, zipfile
HERE = os.path.dirname(os.path.abspath(__file__)); os.chdir(HERE)
VER = re.search(r"--information:選択切り抜き v([\d.]+)", open("選択切り抜き.anm2", encoding="utf-8").read())[1]
assert ("v" + VER) in open("panel/panel.cpp", encoding="utf-8").read(), "版の表記が違います"
S = ["選択切り抜き.anm2", "sc_main.lua", "sc_ai.py", "sc_server.py", "sc_find.py", "sc_place.py", "sc_ui.html", "sc_view.html", "sc_setup.ps1",
     "requirements_gpu.txt", "requirements_cpu.txt", "WebView2Loader.dll"]
files = {"Script/SelectCutout/" + f: f for f in S}
files.update({"Script/SelectCutout/licenses/" + f: "licenses/" + f for f in os.listdir("licenses")})
files["Script/SelectCutout/licenses/選択切り抜き_MIT.txt"] = "LICENSE"
files["Plugin/SelectCutoutPanel.aux2"] = "panel/build/SelectCutoutPanel.aux2"
txt = re.sub(r"\[([^\]]+)\]\((http[^)]+)\)", r"\1 (\2)", open("README.md", encoding="utf-8").read()).split("## ソース")[0]
txt = re.sub(r"(?m)^\|[-|]+\|\n|^\| 使うもの .*\n", "", txt); txt = re.sub(r"(?m)^\| (.+?) \| (.+?) \| (.+?) \| (.+?) \|$", r"・\1\n    約7秒の動画の切り抜き: \2 / ダウンロード: \3 / 空き容量: \4", txt); txt = re.sub(r"(?m)^#+ ", "■ ", txt).replace("**", "").replace("`", "")
os.makedirs("配布", exist_ok=True); out = "配布/SentakuKirinuki_v%s.zip" % VER
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for a, f in files.items():
        z.write(f, a)
    z.writestr("はじめにお読みください.txt", ("\ufeff" + txt.strip() + "\n").replace("\n", "\r\n").encode("utf-8"))
print(out, os.path.getsize(out))
