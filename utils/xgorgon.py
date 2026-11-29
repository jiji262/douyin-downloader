"""抖音 App 接口的 X-Gorgon（0404 版）签名，纯 Python，只用标准库。

日常（Story25）作品在网页端被 ``story_25_filter`` 过滤，只能走 App 接口取详情，
见 ``core/douyin_mobile.py``。实测（2026-11-28）设备注册和作品详情只需要
X-Gorgon + X-Khronos，不需要 X-Argus / X-Ladon。

算法按下面这份 MIT 代码重写（同一组输入逐字节一致，见 tests/test_xgorgon.py）：
Ivan494/douyin-live-recorder ``src/signer/gorgon.py``。

    MIT License

    Copyright (c) 2026 Ivan494

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.
"""

from __future__ import annotations

from hashlib import md5
from typing import List, Optional, Tuple

_KEY = (0x1E, 0x00, 0xE0, 0xE4, 0x93, 0x45, 0x01, 0xD0)
_BYTE = 0x100
_BYTE_MASK = 0xFF
_NIBBLE_MASK = 0x0F
_NIBBLE_BITS = 4
_BITS_PER_BYTE = 8
_RESET_MARKER = 0x55
_WORD_BYTES = 4
_PAYLOAD_LEN = 0x14  # 5 个 4 字节字：query / body / cookie / 0 / khronos
_PREFIX = "0404{:02x}{:02x}0001".format(_KEY[7], _KEY[3])


def _build_table() -> Tuple[int, ...]:
    """只依赖常量 _KEY 的置换表；``carry`` 为 0 时按「没有进位」处理，与参考实现一致。"""
    table = list(range(_BYTE))
    carry: Optional[int] = None
    for i in range(_BYTE):
        if i == 0:
            value = 0
        elif carry:
            value = carry
        else:
            value = table[i - 1]
        if value == _RESET_MARKER and i != 1 and carry != _RESET_MARKER:
            value = 0
        index = (value + i + _KEY[i % len(_KEY)]) % _BYTE
        carry = index if index < i else None
        table[i] = table[index]
    return tuple(table)


_TABLE = _build_table()


def _scramble(payload: List[int]) -> List[int]:
    work = list(_TABLE)
    out = list(payload)
    previous = 0
    for i in range(_PAYLOAD_LEN):
        previous = (_TABLE[i + 1] + previous) % _BYTE
        picked = work[previous]
        work[i + 1] = picked
        out[i] = payload[i] ^ work[(picked + picked) % _BYTE]
    return out


def _reverse_bits(value: int) -> int:
    result = 0
    for _ in range(_BITS_PER_BYTE):
        result = (result << 1) | (value & 1)
        value >>= 1
    return result


def _finalize(data: List[int]) -> List[int]:
    out = list(data)
    for i in range(_PAYLOAD_LEN):
        swapped = ((out[i] & _NIBBLE_MASK) << _NIBBLE_BITS) | (out[i] >> _NIBBLE_BITS)
        mixed = _reverse_bits(swapped ^ out[(i + 1) % _PAYLOAD_LEN]) ^ _PAYLOAD_LEN
        out[i] = ~mixed & _BYTE_MASK
    return out


def _md5_word(text: str) -> List[int]:
    return list(md5(text.encode("utf-8")).digest()[:_WORD_BYTES])


def _optional_md5_word(text: str) -> List[int]:
    return _md5_word(text) if text else [0] * _WORD_BYTES


def x_gorgon(query: str, khronos: int, *, body: str = "", cookie: str = "") -> str:
    """``query`` 是原样发送的查询串，``khronos`` 是同时放进 X-Khronos 头的秒级时间戳。

    查询串总是取 md5（空串也算）；body、cookie 为空时这一段补零，与参考实现一致。
    """
    payload = (
        _md5_word(query)
        + _optional_md5_word(body)
        + _optional_md5_word(cookie)
        + [0] * _WORD_BYTES
        + list(int(khronos).to_bytes(_WORD_BYTES, "big"))
    )
    digest = _finalize(_scramble(payload))
    return _PREFIX + "".join(f"{byte:02x}" for byte in digest)
