-- 選択切り抜き: AviUtl2 との橋渡し (コマの特定・描画・パネルへの受け渡し)
local ffi = require("ffi")
local floor, ceil, max, min, abs, sqrt = math.floor, math.ceil, math.max, math.min, math.abs, math.sqrt
-- 他のスクリプトの宣言とぶつからないよう、別名で宣言する
for _, d in ipairs({
  'int sc_MultiByteToWideChar(unsigned int, uint32_t, const char*, int, wchar_t*, int) __asm__("MultiByteToWideChar");',
  'int sc_GetFileAttributesExW(const wchar_t*, int, void*) __asm__("GetFileAttributesExW");',
  'void sc_GetSystemTimeAsFileTime(uint32_t*) __asm__("GetSystemTimeAsFileTime");',
  'uint32_t sc_GetCurrentProcessId(void) __asm__("GetCurrentProcessId");',
}) do pcall(ffi.cdef, d) end
local k32 = ffi.load("kernel32")
local H = {}
local SRC, POS, SPD = "動画ファイル", "再生位置", "再生速度"
local TW, TH = 32, 18                     -- sc_ai.py と同じにすること
local index = {}

---------------------------------------------------------------- ファイル
local function wide(s)
  local n = k32.sc_MultiByteToWideChar(65001, 0, s, #s, nil, 0)
  local b = ffi.new("wchar_t[?]", n + 1)
  k32.sc_MultiByteToWideChar(65001, 0, s, #s, b, n)
  return b
end
local function stat(path)                 -- サイズ, 更新からの秒数, 更新時刻
  local a = ffi.new("uint32_t[9]")
  if k32.sc_GetFileAttributesExW(wide(path), 0, a) == 0 then return nil end
  local t = ffi.new("uint32_t[2]"); k32.sc_GetSystemTimeAsFileTime(t)
  return a[7] * 4294967296 + a[8], ((t[1] - a[6]) * 4294967296 + (t[0] - a[5])) / 1e7, a[6] * 4294967296 + a[5]
end
local function readall(p) local f = io.open(p, "rb"); if not f then return nil end; local s = f:read("*a"); f:close(); return s end
local function writeall(p, s) local f = io.open(p, "wb"); if not f then return false end; f:write(s); f:close(); return true end
local function hash(s)
  local a, b = 5381, 52711
  for i = 1, #s do local c = s:byte(i); a = (a * 33 + c) % 4294967296; b = (b * 31 + c * 7) % 4294967296 end
  return string.format("%08x%08x", a, b)
end
local function hashpixels(p, n)
  local v = ffi.cast("const uint32_t*", p)
  local a, b = 5381, 52711
  for i = 0, n - 1 do local c = v[i]; a = (a * 33 + c) % 4294967296; b = (b * 31 + c * 7) % 4294967296 end
  return string.format("%08x%08x", a, b)
end

---------------------------------------------------------------- プラグインへの受け渡し
local function me(obj) return string.format("%d_%s", tonumber(k32.sc_GetCurrentProcessId()), (tostring(obj.effect_id):gsub("[^%w%-]", "_"))) end      -- このオブジェクトの効果の名札
-- 動画以外は、選ばれている間だけ、今の画を渡す
local function share(obj, P)
  if obj.getinfo("saving") then return end
  local me = me(obj)
  if readall(P.dir .. "cache\\focus.txt") ~= me then return end
  if stat(P.src) ~= obj.w * obj.h * 4 then writeall(P.src, ffi.string(P.pixels, obj.w * obj.h * 4)) end
  local t = string.format("key=%s\nfile=%s\nw=%d\nh=%d\npid=%d\nraw=1\nt0=0\nt1=0\ncur=0\nend\n", P.key, P.src, obj.w, obj.h, tonumber(k32.sc_GetCurrentProcessId()))
  local f = P.dir .. "cache\\eff\\" .. me .. ".txt"
  if readall(f) ~= t then writeall(f, t) end
end

---------------------------------------------------------------- 位置合わせ
-- プラグインが頼んだ時だけ、目印の板を一瞬描く。プレビューのどこに映っているかを、窓の画から読み取るため (sc_place.py)
local function mark(obj, P)
  if obj.getinfo("saving") then return end
  local f = P.dir .. "cache\\mark.txt"
  local size, age = stat(f)
  if not size or size < 3 or age > 4 then return end
  local id, path = (readall(f) or ""):match("^(%S+)\n([^\n]+)")
  if id ~= me(obj) then return end
  local w, h = obj.w, obj.h
  obj.copybuffer("cache:sc_src", "object")
  local ok = obj.load("image", path)
  if ok then obj.copybuffer("cache:sc_mask", "object") end
  obj.copybuffer("object", "cache:sc_src")
  if ok then obj.pixelshader("sc_mark", "object", "cache:sc_mask", { w, h }, "copy", "clamp") end
  return ok
end

---------------------------------------------------------------- 画面
local function note(obj, text, size)
  local w, h = obj.w, obj.h
  obj.copybuffer("cache:sc_src", "object")
  obj.setfont("Yu Gothic UI", max(16, floor(h * (size or 0.036))), 0, 0xffffff)
  obj.load("text", text)
  local mw, mh = obj.w, obj.h
  obj.copybuffer("cache:sc_msg", "object")
  obj.copybuffer("object", "cache:sc_src")
  obj.pixelshader("sc_note", "object", { "object", "cache:sc_msg" }, { w, h, mw, mh })
end

local function mask(obj, P, path)          -- マスク画像を cache:sc_mask に読み、縁を調整する
  local w = obj.w
  obj.copybuffer("cache:sc_src", "object")
  local ok = path == "" or obj.load("image", path)      -- 空なら、何も選ばれていないコマ
  if path == "" then obj.clearbuffer("cache:sc_mask", 16, 16); obj.copybuffer("object", "cache:sc_src"); return true end
  local mw, mh = obj.w, obj.h
  obj.copybuffer("cache:sc_mask", "object")
  obj.copybuffer("object", "cache:sc_src")
  if not ok then return false end
  if P.warp then
    P.warp[1], P.warp[2] = mw, mh
    obj.pixelshader("sc_warp", "cache:sc_mask", "cache:sc_mask", P.warp, "copy", "clamp")
  end
  local k = mw / w
  local g = abs(P.grow) * k
  if g > 0.01 then
    local n = ceil(g / 5)
    for _ = 1, n do obj.pixelshader("sc_grow", "cache:sc_mask", "cache:sc_mask", { mw, mh, g / n, P.grow < 0 and 1 or 0 }) end
  end
  if P.soft > 0 then
    for v = 0, 1 do obj.pixelshader("sc_blur", "cache:sc_mask", "cache:sc_mask", { mw, mh, P.soft * k, v }) end
  end
  return true
end

---------------------------------------------------------------- 動画
local function source_time(obj)            -- オブジェクトの時刻 → 素材の時刻
  local tt = obj.totaltime
  local v0, ve = obj.getvalue(SRC, POS, 0), obj.getvalue(SRC, POS, max(0, tt - 1e-3))
  v0 = tonumber(v0) or 0; ve = tonumber(ve) or v0
  local sp = (tonumber(obj.getvalue(SRC, SPD)) or 100) / 100
  local f
  if abs(ve - v0) > 1e-4 then f = function(t) return tonumber(obj.getvalue(SRC, POS, t)) or v0 end
  else f = function(t) return v0 + t * sp end end
  local a, b = 1e18, -1e18
  for i = 0, 16 do local s = f(tt * i / 16); a = min(a, s); b = max(b, s) end
  return f, max(0, a), max(0, b)
end

local function load_index(path)
  local s = readall(path)
  if not s or #s < 20 or s:sub(1, 4) ~= "SCI1" then return nil end
  local p = ffi.cast("const uint8_t*", s)
  local hd = ffi.new("int32_t[4]"); ffi.copy(hd, p + 4, 16)
  local n, m = hd[0], TW * TH
  if hd[1] ~= TW or hd[2] ~= TH or #s < 20 + n * (8 + m) then return nil end
  local T = { n = n, pts = ffi.new("double[?]", n), th = ffi.new("uint8_t[?]", n * m), mean = ffi.new("double[?]", n), sd = ffi.new("double[?]", n) }
  ffi.copy(T.pts, p + 20, n * 8); ffi.copy(T.th, p + 20 + n * 8, n * m)
  for i = 0, n - 1 do
    local a, b = 0, 0
    for k = i * m, i * m + m - 1 do local v = T.th[k]; a = a + v; b = b + v * v end
    a = a / m; T.mean[i] = a; T.sd[i] = sqrt(max(b / m - a * a, 1e-6))
  end
  return T
end

local function thumb(obj)                   -- 今の画の縮小画像 (0-255 の明るさ)
  obj.clearbuffer("cache:sc_th", TW, TH)
  obj.pixelshader("sc_thumb", "cache:sc_th", "object", { TW, TH }, "copy", "clamp")
  local px, r = ffi.cast("const uint8_t*", (obj.getpixeldata("cache:sc_th", "rgba"))), {}
  for k = 0, TW * TH - 1 do r[k] = px[k * 4] end
  return r
end

local function nearest(T, t)
  local lo, hi = 0, T.n - 1
  while lo < hi do local m = floor((lo + hi) / 2); if T.pts[m] < t - 0.001 then lo = m + 1 else hi = m end end
  if lo > 0 and t - T.pts[lo - 1] < T.pts[lo] - t then lo = lo - 1 end
  return lo
end

local function find_frame(obj, T, t)       -- 実際に映っているコマを画の内容で特定する
  local lo, hi = 0, T.n - 1
  while lo < hi do local m = floor((lo + hi + 1) / 2); if T.pts[m] <= t + 0.001 then lo = m else hi = m - 1 end end
  local guess, m = lo, TW * TH
  local cur, a, b = thumb(obj), 0, 0
  for k = 0, m - 1 do local v = cur[k]; a = a + v; b = b + v * v end
  a = a / m; b = sqrt(max(b / m - a * a, 1e-6))
  if b < 1 then return guess, 1, guess end
  local function ncc(i)
    local s, o, mi = 0, i * m, T.mean[i]
    for k = 0, m - 1 do s = s + (cur[k] - a) * (T.th[o + k] - mi) end
    return s / (m * b * T.sd[i])
  end
  local g0 = ncc(guess)
  local bi, bs = guess, g0
  for d = 1, 4 do for sg = -1, 1, 2 do
    local i = guess + d * sg
    if i >= 0 and i < T.n then local s = ncc(i) - d * 1e-6; if s > bs then bi, bs = i, s end end
  end end
  -- 動きの少ない場面では前後のコマがほとんど同じに見えるので、違いがはっきり半分以下になる時だけ、時刻どおりのコマから変える
  if 1 - bs > (1 - g0) * 0.5 then bi, bs = guess, g0 end
  if bs < 0.99 then                        -- 予想が外れていたら全体から探す (逆再生や特殊な移動)
    for i = 0, T.n - 1 do local s = ncc(i); if s > bs + 0.003 then bi, bs = i, s end end
  end
  return bi, bs, guess
end

---------------------------------------------------------------- 手ブレ補正
-- 上に「ワープ手ブレ補正」が掛かっていれば、映像と同じだけマスクも動かす。戻り値: 映っているコマの時刻, 動かし方 (ws_host.lua が渡す)
local function warped(obj)
  if not global or not obj.getoption then return end
  for k = 1, 30 do
    local ok, n = pcall(obj.getoption, "script_name", -k, true)
    if ok and type(n) == "string" and n:find("ワープ手ブレ補正", 1, true) then
      local s = global["ws_warp_" .. tostring(obj.id) .. "_" .. tostring(obj.frame)]
      if type(s) ~= "string" or #s < 17 * 8 then return end
      local v, c = ffi.new("double[?]", #s / 8), {}
      ffi.copy(v, s, #s)
      for i = 1, #s / 8 - 1 do c[i] = v[i] end
      return v[0], c
    end
  end
end

---------------------------------------------------------------- 本体
local function work(P, t)                  -- 時刻 t を含む、反映済みの作業
  for id, a, b, v in (readall(P.dir .. "work\\" .. P.key .. "\\list.txt") or ""):gmatch("(%x+) (%S+) (%S+) (%d+)") do
    a, b = tonumber(a), tonumber(b)
    if P.pixels or (t >= a - 0.1 and t <= b + 0.1) then return P.dir .. "work\\" .. P.key .. "\\" .. id .. "\\out_" .. v .. "\\" end
  end
end

function H.run(obj, P)
  local w, h = obj.w, obj.h
  if w < 1 or h < 1 or mark(obj, P) then return end
  local file = obj.getvalue(SRC, "ファイル")
  if type(file) == "string" and file ~= "" then
    local size = stat(file)
    if not size then return note(obj, "素材の動画が見つかりません") end
    P.time, P.a, P.b = source_time(obj)
    P.src, P.key = file, string.format("%s_%d", hash(file:lower() .. "|" .. string.format("%.0f", size)), P.no or 1)
  else                                     -- 動画以外は、今の画そのもので見分ける
    local px = obj.getpixeldata("object", "rgba")
    local id = hashpixels(px, w * h)
    P.pixels, P.a, P.b = px, 0, 0
    P.src, P.key = P.dir .. "cache\\raw\\" .. id .. ".rgba", string.format("%s_%dx%d_%d", id, w, h, P.no or 1)
  end
  if P.pixels then share(obj, P) end
  local t, seen = P.time and P.time(obj.time) or 0, nil
  if P.time then
    seen, P.warp = warped(obj)
    t = seen or t
  end
  local d, path = work(P, t), nil
  if d then
    local i = 0
    if P.time then
      local T = index[d] or load_index(d .. "index.bin")
      index[d] = T
      if not T then return end
      local s, g
      if seen then i = nearest(T, seen); s, g = 1, i      -- 手ブレ補正で動いた画は照合できないので、教わった時刻を使う
      else i, s, g = find_frame(obj, T, t) end
      H.debug = { frame = i, score = s, guess = g }
    end
    path = d .. string.format("%06d.png", i)
    if not stat(path) then path = "" end
  end
  local has = path and mask(obj, P, path)
  if has then obj.pixelshader("sc_apply", "object", { "object", "cache:sc_mask" }, { w, h, P.inv and 1 or 0 }, "copy", "clamp") end
  if not has and not obj.getinfo("saving") then
    local id, text = (readall(P.dir .. "cache\\note.txt") or ""):match("^(%S+)\n([^\n]+)")      -- 選ばれている間は、プラグインが今の様子を書いている
    if not P.edit then text = "設定の「プレビューで選ぶ」を入れると、切り抜くものを選べます"
    elseif id ~= me(obj) then text = "タイムラインでこのオブジェクトを選ぶと、ここで切り抜くものを選べます" end
    note(obj, text)
  end
end

return H
