#pragma once
// WebView2 (Windows に入っている組み込みブラウザ) の、使う部分だけの宣言。並びは公式の定義 (1.0.3650) と同じ
#include <windows.h>
#include <atomic>
#define _S(n) virtual HRESULT STDMETHODCALLTYPE n() = 0;
struct WvSettings : IUnknown {
    _S(s3) virtual HRESULT STDMETHODCALLTYPE put_IsScriptEnabled(BOOL) = 0; _S(s5) virtual HRESULT STDMETHODCALLTYPE put_IsWebMessageEnabled(BOOL) = 0;
    _S(s7) virtual HRESULT STDMETHODCALLTYPE put_AreDefaultScriptDialogsEnabled(BOOL) = 0; _S(s9) virtual HRESULT STDMETHODCALLTYPE put_IsStatusBarEnabled(BOOL) = 0;
    _S(s11) virtual HRESULT STDMETHODCALLTYPE put_AreDevToolsEnabled(BOOL) = 0; _S(s13) virtual HRESULT STDMETHODCALLTYPE put_AreDefaultContextMenusEnabled(BOOL) = 0;
    _S(s15) virtual HRESULT STDMETHODCALLTYPE put_AreHostObjectsAllowed(BOOL) = 0; _S(s17) virtual HRESULT STDMETHODCALLTYPE put_IsZoomControlEnabled(BOOL) = 0;
};
struct WvMessageArgs : IUnknown { virtual HRESULT STDMETHODCALLTYPE get_Source(LPWSTR*) = 0; virtual HRESULT STDMETHODCALLTYPE get_Json(LPWSTR*) = 0; virtual HRESULT STDMETHODCALLTYPE TryGetString(LPWSTR*) = 0; };
struct WvView : IUnknown {
    virtual HRESULT STDMETHODCALLTYPE get_Settings(WvSettings**) = 0; virtual HRESULT STDMETHODCALLTYPE get_Source(LPWSTR*) = 0;
    virtual HRESULT STDMETHODCALLTYPE Navigate(LPCWSTR) = 0; virtual HRESULT STDMETHODCALLTYPE NavigateToString(LPCWSTR) = 0;
    _S(v7) _S(v8) _S(v9) _S(v10) _S(v11) _S(v12) _S(v13) _S(v14) _S(v15) _S(v16) _S(v17) _S(v18) _S(v19) _S(v20) _S(v21) _S(v22) _S(v23) _S(v24)
    virtual HRESULT STDMETHODCALLTYPE add_ProcessFailed(IUnknown*, INT64*) = 0; _S(v26) _S(v27) _S(v28) _S(v29) _S(v30) _S(v31)
    virtual HRESULT STDMETHODCALLTYPE PostJson(LPCWSTR) = 0; _S(v33) virtual HRESULT STDMETHODCALLTYPE add_WebMessageReceived(IUnknown*, INT64*) = 0;
};
struct WvController : IUnknown {
    _S(c3) virtual HRESULT STDMETHODCALLTYPE put_IsVisible(BOOL) = 0; _S(c5) virtual HRESULT STDMETHODCALLTYPE put_Bounds(RECT) = 0;
    _S(c7) _S(c8) _S(c9) _S(c10) _S(c11) _S(c12) _S(c13) _S(c14) _S(c15) _S(c16) _S(c17) _S(c18) _S(c19) _S(c20) _S(c21) _S(c22)
    virtual HRESULT STDMETHODCALLTYPE NotifyParentWindowPositionChanged() = 0; virtual HRESULT STDMETHODCALLTYPE Close() = 0; virtual HRESULT STDMETHODCALLTYPE get_View(WvView**) = 0;
};
struct WvColor { BYTE A, R, G, B; };
struct WvController2 : IUnknown { _S(d3) virtual HRESULT STDMETHODCALLTYPE put_DefaultBackgroundColor(WvColor) = 0; };
struct WvEnvironment : IUnknown { virtual HRESULT STDMETHODCALLTYPE CreateController(HWND, IUnknown*) = 0; };
#undef _S
static const IID IID_WvController2 = { 0xc979903e, 0xd4ca, 0x4228, { 0x92, 0xeb, 0x47, 0xee, 0x3f, 0xa9, 0x6e, 0xab } };
static const IID IID_WvOnEnvironment = { 0x4e8a3389, 0xc9d8, 0x4bd2, { 0xb6, 0xb5, 0x12, 0x4f, 0xee, 0x6c, 0xc1, 0x4d } };
static const IID IID_WvOnController = { 0x6c4819f3, 0xc9b7, 0x4260, { 0x81, 0x27, 0xc9, 0xf5, 0xbd, 0xe7, 0xf6, 0x8c } };
static const IID IID_WvOnMessage = { 0x57213f19, 0x00e6, 0x49fa, { 0x8e, 0x07, 0x89, 0x8e, 0xa0, 0x1e, 0xcb, 0xd2 } };
static const IID IID_WvOnProcessFailed = { 0x79e0aea4, 0x990b, 0x42d9, { 0xaa, 0x1d, 0x0f, 0xcc, 0x2e, 0x5b, 0xc7, 0xf1 } };
typedef HRESULT(STDAPICALLTYPE* WvCreate)(PCWSTR, PCWSTR, IUnknown*, IUnknown*);

// 呼び戻しを受ける物: A, B は Invoke の引数
template <class A, class B> struct WvHandler : IUnknown {
    typedef HRESULT (*Fn)(A, B);
    std::atomic<ULONG> n{ 1 }; IID iid; Fn fn;
    WvHandler(const IID& i, Fn f) : iid(i), fn(f) {}
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID r, void** p) override { if (r == IID_IUnknown || r == iid) { *p = this; AddRef(); return S_OK; } *p = nullptr; return E_NOINTERFACE; }
    ULONG STDMETHODCALLTYPE AddRef() override { return ++n; }
    ULONG STDMETHODCALLTYPE Release() override { ULONG r = --n; if (!r) delete this; return r; }
    virtual HRESULT STDMETHODCALLTYPE Invoke(A a, B b) { return fn(a, b); }
};
