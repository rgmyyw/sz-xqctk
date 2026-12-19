"""站点登录验证码识别 (100x30 PNG, 4 位大小写字母数字, 绑定 JSESSIONID, 每次请求覆盖旧码)。

单路 ddddocr 实测只有 4~5 成准; 这里用「原图 == 去色干扰后的图」双路一致作为置信门槛,
不一致就换一张再试, 避免把错误验证码提交上去白白消耗失败次数 (10 次失败封 5 分钟)。
两路最常见的分歧只是大小写, 而站点验证码大小写不敏感 (假账号实测 4/4), 所以按小写比较,
一致率从约 45% 提到约 75%; 注意验证码在每次登录提交后即失效, 重试必须换新码。
"""
from __future__ import annotations

import io
import time
from typing import Callable

import numpy as np
from PIL import Image


def color_filter(img: Image.Image) -> Image.Image:
    """按主色调把彩色干扰线/噪点抹成白底黑字; 本来就是黑白图就原样返回。"""
    rgb = np.array(img.convert("RGB")).astype(int)
    hsv = np.array(img.convert("HSV")).astype(int)
    sat = rgb.max(-1) - rgb.min(-1)
    mask = (sat > 60) & (rgb.max(-1) > 80)
    if mask.sum() < 10:
        return img
    hist = np.bincount(hsv[..., 0][mask], minlength=256).astype(float)
    sm = np.convolve(np.r_[hist[-10:], hist, hist[:10]], np.ones(21) / 21, mode="same")[10:-10]
    dh = np.abs(((hsv[..., 0] - sm.argmax() + 128) % 256) - 128)
    out = np.full(rgb.shape, 255, dtype=np.uint8)
    out[(dh <= 30) & (sat > 60)] = 0
    return Image.fromarray(out)


class CaptchaSolver:
    def __init__(self) -> None:
        import ddddocr  # 延迟导入: 加载 onnx 模型约 1 秒

        self._ocr = ddddocr.DdddOcr(show_ad=False)

    def read_raw(self, png: bytes) -> str:
        return (self._ocr.classification(png) or "").strip()

    def read_filtered(self, png: bytes) -> str:
        img = Image.open(io.BytesIO(png)).convert("RGB")
        return (self._ocr.classification(color_filter(img)) or "").strip()

    def recognize(self, png: bytes) -> str | None:
        """双路结果 (忽略大小写) 一致且形如 4 位字母数字才采信, 返回小写。"""
        a, b = self.read_raw(png).lower(), self.read_filtered(png).lower()
        if a == b and len(a) == 4 and a.isalnum() and a.isascii():
            return a
        return None

    def solve(self, fetch: Callable[[], bytes], max_cycles: int = 15, pause: float = 0.4) -> str | None:
        """反复取新验证码直到双路一致; 用完 max_cycles 仍不一致返回 None (调用方应放弃本次登录)。"""
        for i in range(max_cycles):
            if i and pause:
                time.sleep(pause)
            code = self.recognize(fetch())
            if code:
                return code
        return None
