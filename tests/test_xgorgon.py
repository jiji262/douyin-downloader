"""X-Gorgon 重写版必须与参考实现逐字节一致。

期望值由 Ivan494/douyin-live-recorder 的 src/signer/gorgon.py（MIT）对同一组输入
算出（2026-11-28），覆盖 GET 空 body、设备注册带 body、带 cookie 三种情况。
"""

import pytest

from utils.xgorgon import x_gorgon

_REFERENCE_VECTORS = [
    (
        "aweme_id=7712098280662909291&aid=1128&device_id=1",
        1764300000,
        "",
        "",
        "0404d0e400019d208d1c1704a5760372721ccf34c46291da37dc",
    ),
    (
        "aid=1128&app_name=aweme",
        1764300123,
        '{"magic_tag":"ss_app_log","header":{"aid":1128}}',
        "",
        "0404d0e40001f39731638b4558bd0372721ccf34c462915ae277",
    ),
    (
        "a=1&b=2",
        1700000001,
        "",
        "sessionid=abc",
        "0404d0e40001117d92271704a58bb48e0041cf34c452cc98ca95",
    ),
    # 参考实现对查询串总是取 md5（空串也算），body / cookie 为空才补零。
    ("", 1764300000, "", "", "0404d0e4000140561b1d1704a5760372721ccf34c46291da3767"),
]


@pytest.mark.parametrize("query,khronos,body,cookie,expected", _REFERENCE_VECTORS)
def test_x_gorgon_matches_reference_implementation(query, khronos, body, cookie, expected):
    assert x_gorgon(query, khronos, body=body, cookie=cookie) == expected


def test_x_gorgon_changes_with_query_and_time():
    base = x_gorgon("a=1", 1764300000)
    assert x_gorgon("a=2", 1764300000) != base
    assert x_gorgon("a=1", 1764300001) != base
