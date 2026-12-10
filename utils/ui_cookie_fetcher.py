import sys
import time
import json
import threading
from http.cookies import SimpleCookie

import webview

# 登录后才会出现的会话类 cookie，用它判断"是否真的登录成功"
LOGIN_KEYS = {"sessionid", "sessionid_ss", "sid_tt", "sid_guard"}
# 抖音门禁签名必需（UIFID_TEMP 优先，其次 UIFID）；缺了会 403 Blocked by ArgusSecurityPlugin
SIGN_KEYS = {"UIFID_TEMP", "UIFID"}
# verifyFp 相关
FP_KEYS = {"s_v_web_id"}
# 基础风控字段，缺失会导致部分接口异常
BASE_KEYS = {"msToken", "ttwid", "odin_tt", "passport_csrf_token"}

# 登录已确认、但一直没等到 UIFID 时的兜底等待时长（秒）
SIGN_WAIT_SECONDS = 25

# 供主线程（窗口关闭后）复用：poll 线程持续写入
_state = {"results": {}, "printed": False}
_lock = threading.Lock()


def _extract_cookies(raw):
    """
    把 pywebview 各版本 / 各平台的返回值统一成 {name: value}。

    - pywebview 6.x Windows(EdgeChromium) 返回 list[SimpleCookie]，
      每个元素形如 {'ttwid': '<Morsel value=...>'}，用 .get('name') 永远取不到东西。
    - 某些平台/旧版本返回 list[dict]，形如 {'name': 'ttwid', 'value': '...'}。
    - 也可能返回 Cookie / Morsel 对象。
    """
    out = {}
    for item in raw or []:
        # A. SimpleCookie / dict 两种形态
        if isinstance(item, dict):
            # A1. {'name': .., 'value': ..}
            if ('name' in item or 'key' in item) and 'value' in item:
                name = item.get('name') or item.get('key')
                value = item.get('value')
                if name and value:
                    out[str(name)] = str(value)
                continue
            # A2. {真实cookie名: Morsel}（SimpleCookie 就是这种）
            for cname, morsel in item.items():
                value = getattr(morsel, 'value', morsel)
                if cname and value:
                    out[str(cname)] = str(value)
            continue

        # B. Cookie / Morsel 对象
        name = getattr(item, 'name', None) or getattr(item, 'key', None)
        value = getattr(item, 'value', None)
        if name and value:
            out[str(name)] = str(value)
    return out


def _emit(warn=None):
    """输出去重：只允许打印一次结果 JSON 到 stdout。"""
    with _lock:
        if _state["printed"]:
            return False
        _state["printed"] = True

    results = _state["results"]
    if warn:
        print(f"[WARN] {warn}", file=sys.stderr, flush=True)
    names = sorted(results)
    print(
        f"[INFO] 输出 {len(names)} 个 cookie: {names}",
        file=sys.stderr,
        flush=True,
    )
    print(json.dumps(results, ensure_ascii=False), flush=True)
    return True


def poll_cookies(window):
    """
    后台轮询抓取 Cookie：确认登录且拿到签名材料后自动返回并关闭窗口。
    注意：这里不做字段白名单过滤，抖音改名/加字段时也不会漏抓。
    """
    time.sleep(2)
    seen_names = set()
    ready_since = None
    last_err = None

    while True:
        if _state["printed"]:
            return

        try:
            got = _extract_cookies(window.get_cookies())
            if got:
                _state["results"].update(got)

            names = set(_state["results"])
            if names != seen_names:
                seen_names = names
                print(
                    f"[INFO] 已捕获 {len(names)} 个 cookie: {sorted(names)}",
                    file=sys.stderr,
                    flush=True,
                )

            logged_in = bool(names & LOGIN_KEYS)
            has_sign = bool(names & SIGN_KEYS)

            if logged_in:
                if ready_since is None:
                    ready_since = time.time()
                    print("[INFO] 检测到登录态，等待风控字段...", file=sys.stderr, flush=True)

                waited = time.time() - ready_since
                if has_sign or waited >= SIGN_WAIT_SECONDS:
                    warn = None
                    if not has_sign:
                        warn = (
                            "未捕获 UIFID_TEMP/UIFID，抖音门禁可能仍会拦截下载；"
                            "建议在授权窗口里随便点开一个视频再重新授权。"
                        )
                    missing = sorted((BASE_KEYS | SIGN_KEYS | FP_KEYS) - names)
                    if missing:
                        print(f"[WARN] 缺少字段: {missing}", file=sys.stderr, flush=True)

                    if _emit(warn=warn):
                        try:
                            window.evaluate_js(
                                "document.body.innerHTML = '<h1 style=\"display:flex;"
                                "justify-content:center;align-items:center;height:100vh;"
                                "color:green;font-family:sans-serif;\">授权成功，请回到主界面继续！"
                                "(窗口自动关闭中...)</h1>';"
                            )
                        except Exception:
                            pass
                        time.sleep(1.5)
                        window.destroy()
                    return

        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            if msg != last_err:
                last_err = msg
                print(f"[WARN] 读取 cookie 异常（页面加载完成前属正常）: {msg}", file=sys.stderr, flush=True)

        time.sleep(1)


def on_closed():
    pass


def main():
    window = webview.create_window(
        "安全网页授权 - 抖音 (请扫码登录，登录成功自动关闭)",
        "https://www.douyin.com/",
        width=1100,
        height=700,
    )
    window.events.closed += on_closed

    t = threading.Thread(target=poll_cookies, args=(window,), daemon=True)
    t.start()

    try:
        webview.start(private_mode=False)
    except Exception as e:
        print(json.dumps({"error": str(e)}), flush=True)
        return

    # 用户手动关闭窗口：只要已经抓到内容就照常输出，不要把登录成果丢掉
    if not _state["printed"]:
        names = set(_state["results"])
        if not names:
            print("[WARN] 未捕获任何 cookie（可能未完成登录）。", file=sys.stderr, flush=True)
        else:
            if not (names & LOGIN_KEYS):
                print(
                    "[WARN] 未检测到 sessionid/sid_guard，登录可能未完成。",
                    file=sys.stderr,
                    flush=True,
                )
            if not (names & SIGN_KEYS):
                print(
                    "[WARN] 未捕获 UIFID_TEMP/UIFID，下载仍可能被门禁拦截。",
                    file=sys.stderr,
                    flush=True,
                )
            _emit()


if __name__ == "__main__":
    main()
