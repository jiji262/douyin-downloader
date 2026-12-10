import sys
import time
import json
import threading
import webview

def poll_cookies(window):
    """
    后台轮询抓取 Cookie，并在凑齐特定关键字段时自动返回结果并销毁视窗
    """
    time.sleep(2)
    # 基础登录字段，凑齐即视为已登录
    REQUIRED_KEYS = {"msToken", "ttwid", "odin_tt", "passport_csrf_token"}
    # 门禁签名必需：UIFID_TEMP（优先）/ UIFID，以及 verifyFp 用的 s_v_web_id。
    # 缺了这几个，aweme/detail 等接口会 403 Blocked by ArgusSecurityPlugin。
    SIGN_KEYS = {"UIFID_TEMP", "UIFID", "s_v_web_id"}
    CAPTURE_KEYS = REQUIRED_KEYS | SIGN_KEYS | {"sid_guard"}
    # 基础字段齐了但一直没等到 UIFID 时的兜底等待时长（秒）
    SIGN_WAIT_SECONDS = 20
    results = {}
    ready_since = None

    def has_sign_material():
        return bool(results.get("UIFID_TEMP") or results.get("UIFID"))

    while True:
        try:
            cookies = window.get_cookies()
            if not cookies:
                time.sleep(1)
                continue

            for c in cookies:
                # 兼容 pywebview 的不同版本（字典、Morsel 或 Cookie 对象）
                if isinstance(c, dict):
                    name = c.get('name', c.get('key'))
                    value = c.get('value')
                else:
                    name = getattr(c, 'name', getattr(c, 'key', None))
                    value = getattr(c, 'value', None)

                if name and value:
                    if name in CAPTURE_KEYS:
                        results[name] = value

            required_ok = len(set(results.keys()) & REQUIRED_KEYS) == len(REQUIRED_KEYS)
            if required_ok:
                if ready_since is None:
                    ready_since = time.time()
                waited = time.time() - ready_since
                # 正常路径：有签名材料立刻返回；否则等一会儿再放行，避免窗口卡死
                if has_sign_material() or waited >= SIGN_WAIT_SECONDS:
                    if not has_sign_material():
                        # 写到 stderr，不污染 stdout 的 JSON 结果
                        print(
                            "[WARN] 未捕获到 UIFID_TEMP/UIFID，下载仍会被抖音门禁拦截；"
                            "请刷新页面或换一个视频页面后重新授权。",
                            file=sys.stderr,
                        )
                    # 以 JSON 形式仅将数据打印到 stdout，后端通过捕获 stdout 获得
                    print(json.dumps(results, ensure_ascii=False))

                    # 给界面一点成功感提示，并自动关闭
                    window.evaluate_js("document.body.innerHTML = '<h1 style=\"display:flex;justify-content:center;align-items:center;height:100vh;color:green;font-family:sans-serif;\">授权成功，请回到主界面继续！(窗口自动关闭中...)</h1>';")
                    time.sleep(1.5)
                    window.destroy()
                    return

        except Exception:
            pass

        time.sleep(1)

def on_closed():
    # 如果用户未扫码主动关闭了窗口，并且程序没退出，则什么也不打印
    pass

def main():
    window = webview.create_window(
        "安全网页授权 - 抖音 (请扫码登录，登录成功自动关闭)", 
        "https://www.douyin.com/",
        width=1100,
        height=700,
    )
    window.events.closed += on_closed
    
    t = threading.Thread(target=poll_cookies, args=(window,))
    t.daemon = True
    t.start()
    
    try:
        webview.start(private_mode=False)
    except Exception as e:
        print(json.dumps({"error": str(e)}))

if __name__ == "__main__":
    main()
