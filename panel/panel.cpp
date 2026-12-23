// 選択切り抜き: 「選択切り抜き」を付けたオブジェクトが選ばれたら、再生ウィンドウの場所に、選ぶための画面 (sc_view.html) を出す
// 進行役の画面 (sc_ui.html) は見えない窓で動かす
#define NOMINMAX
#include <windows.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <algorithm>
#include <string>
#include <commctrl.h>
#include <vector>
#include "webview2.h"
#include "sdk/plugin2.h"

static const wchar_t kTitle[] = L"選択切り抜き", kEffect[] = L"選択切り抜き", kMovie[] = L"動画ファイル", kEdit[] = L"プレビューで選ぶ";
enum { WM_REFRESH = WM_APP + 1, WM_SEEK, WM_REDRAW, WM_DONE, WM_REBUILD, WM_MARK, WM_PLACE, WM_HIDE, WM_AGAIN, WM_BADGE, TIMER = 1, T_MARK, T_COVER, T_RING, T_LAYOUT };
static HINSTANCE g_inst; static HWND g_hwnd; static EDIT_HANDLE* g_edit;
static std::atomic<bool> g_posted{ false };
static WvController* g_ctl; static WvView* g_view; static bool g_making, g_failed, g_want; // g_want: 選ばれていて、「プレビューで選ぶ」が入っている
static std::wstring g_dir, g_last, g_error; static int g_port; static DWORD g_launched; static double g_seek; static bool g_seeking;
static INT64 g_focusEffect = -1;
// プレビューに重ねる画面 (sc_view.html)
static HWND g_over; static WvController* g_octl; static WvView* g_oview; static WvEnvironment* g_env; static bool g_overOn, g_marking; static int g_oport;
static HWND g_cover; static RECT g_rect; static std::wstring g_markPath; static int g_layout; static POINT g_down; static uint64_t g_ring, g_known; static std::string g_eff, g_note;

// ---------------------------------------------------------------- 文字とファイル
static std::wstring wide(const std::string& s) { std::wstring w(s.size(), 0); w.resize(MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), w.data(), (int)w.size())); return w; }
static std::string utf8(const std::wstring& w) { std::string s(w.size() * 3, 0); s.resize(WideCharToMultiByte(CP_UTF8, 0, w.data(), (int)w.size(), s.data(), (int)s.size(), nullptr, nullptr)); return s; }
static std::wstring quote(const std::wstring& s) {
    std::wstring r = L"\"";
    for (wchar_t c : s) { if (c == L'"' || c == L'\\') { r += L'\\'; r += c; } else if (c < 32) { wchar_t b[8]; swprintf(b, 8, L"\\u%04x", c); r += b; } else r += c; }
    return r + L"\"";
}
static std::string readall(const std::wstring& p) {
    HANDLE f = CreateFileW(p.c_str(), GENERIC_READ, 7, nullptr, OPEN_EXISTING, 0, nullptr); if (f == INVALID_HANDLE_VALUE) return "";
    char b[4096]; DWORD n = 0; ReadFile(f, b, sizeof(b), &n, nullptr); CloseHandle(f); return std::string(b, n);
}
static void writeall(const std::wstring& p, const std::string& s) { HANDLE f = CreateFileW(p.c_str(), GENERIC_WRITE, 7, nullptr, CREATE_ALWAYS, 0, nullptr); if (f == INVALID_HANDLE_VALUE) return; DWORD n; WriteFile(f, s.data(), (DWORD)s.size(), &n, nullptr); CloseHandle(f); }
static bool attr(const std::wstring& p, WIN32_FILE_ATTRIBUTE_DATA& a) { return GetFileAttributesExW(p.c_str(), GetFileExInfoStandard, &a) != 0; }
static std::string movie_key(const std::string& file) { // sc_main.lua の hash と同じにすること
    WIN32_FILE_ATTRIBUTE_DATA a; if (!attr(wide(file), a)) return "";
    std::string s = file; for (char& c : s) if (c >= 'A' && c <= 'Z') c += 32;
    s += "|" + std::to_string(((uint64_t)a.nFileSizeHigh << 32) + a.nFileSizeLow);
    uint32_t x = 5381, y = 52711; for (unsigned char c : s) { x = x * 33 + c; y = y * 31 + c * 7u; }
    char b[40]; snprintf(b, sizeof(b), "%08x%08x_1", x, y); return b;
}

// ---------------------------------------------------------------- 本体の状態
static bool alive() { __try { g_edit->get_edit_state(); return true; } __except (GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ? EXCEPTION_EXECUTE_HANDLER : EXCEPTION_CONTINUE_SEARCH) { return false; } }
static bool host_ready() { // 起動の途中で尋ねると本体が落ちるので、窓が使えるようになるまで待つ
    static bool ok = false; if (ok || !g_edit) return ok; HWND h = g_edit->get_host_app_window ? g_edit->get_host_app_window() : nullptr;
    return ok = h && IsWindowVisible(h) && IsWindowEnabled(h) && alive();
}

struct Link { // 選ばれているオブジェクト。動画なら、再生位置と素材の時刻の対応も持つ
    int kind = 0, start = 0, end = 0, frame = 0, layer = 0; bool movie = false, linear = true, edit = true; INT64 eff = 0;
    double v0 = 0, speed = 1, fps = 30, t0 = 0, t1 = 0, cur = 0; std::string file; std::wstring name;
    EFFECT_HANDLE hm = nullptr;
    double src(EDIT_SECTION* e, double f) const { double v = v0; if (linear) return v0 + (f - start) / fps * speed; return e->get_effect_track_value(hm, L"再生位置", std::min(f, (double)end), &v) ? v : v0; }
};
static bool read_link(EDIT_SECTION* e, Link& l) {
    EDIT_INFO i{}; g_edit->get_edit_info(&i, sizeof(i)); l.frame = i.frame; l.layer = i.layer; if (i.rate > 0 && i.scale > 0) l.fps = (double)i.rate / i.scale;
    OBJECT_HANDLE o = e->get_focus_object(); if (!o) return true;
    OBJECT_LAYER_FRAME r = e->get_object_layer_frame(o); l.start = r.start; l.end = r.end;
    if (LPCWSTR n = e->get_object_name(o)) l.name = n;
    l.hm = e->find_effect(o, kMovie); l.movie = l.hm != nullptr;
    if (EFFECT_HANDLE f = e->find_effect(o, kEffect)) {
        l.kind = 2; l.eff = e->get_effect_id(f); bool v; if (e->get_effect_check_value(f, kEdit, std::clamp(l.frame, l.start, l.end), &v)) l.edit = v;
    }
    if (!l.movie) return true;
    if (LPCSTR s = e->get_effect_item_value(l.hm, L"ファイル")) l.file = s;
    double v = 0, ve = 0; if (e->get_effect_track_value(l.hm, L"再生位置", r.start, &v)) l.v0 = v;
    if (e->get_effect_track_value(l.hm, L"再生速度", r.start, &v)) l.speed = v / 100;
    l.linear = !e->get_effect_track_value(l.hm, L"再生位置", r.end, &ve) || fabs(ve - l.v0) < 1e-4;
    l.t0 = 1e18; l.t1 = -1e18;
    for (int k = 0; k <= 16; k++) { double s = l.src(e, r.start + (r.end + 1.0 - r.start) * k / 16); l.t0 = std::min(l.t0, s); l.t1 = std::max(l.t1, s); }
    l.t0 = std::max(l.t0, 0.0); l.t1 = std::max(l.t1, 0.0); l.cur = l.src(e, std::clamp(l.frame, l.start, l.end));
    return true;
}
static void redraw_host() { if (host_ready()) g_edit->call_edit_section_param(nullptr, [](void*, EDIT_SECTION* e) { EDIT_INFO i{}; g_edit->get_edit_info(&i, sizeof(i)); e->set_cursor_layer_frame(i.layer, i.frame); }); }

// ---------------------------------------------------------------- プレビューに重ねる
static HWND host_wnd() { return g_edit && g_edit->get_host_app_window ? g_edit->get_host_app_window() : nullptr; }
struct Shot { // 本体の窓の中身を撮る
    HDC dc = nullptr; HBITMAP bmp = nullptr; HGDIOBJ old = nullptr; uint32_t* px = nullptr; int w = 0, h = 0;
    explicit Shot(HWND t) {
        RECT r; if (!t || !GetClientRect(t, &r) || r.right < 8 || r.bottom < 8) return; w = r.right; h = r.bottom;
        BITMAPINFO bi{}; bi.bmiHeader = { sizeof(BITMAPINFOHEADER), w, -h, 1, 32, BI_RGB }; HDC s = GetDC(nullptr); dc = CreateCompatibleDC(s); ReleaseDC(nullptr, s);
        bmp = CreateDIBSection(dc, &bi, DIB_RGB_COLORS, (void**)&px, nullptr, 0); if (!bmp) return; old = SelectObject(dc, bmp);
        if (!PrintWindow(t, dc, 3)) px = nullptr; GdiFlush(); if (px) for (int i = 0; i < w * h; i++) px[i] |= 0xff000000;
    }
    ~Shot() { if (old) SelectObject(dc, old); if (bmp) DeleteObject(bmp); if (dc) DeleteDC(dc); }
};
static uint64_t ring() { // 重ねた所のすぐ外側の画。ここが変わったら、プレビューの配置が変わったとみなす
    Shot s(host_wnd()); if (!s.px) return 0; uint64_t v = 14695981039346656037ull; RECT o = g_rect, i = g_rect; InflateRect(&o, 5, 5); // 枠線と仕切りだけを見る
    for (int y = std::max(0L, o.top); y < std::min((LONG)s.h, o.bottom); y++) for (int x = std::max(0L, o.left); x < std::min((LONG)s.w, o.right); x++) {
        if (x >= i.left && x < i.right && y >= i.top && y < i.bottom) { x = i.right - 1; continue; }
        v = (v ^ (s.px[y * s.w + x] & 0xf0f0f0)) * 1099511628211ull; }
    return v | 1;
}
static void cover_off() { KillTimer(g_hwnd, T_COVER); if (g_cover) { DestroyWindow(g_cover); g_cover = nullptr; } }
static HWND g_badge;
static void cover_on() { // 目印を描いている間は、直前の画で本体を覆い、ちらつきを見せない
    if (g_cover) return; HWND t = host_wnd(); if (!t || IsIconic(t)) return; Shot s(t); if (!s.px) return;
    g_cover = CreateWindowExW(WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW, L"Static", nullptr, WS_POPUP, 0, 0, s.w, s.h, t, nullptr, g_inst, nullptr); if (!g_cover) return;
    POINT p{ 0, 0 }, z{ 0, 0 }; ClientToScreen(t, &p); SIZE n{ s.w, s.h }; BLENDFUNCTION b{ AC_SRC_OVER, 0, 255, AC_SRC_ALPHA };
    UpdateLayeredWindow(g_cover, nullptr, &p, &n, s.dc, &z, 0, &b, ULW_ALPHA); ShowWindow(g_cover, SW_SHOWNOACTIVATE); GdiFlush();
}
static void over_show(bool on) { if (on && g_badge) ShowWindow(g_badge, SW_HIDE); if (g_hwnd) PostMessageW(g_hwnd, WM_BADGE, 0, 0); if (g_over && on != (IsWindowVisible(g_over) != 0)) { ShowWindow(g_over, on ? SW_SHOWNOACTIVATE : SW_HIDE); if (g_octl) g_octl->put_IsVisible(on); } }
static void send(const std::wstring& json);
static void mark_end() { if (!g_marking) return; g_marking = false; KillTimer(g_hwnd, T_MARK); DeleteFileW((g_dir + L"cache\\mark.txt").c_str()); redraw_host(); SetTimer(g_hwnd, T_COVER, 180, nullptr); }
static void mark_begin() { // 目印を描かせる。操作の途中なら、手が離れるまで待つ
    if (!host_ready() || g_edit->get_edit_state() != EDIT_HANDLE::EDIT_STATE_EDIT || g_eff.empty()) { send(L"{\"type\":\"marked\",\"ok\":0}"); return; }
    if ((GetAsyncKeyState(VK_LBUTTON) | GetAsyncKeyState(VK_RBUTTON) | GetAsyncKeyState(VK_MBUTTON)) & 0x8000) { SetTimer(g_hwnd, T_LAYOUT + 1, 60, nullptr); return; }
    if (g_badge) ShowWindow(g_badge, SW_HIDE);
    cover_on(); KillTimer(g_hwnd, T_COVER); over_show(false); g_overOn = false;
    writeall(g_dir + L"cache\\mark.txt", g_eff + "\n" + utf8(g_markPath) + "\n"); g_marking = true; SetTimer(g_hwnd, T_MARK, 3000, nullptr); redraw_host();
    send(L"{\"type\":\"marked\",\"ok\":1}");
}
static void place(RECT r) {
    g_rect = r; g_overOn = true; SetWindowPos(g_over, HWND_TOP, r.left, r.top, r.right - r.left, r.bottom - r.top, SWP_NOACTIVATE);
    if (g_octl) { RECT b{ 0, 0, r.right - r.left, r.bottom - r.top }; g_octl->put_Bounds(b); } over_show(true); mark_end(); send(L"{\"type\":\"marked\",\"ok\":1}"); g_ring = 0; SetTimer(g_hwnd, T_RING, 700, nullptr);
}
static void close_view();
static LRESULT CALLBACK host_proc(HWND h, UINT m, WPARAM w, LPARAM l, UINT_PTR, DWORD_PTR) { // 本体の配置が変わりそうな操作を見張る (処理は本体のまま)
    if (g_hwnd && (g_overOn || g_marking)) {
        if (m == WM_LBUTTONDOWN) g_down = { (short)LOWORD(l), (short)HIWORD(l) };
        else if (m == WM_LBUTTONUP && abs((short)LOWORD(l) - g_down.x) + abs((short)HIWORD(l) - g_down.y) > 4 || m == WM_COMMAND || m == WM_LBUTTONUP) KillTimer(g_hwnd, T_RING), SetTimer(g_hwnd, T_LAYOUT, 350, nullptr);
        else if (m == WM_SIZE || m == WM_MBUTTONUP || m == WM_MOUSEWHEEL && (LOWORD(w) & MK_CONTROL)) { KillTimer(g_hwnd, T_RING); g_ring = 0; SetTimer(g_hwnd, T_LAYOUT, 350, nullptr); }
    }
    if (m == WM_DESTROY && g_hwnd) DestroyWindow(g_hwnd); // 本体が閉じるときに、画面も片付ける
    if (m == WM_NCDESTROY) RemoveWindowSubclass(h, host_proc, 1);
    return DefSubclassProc(h, m, w, l);
}
static void layout_check() { if (g_marking) return; /* 位置を調べている間に動いたら、終わってから見直す */ KillTimer(g_hwnd, T_LAYOUT); if (!g_overOn) return; if (g_ring && ring() == g_ring) return; g_layout++; PostMessageW(g_hwnd, WM_REFRESH, 0, 0); }

static void set_note(const std::wstring& t) { // プレビューに出す案内。まだ重ねられない間だけ見える (sc_main.lua が描く)
    std::string s = t.empty() || g_eff.empty() ? "" : g_eff + "\n" + utf8(t) + "\n"; if (s == g_note) return;
    g_note = s; writeall(g_dir + L"cache\\note.txt", s); PostMessageW(g_hwnd, WM_REDRAW, 0, 0);
}
static void send(const std::wstring& json) { if (g_view) g_view->PostJson(json.c_str()); }
static void server_tick();
static void refresh(bool force = false) {
    if (!host_ready() || g_edit->get_edit_state() == EDIT_HANDLE::EDIT_STATE_SAVE) return;
    Link l; struct P { Link* l; bool ok; } p{ &l, false };
    g_edit->call_read_section_param(&p, [](void* q, EDIT_SECTION* e) { P& p = *(P*)q; p.ok = read_link(e, *p.l); });
    if (!p.ok) return;
    g_want = l.kind == 2 && l.edit; std::string was = g_eff; g_eff = l.kind == 2 ? std::to_string(GetCurrentProcessId()) + "_" + std::to_string(l.eff) : "";
    if (!g_want) set_note(L""); else if (was != g_eff || g_note.empty()) set_note(g_failed ? L"画面を作れません。Microsoft Edge WebView2 ランタイムが入っているか確認してください" : L"切り抜きの準備をしています");
    wchar_t b[400]; std::wstring j = L"{\"type\":\"focus\",\"kind\":" + std::to_wstring(l.kind) + L",\"name\":" + quote(l.name);
    if (l.kind == 2) {
        MEDIA_INFO m{}; int w = 0, h = 0; std::string key;
        if (l.movie) {
            key = movie_key(l.file);
            struct M { const std::wstring f; MEDIA_INFO* m; bool ok; } mm{ wide(l.file), &m, false };
            g_edit->call_read_section_param(&mm, [](void* q, EDIT_SECTION* e) { M& m = *(M*)q; m.ok = e->get_media_info(m.f.c_str(), m.m, sizeof(MEDIA_INFO)); }); if (mm.ok) { w = m.width; h = m.height; }
        }
        RECT hr{}; HWND hw = host_wnd(); GetClientRect(hw, &hr);
        swprintf(b, 400, L",\"hwnd\":%lld,\"edit\":%d,\"in\":%d,\"state\":%d,\"sig\":\"%d|%ld,%ld|", (INT64)(intptr_t)hw, (int)l.edit, l.frame >= l.start && l.frame <= l.end, g_edit->get_edit_state(), g_layout, hr.right, hr.bottom);
        j += b; j += L"\"";
        swprintf(b, 400, L",\"pid\":%lu,\"eff\":\"%lu_%lld\",\"raw\":%d,\"w\":%d,\"h\":%d,\"t0\":%.6f,\"t1\":%.6f,\"cur\":%.6f,\"frame\":%d", GetCurrentProcessId(), GetCurrentProcessId(), l.eff, l.movie ? 0 : 1, w, h, l.t0, l.t1, l.cur, l.frame);
        j += b; j += L",\"key\":" + quote(wide(key)) + L",\"file\":" + quote(wide(l.file));
    }
    j += L"}";
    if (!g_want && (g_overOn || g_marking)) { g_overOn = false; over_show(false); mark_end(); }
    INT64 fe = g_want && !l.movie ? l.eff : 0;
    if (fe != g_focusEffect) { // 動画以外は、効果に今の画を渡してもらう
        g_focusEffect = fe; writeall(g_dir + L"cache\\focus.txt", fe ? std::to_string(GetCurrentProcessId()) + "_" + std::to_string(fe) : "");
        if (fe) PostMessageW(g_hwnd, WM_REDRAW, 0, 0);
    }
    if (g_view && (force || j != g_last)) { g_last = j; send(j); }
    if (g_want) server_tick();
}

// ---------------------------------------------------------------- 裏で切り抜いている間の表示
// 選ぶ画面が出ていない間も、動いていることが分かるように、再生ウィンドウの左上に進み具合と「中止」を出す
static std::wstring g_job; static std::string g_jobFile; static int g_jobScene; static DWORD g_gone, g_scan;
static int scene_now() { EDIT_INFO i{}; g_edit->get_edit_info(&i, sizeof(i)); return i.scene_id; }
static void badge_update() {
    bool on = !g_job.empty() && !g_overOn && !g_marking && g_rect.right > g_rect.left && host_ready() && g_edit->get_edit_state() != EDIT_HANDLE::EDIT_STATE_SAVE;
    if (!on) { if (g_badge && IsWindowVisible(g_badge)) ShowWindow(g_badge, SW_HIDE); return; }
    HWND t = host_wnd(); UINT dpi = GetDpiForWindow(t); int w = MulDiv(236, dpi, 96), h = MulDiv(28, dpi, 96), m = MulDiv(8, dpi, 96); RECT c; GetClientRect(t, &c);
    if (!g_badge) g_badge = CreateWindowExW(WS_EX_NOACTIVATE, L"SelectCutoutPanel", nullptr, WS_CHILD | WS_CLIPSIBLINGS, 0, 0, w, h, t, nullptr, g_inst, nullptr); if (!g_badge) return;
    int x = std::max(0L, std::min(g_rect.left + m, c.right - w)), y = std::max(0L, std::min(g_rect.top + m, c.bottom - h)); static int px, py; bool vis = IsWindowVisible(g_badge) != 0;
    if (!vis || x != px || y != py) { px = x; py = y; SetWindowPos(g_badge, HWND_TOP, x, y, w, h, SWP_NOACTIVATE | SWP_SHOWWINDOW); }
    static std::wstring last; if (!vis || last != g_job) { last = g_job; InvalidateRect(g_badge, nullptr, FALSE); }
}
static RECT badge_button(HWND h) { RECT r; GetClientRect(h, &r); r.left = r.right - MulDiv(52, GetDpiForWindow(h), 96); InflateRect(&r, -3, -3); return r; }
static LRESULT badge_proc(HWND h, UINT m, WPARAM w, LPARAM l) {
    if (m == WM_PAINT) {
        PAINTSTRUCT ps; HDC dc = BeginPaint(h, &ps); RECT r, b = badge_button(h); GetClientRect(h, &r); UINT dpi = GetDpiForWindow(h);
        HBRUSH bg = CreateSolidBrush(RGB(0x15, 0x17, 0x1b)), bt = CreateSolidBrush(RGB(0x3a, 0x3f, 0x48)); FillRect(dc, &r, bg); FillRect(dc, &b, bt); DeleteObject(bg); DeleteObject(bt);
        HFONT f = CreateFontW(-MulDiv(13, dpi, 96), 0, 0, 0, FW_NORMAL, 0, 0, 0, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Yu Gothic UI"); HGDIOBJ o = SelectObject(dc, f); SetBkMode(dc, TRANSPARENT); SetTextColor(dc, RGB(0xe8, 0xea, 0xee));
        std::wstring t = L"裏で切り抜き中　" + g_job; r.left += MulDiv(10, dpi, 96); DrawTextW(dc, t.c_str(), -1, &r, DT_SINGLELINE | DT_VCENTER); DrawTextW(dc, L"中止", -1, &b, DT_SINGLELINE | DT_VCENTER | DT_CENTER);
        SelectObject(dc, o); DeleteObject(f); EndPaint(h, &ps); return 0;
    }
    if (m == WM_ERASEBKGND) return 1; if (m == WM_MOUSEACTIVATE) return MA_NOACTIVATE;
    if (m == WM_SETCURSOR) { SetCursor(LoadCursorW(nullptr, IDC_ARROW)); return 1; }
    if (m == WM_LBUTTONUP) { POINT p{ (short)LOWORD(l), (short)HIWORD(l) }; RECT b = badge_button(h); if (PtInRect(&b, p)) send(L"{\"type\":\"halt\"}"); return 0; }
    return DefWindowProcW(h, m, w, l);
}
static bool still_used() { // 切り抜いている動画に「選択切り抜き」が付いたオブジェクトが、今のシーンにまだあるか
    struct S { int layers; bool found; } s{ 0, false }; EDIT_INFO i{}; g_edit->get_edit_info(&i, sizeof(i)); s.layers = i.layer_max;
    if (!g_edit->call_read_section_param(&s, [](void* q, EDIT_SECTION* e) {
        S& s = *(S*)q;
        for (int l = 0; l <= s.layers; l++) for (int f = 0;;) {
            OBJECT_HANDLE o = e->find_object(l, f); if (!o) break; int end = e->get_object_layer_frame(o).end; if (end < f) break; f = end + 1;
            if (!e->find_effect(o, kEffect)) continue; EFFECT_HANDLE m = e->find_effect(o, kMovie); LPCSTR p = m ? e->get_effect_item_value(m, L"ファイル") : nullptr;
            if (g_jobFile.empty() ? !m : p && g_jobFile == p) { s.found = true; return; }
        } })) return true; // 調べられない間は、あるものとする
    return s.found;
}
static void job_tick() { // フィルタやオブジェクトが消されていたら、裏の処理を止める。切り取って貼り直す間は待つ
    badge_update(); if (g_job.empty() || !host_ready() || g_edit->get_edit_state() != EDIT_HANDLE::EDIT_STATE_EDIT) { g_gone = 0; return; }
    DWORD t = GetTickCount(); if (t - g_scan < 500) return; g_scan = t;
    if (scene_now() != g_jobScene || still_used()) { g_gone = 0; return; }
    if (!g_gone) g_gone = t ? t : 1; else if (t - g_gone > 1500) { g_gone = 0; send(L"{\"type\":\"halt\"}"); }
}

// ---------------------------------------------------------------- 常駐プログラム
static void report(const std::wstring& t) { if (t == g_error) return; g_error = t; set_note(t); }
static int server_port() {
    WIN32_FILE_ATTRIBUTE_DATA a; std::wstring p = g_dir + L"cache\\server.txt"; if (!attr(p, a)) return 0;
    FILETIME n; GetSystemTimeAsFileTime(&n); ULARGE_INTEGER x{ n.dwLowDateTime, n.dwHighDateTime }, y{ a.ftLastWriteTime.dwLowDateTime, a.ftLastWriteTime.dwHighDateTime };
    return (LONGLONG)(x.QuadPart - y.QuadPart) < 50000000 ? atoi(readall(p).c_str()) : 0;
}
static std::wstring python() { // python_path.txt があればその Python、なければ初回の準備で取り込んだもの
    WIN32_FILE_ATTRIBUTE_DATA a; std::string s = readall(g_dir + L"python_path.txt"); while (!s.empty() && (unsigned char)s.back() <= 32) s.pop_back();
    if (!s.empty() && attr(wide(s), a)) return wide(s);
    std::wstring v = g_dir + L"env\\venv\\Scripts\\python.exe"; return attr(g_dir + L"env\\ok.txt", a) && attr(v, a) ? v : L"";
}
static bool setup_tick() { // 動かすための部品がそろっていれば true。なければ一度だけ尋ねて取り込む
    static HANDLE proc = nullptr, job = nullptr; static int state = 0; // 0: まだ尋ねていない 1: 尋ねている 2: 取り込み中 3: 断られた 4: 失敗
    if (state == 1) return false;
    if (!python().empty()) { if (state) { state = 0; set_note(L"切り抜きの準備をしています"); } return true; } // 後片付けは待たない
    static bool was = false; if (!g_want) { was = false; return false; } if (!was) { was = true; if (state > 2) state = 0; } // 「プレビューで選ぶ」を入れ直したら、もう一度尋ねる
    if (state == 0) {
        state = 1; set_note(L"初回の準備が要ります");
        int r = MessageBoxW(host_wnd(), L"「選択切り抜き」を使うには、初回だけ準備が要ります。\n\n・NVIDIA製GPU（GTX 16 / RTX 20 以降）が必要です\n・Python とAIを、公式の配布元から取り込みます\n・ダウンロードは約3.6GB、空き容量は約9GB\n・取り込み先は SelectCutout フォルダの中だけです\n\n準備の間も、編集は続けられます。始めますか？", kTitle, MB_YESNO | MB_ICONINFORMATION);
        if (r != IDYES) { state = 3; return false; }
        CreateDirectoryW((g_dir + L"cache").c_str(), nullptr); DeleteFileW((g_dir + L"cache\\setup.txt").c_str());
        wchar_t sys[MAX_PATH]; GetSystemDirectoryW(sys, MAX_PATH);
        std::wstring cmd = L"\"" + std::wstring(sys) + L"\\WindowsPowerShell\\v1.0\\powershell.exe\" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File \"" + g_dir + L"sc_setup.ps1\"";
        STARTUPINFOW si{ sizeof(si) }; PROCESS_INFORMATION pi{}; state = 4;
        if (!job) { job = CreateJobObjectW(nullptr, nullptr); JOBOBJECT_EXTENDED_LIMIT_INFORMATION x{}; x.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; SetInformationJobObject(job, JobObjectExtendedLimitInformation, &x, sizeof(x)); } // 本体を閉じたら一緒に止める
        if (CreateProcessW(nullptr, cmd.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW | CREATE_SUSPENDED | BELOW_NORMAL_PRIORITY_CLASS, nullptr, g_dir.c_str(), &si, &pi)) { AssignProcessToJobObject(job, pi.hProcess); ResumeThread(pi.hThread); CloseHandle(pi.hThread); proc = pi.hProcess; state = 2; }
        return false;
    }
    if (state == 2) {
        DWORD code = STILL_ACTIVE; GetExitCodeProcess(proc, &code); std::wstring t = wide(readall(g_dir + L"cache\\setup.txt"));
        if (code == STILL_ACTIVE) { if (!t.empty()) set_note(t); return false; }
        if (code == 3) { set_note(L"別の AviUtl2 で、初回の準備をしています"); return false; } // 相手が終われば python() が見つける
        CloseHandle(proc); proc = nullptr; if (code == 0) { state = 0; set_note(L"切り抜きの準備をしています"); return true; }
        state = 4; return false;
    }
    if (state == 3) set_note(L"初回の準備が要ります。設定の「プレビューで選ぶ」を入れ直すと始められます");
    else { std::wstring t = wide(readall(g_dir + L"cache\\setup.txt")); if (t.empty() || t.compare(0, 6, L"初回の準備: ", 6) == 0) t = L"準備できませんでした"; set_note(t.compare(0, 5, L"このPCで") == 0 ? t : t + L"。「プレビューで選ぶ」を入れ直すと、続きから始めます"); }
    return false;
}
static void server_tick() { // 動いていれば画面をつなぎ、動いていなければ起動する
    if (!g_view || !g_want || python().empty()) return;
    int port = server_port();
    if (port && g_oview && port != g_oport) { g_oport = port; g_oview->Navigate((L"http://127.0.0.1:" + std::to_wstring(port) + L"/view").c_str()); }
    if (port) { if (port != g_port) { g_port = port; g_error.clear(); g_view->Navigate((L"http://127.0.0.1:" + std::to_wstring(port) + L"/").c_str()); } return; }
    if (g_launched && GetTickCount() - g_launched < 20000) return;
    if (g_launched && !g_port && GetTickCount() - g_launched < 60000) report(L"切り抜きのプログラムを起動できません。SelectCutout\\cache\\engine.log を確かめてください。");
    g_launched = GetTickCount(); g_port = 0;
    std::wstring py = python(); if (py.empty()) return;
    std::wstring cmd = L"\"" + py + L"\" \"" + g_dir + L"sc_server.py\" --pid " + std::to_wstring(GetCurrentProcessId());
    STARTUPINFOW si{ sizeof(si) }; PROCESS_INFORMATION pi{};
    if (!CreateProcessW(nullptr, cmd.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS, nullptr, g_dir.c_str(), &si, &pi)) { report(L"切り抜きのプログラムを起動できません。"); return; }
    CloseHandle(pi.hThread); CloseHandle(pi.hProcess);
}

// ---------------------------------------------------------------- 画面
static HRESULT on_message(WvView*, WvMessageArgs* a) {
    LPWSTR s = nullptr; if (FAILED(a->TryGetString(&s)) || !s) return S_OK;
    std::wstring m = s; CoTaskMemFree(s);
    // 本体への操作は、ブラウザの処理を抜けてから行う
    if (m == L"hello") { g_last.clear(); PostMessageW(g_hwnd, WM_REFRESH, 1, 0); }
    else if (m == L"start") { g_port = 0; }
    else if (m == L"done") PostMessageW(g_hwnd, WM_DONE, 0, 0);
    else if (m.compare(0, 5, L"note:") == 0) set_note(m.substr(5));
    else if (m.compare(0, 4, L"job:") == 0) { size_t k = m.find(L'|'); bool was = !g_job.empty(); g_job = m.substr(4, k == std::wstring::npos ? k : k - 4); g_jobFile = k == std::wstring::npos ? "" : utf8(m.substr(k + 1)); if (!was && !g_job.empty() && host_ready()) { g_jobScene = scene_now(); g_gone = 0; } PostMessageW(g_hwnd, WM_BADGE, 0, 0); }
    else if (m == L"redraw") PostMessageW(g_hwnd, WM_REDRAW, 0, 0);
    else if (m.compare(0, 5, L"mark:") == 0) { g_markPath = m.substr(5); PostMessageW(g_hwnd, WM_MARK, 0, 0); }
    else if (m.compare(0, 6, L"place:") == 0) { RECT r{}; if (swscanf_s(m.c_str() + 6, L"%ld,%ld,%ld,%ld", &r.left, &r.top, &r.right, &r.bottom) == 4 && r.right > r.left && r.bottom > r.top) { g_rect = r; PostMessageW(g_hwnd, WM_PLACE, 0, 0); } }
    else if (m == L"unmark") PostMessageW(g_hwnd, WM_PLACE, 1, 0);
    else if (m == L"hide") PostMessageW(g_hwnd, WM_HIDE, 0, 0);
    else if (m == L"again") PostMessageW(g_hwnd, WM_AGAIN, 0, 0);
    else if (m.compare(0, 5, L"seek:") == 0) { g_seek = _wtof(m.c_str() + 5); if (!g_seeking) { g_seeking = true; PostMessageW(g_hwnd, WM_SEEK, 0, 0); } }
    return S_OK;
}
static HRESULT on_controller(HRESULT hr, WvController* c) {
    g_making = false; if (FAILED(hr) || !c || !g_hwnd) { g_failed = true; PostMessageW(g_hwnd, WM_REFRESH, 1, 0); return S_OK; }
    c->AddRef(); g_ctl = c;
    WvController2* c2; if (SUCCEEDED(c->QueryInterface(IID_WvController2, (void**)&c2))) { c2->put_DefaultBackgroundColor({ 255, 0x15, 0x17, 0x1b }); c2->Release(); }
    if (FAILED(c->get_View(&g_view)) || !g_view) { g_failed = true; return S_OK; }
    WvSettings* s; if (SUCCEEDED(g_view->get_Settings(&s))) { s->put_AreDevToolsEnabled(FALSE); s->put_AreDefaultContextMenusEnabled(FALSE); s->put_IsStatusBarEnabled(FALSE); s->put_IsZoomControlEnabled(FALSE); s->put_AreHostObjectsAllowed(FALSE); s->Release(); }
    INT64 t; auto h = new WvHandler<WvView*, WvMessageArgs*>(IID_WvOnMessage, on_message); g_view->add_WebMessageReceived(h, &t); h->Release();
    auto f = new WvHandler<WvView*, IUnknown*>(IID_WvOnProcessFailed, [](WvView*, IUnknown*) -> HRESULT { PostMessageW(g_hwnd, WM_REBUILD, 0, 0); return S_OK; }); g_view->add_ProcessFailed(f, &t); f->Release();
    g_ctl->put_IsVisible(TRUE); g_port = 0; server_tick(); // 見えない窓の中だが、時計を止めさせないため「見えている」ことにする
    return S_OK;
}
static HRESULT on_overlay(HRESULT hr, WvController* c) {
    if (FAILED(hr) || !c || !g_over) return S_OK;
    c->AddRef(); g_octl = c; if (FAILED(c->get_View(&g_oview)) || !g_oview) return S_OK;
    WvController2* c2; if (SUCCEEDED(c->QueryInterface(IID_WvController2, (void**)&c2))) { c2->put_DefaultBackgroundColor({ 255, 0x15, 0x17, 0x1b }); c2->Release(); }
    WvSettings* s; if (SUCCEEDED(g_oview->get_Settings(&s))) { s->put_AreDevToolsEnabled(FALSE); s->put_AreDefaultContextMenusEnabled(FALSE); s->put_IsStatusBarEnabled(FALSE); s->put_IsZoomControlEnabled(FALSE); s->put_AreHostObjectsAllowed(FALSE); s->Release(); }
    INT64 t; auto h = new WvHandler<WvView*, WvMessageArgs*>(IID_WvOnMessage, on_message); g_oview->add_WebMessageReceived(h, &t); h->Release();
    auto f = new WvHandler<WvView*, IUnknown*>(IID_WvOnProcessFailed, [](WvView*, IUnknown*) -> HRESULT { PostMessageW(g_hwnd, WM_REBUILD, 0, 0); return S_OK; }); g_oview->add_ProcessFailed(f, &t); f->Release();
    RECT r{ 0, 0, 640, 360 }; g_octl->put_Bounds(r); g_octl->put_IsVisible(g_overOn); g_oport = 0;
    return S_OK;
}
static void make_overlay() { // パネルの画面ができてから作る
    if (g_over || !g_env || !g_view) return; HWND t = host_wnd(); if (!t) return;
    g_over = CreateWindowExW(0, L"SelectCutoutPanel", nullptr, WS_CHILD | WS_CLIPCHILDREN | WS_CLIPSIBLINGS, 0, 0, 640, 360, t, nullptr, g_inst, nullptr); if (!g_over) return;
    auto c = new WvHandler<HRESULT, WvController*>(IID_WvOnController, on_overlay); g_env->CreateController(g_over, c); c->Release();
}
static void make_view() {
    if (g_making || g_ctl || g_failed) return; HWND t = host_wnd(); if (!t) return; SetWindowSubclass(t, host_proc, 1, 0);
    static WvCreate create = nullptr;
    if (!create) { HMODULE m = LoadLibraryW((g_dir + L"WebView2Loader.dll").c_str()); if (m) create = (WvCreate)GetProcAddress(m, "CreateCoreWebView2EnvironmentWithOptions"); }
    if (!create) { g_failed = true; PostMessageW(g_hwnd, WM_REFRESH, 1, 0); return; }
    CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED); // 本体が済ませていれば何も変わらない
    CreateDirectoryW((g_dir + L"cache").c_str(), nullptr); g_making = true;
    auto h = new WvHandler<HRESULT, WvEnvironment*>(IID_WvOnEnvironment, [](HRESULT hr, WvEnvironment* e) -> HRESULT {
        if (FAILED(hr) || !e || !g_hwnd) { g_making = false; g_failed = true; PostMessageW(g_hwnd, WM_REFRESH, 1, 0); return S_OK; }
        e->AddRef(); if (g_env) g_env->Release(); g_env = e;
        auto c = new WvHandler<HRESULT, WvController*>(IID_WvOnController, on_controller); if (FAILED(e->CreateController(g_hwnd, c))) { g_making = false; g_failed = true; } c->Release(); return S_OK; });
    if (FAILED(create(nullptr, (g_dir + L"cache\\webview").c_str(), nullptr, h))) { g_making = false; g_failed = true; PostMessageW(g_hwnd, WM_REFRESH, 1, 0); }
    h->Release();
}
static void close_view() {
    g_job.clear(); if (g_badge) { HWND b = g_badge; g_badge = nullptr; DestroyWindow(b); }
    mark_end(); cover_off(); g_overOn = false; if (g_octl) g_octl->Close(); if (g_oview) { g_oview->Release(); g_oview = nullptr; } if (g_octl) { g_octl->Release(); g_octl = nullptr; } g_oport = 0;
    if (g_over) { HWND o = g_over; g_over = nullptr; DestroyWindow(o); } if (g_env) { g_env->Release(); g_env = nullptr; }
    if (g_ctl) g_ctl->Close(); if (g_view) { g_view->Release(); g_view = nullptr; } if (g_ctl) { g_ctl->Release(); g_ctl = nullptr; } g_last.clear(); g_port = 0; }

static void edit_off() { // 完了: 設定の「プレビューで選ぶ」を切り、結果を見せる
    if (!host_ready() || g_edit->get_edit_state() != EDIT_HANDLE::EDIT_STATE_EDIT) return;
    g_edit->call_edit_section_param(nullptr, [](void*, EDIT_SECTION* e) { OBJECT_HANDLE o = e->get_focus_object(); if (EFFECT_HANDLE f = o ? e->find_effect(o, kEffect) : nullptr) e->set_effect_item_value(f, kEdit, "0"); });
    if (HWND t = host_wnd()) SetFocus(t); refresh(); redraw_host();
}
static void seek_host() {
    g_seeking = false; if (!host_ready() || g_edit->get_edit_state() != EDIT_HANDLE::EDIT_STATE_EDIT) return;
    g_edit->call_edit_section_param(nullptr, [](void*, EDIT_SECTION* e) {
        Link l; read_link(e, l); if (l.kind != 2 || !l.movie) return; int f = l.start;
        if (l.linear) { if (fabs(l.speed) < 1e-6) return; double x = (g_seek - l.v0) / l.speed * l.fps; f = l.start + (int)(l.speed > 0 ? ceil(x - 1e-6) : floor(x + 1e-6)); } // 指定のコマが始まった直後の位置。切り捨てると1コマ手前が映る
        else { double best = 1e18; for (int k = l.start; k <= l.end; k++) { double d = l.src(e, k) - g_seek; if (d < 0) d = 1 - d; if (d < best) { best = d; f = k; } } }
        f = std::clamp(f, l.start, l.end); if (f != l.frame) e->set_cursor_layer_frame(l.layer, f); });
}

static LRESULT CALLBACK wnd_proc(HWND h, UINT m, WPARAM w, LPARAM l) {
    if (h == g_badge && g_badge) return badge_proc(h, m, w, l);
    if (h != g_hwnd) return DefWindowProcW(h, m, w, l); // 重ねる窓は、画面の入れ物になるだけ
    switch (m) {
    case WM_REFRESH: if (!w) g_posted = false; refresh(w != 0); return 0;
    case WM_SEEK: seek_host(); return 0;
    case WM_REDRAW: redraw_host(); return 0;
    case WM_BADGE: badge_update(); return 0;
    case WM_DONE: edit_off(); return 0;
    case WM_REBUILD: close_view(); return 0;
    case WM_MARK: mark_begin(); return 0;
    case WM_PLACE: if (w || !g_over || !g_octl) { g_overOn = false; over_show(false); mark_end(); } else place(g_rect); return 0;
    case WM_HIDE: g_overOn = false; over_show(false); mark_end(); return 0;
    case WM_AGAIN: if (g_known && g_over && g_octl && ring() == g_known) place(g_rect); else { g_known = 0; send(L"{\"type\":\"stale\"}"); } return 0; // 前と同じ場所にあるなら、そのまま出す
    case WM_TIMER: {
        if (w == T_MARK) { mark_end(); return 0; } if (w == T_COVER) { cover_off(); return 0; } if (w == T_LAYOUT) { layout_check(); return 0; }
        if (w == T_LAYOUT + 1) { KillTimer(h, w); mark_begin(); return 0; } if (w == T_RING) { KillTimer(h, w); if (g_overOn && !g_marking) g_known = g_ring = ring(); return 0; }
        static bool first = true; if (!host_ready()) return 0; if (first) { first = false; refresh(); }
        job_tick();
        if (setup_tick() && g_want) { if (!g_ctl) make_view(); else make_overlay(); server_tick();
            static LONG cw, ch; RECT a{}; GetClientRect(host_wnd(), &a); if (cw != a.right || ch != a.bottom) { cw = a.right; ch = a.bottom; refresh(); } }
        return 0;
    }
    case WM_DESTROY: KillTimer(h, TIMER); close_view(); g_hwnd = nullptr; return 0;
    }
    return DefWindowProcW(h, m, w, l);
}

// ---------------------------------------------------------------- プラグインの登録
#define EXPORT extern "C" __declspec(dllexport)
static COMMON_PLUGIN_TABLE g_table = { kTitle, L"選択切り抜き v2.4.3" };
EXPORT COMMON_PLUGIN_TABLE* GetCommonPluginTable() { return &g_table; }
EXPORT DWORD RequiredVersion() { return 2012300; }
EXPORT void RegisterPlugin(HOST_APP_TABLE* host) {
    wchar_t p[MAX_PATH * 2]; DWORD n = GetEnvironmentVariableW(L"SELECTCUTOUT_DIR", p, _countof(p)); // 動作確認用
    if (n && n < _countof(p)) g_dir = p; else { GetModuleFileNameW(g_inst, p, _countof(p)); g_dir = p; for (int k = 0; k < 2; k++) g_dir.resize(g_dir.find_last_of(L'\\')); g_dir += L"\\Script\\SelectCutout\\"; }
    CreateDirectoryW((g_dir + L"cache").c_str(), nullptr); // 入れた直後は、まだ無い
    DeleteFileW((g_dir + L"cache\\mark.txt").c_str()); DeleteFileW((g_dir + L"cache\\note.txt").c_str()); WNDCLASSEXW wc{ sizeof(wc) }; wc.lpszClassName = L"SelectCutoutPanel"; wc.lpfnWndProc = wnd_proc; wc.hInstance = g_inst; wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
    if (!RegisterClassExW(&wc)) return;
    g_edit = host->create_edit_handle();
    g_hwnd = CreateWindowExW(0, wc.lpszClassName, kTitle, WS_POPUP | WS_CLIPCHILDREN, 0, 0, 320, 200, nullptr, nullptr, g_inst, nullptr); if (!g_hwnd) return;
    // イベントは別スレッドから届くので、窓に知らせるだけにする
    for (EVENT_TYPE t : { EVENT_TYPE::UPDATE_OBJECT, EVENT_TYPE::CHANGE_EDIT_FRAME, EVENT_TYPE::CHANGE_EDIT_SCENE, EVENT_TYPE::CHANGE_FOCUS_OBJECT, EVENT_TYPE::CHANGE_EDIT_STATE })
        host->register_event_listener(t, nullptr, [](void*) { if (g_hwnd && !g_posted.exchange(true)) PostMessageW(g_hwnd, WM_REFRESH, 0, 0); });
    SetTimer(g_hwnd, TIMER, 300, nullptr);
}
BOOL WINAPI DllMain(HINSTANCE h, DWORD reason, LPVOID) { if (reason == DLL_PROCESS_ATTACH) { g_inst = h; DisableThreadLibraryCalls(h); } return TRUE; }
