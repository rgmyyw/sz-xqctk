"""验证码双路一致识别。夹具为在线采集并经人工核对的 100x30 真实验证码。"""
import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from app.xqctk.captcha import CaptchaSolver, color_filter

FIX = Path(__file__).parent / "fixtures" / "captcha"
ANSWERS = json.loads((FIX / "answers.json").read_text(encoding="utf-8")) if (FIX / "answers.json").exists() else []


@pytest.fixture(scope="module")
def solver():
    return CaptchaSolver()


def test_color_filter_passthrough_for_grayscale():
    img = Image.new("RGB", (10, 10), (120, 120, 120))
    assert color_filter(img) is img


def test_color_filter_yields_pure_black_white():
    img = Image.new("RGB", (100, 30), (240, 240, 245))
    px = np.array(img)
    px[5:25, 10:30] = (200, 30, 30)  # 红色"字"
    px[0, :] = (30, 30, 200)  # 蓝色干扰线
    out = np.array(color_filter(Image.fromarray(px)).convert("L"))
    vals = set(np.unique(out).tolist())
    assert vals <= {0, 255}
    assert out[10, 15] == 0 and out[0, 50] == 255 and out[28, 90] == 255


@pytest.mark.skipif(not ANSWERS, reason="缺少在线采集的验证码夹具")
@pytest.mark.parametrize("item", ANSWERS, ids=[a["file"] for a in ANSWERS])
def test_recognize_fixtures_consensus(solver, item):
    png = (FIX / item["file"]).read_bytes()
    assert solver.recognize(png) == item["answer"].lower()


def test_recognize_requires_both_paths_agree(solver, monkeypatch):
    monkeypatch.setattr(solver, "read_raw", lambda png: "ab3d")
    monkeypatch.setattr(solver, "read_filtered", lambda png: "ab3e")
    assert solver.recognize(b"") is None
    monkeypatch.setattr(solver, "read_filtered", lambda png: "ab3d")
    assert solver.recognize(b"") == "ab3d"
    monkeypatch.setattr(solver, "read_raw", lambda png: "ab3-")
    monkeypatch.setattr(solver, "read_filtered", lambda png: "ab3-")
    assert solver.recognize(b"") is None  # 非字母数字不采信


def test_recognize_ignores_case(solver, monkeypatch):
    # 站点实测: 验证码大小写不敏感 (翻转大小写提交仍判为口令错误而非验证码错误)
    monkeypatch.setattr(solver, "read_raw", lambda png: "LR5x")
    monkeypatch.setattr(solver, "read_filtered", lambda png: "lr5X")
    assert solver.recognize(b"") == "lr5x"


def test_solve_skips_low_confidence_images(monkeypatch):
    solver = CaptchaSolver.__new__(CaptchaSolver)  # 不加载模型
    calls = []

    def fake_recognize(png):
        calls.append(png)
        return "x9yZ" if png == b"good" else None

    monkeypatch.setattr(solver, "recognize", fake_recognize)
    assert solver.solve(lambda: [b"a", b"b", b"good"][len(calls)], pause=0) == "x9yZ"
    assert calls == [b"a", b"b", b"good"]


def test_solve_gives_up_after_max_cycles(monkeypatch):
    solver = CaptchaSolver.__new__(CaptchaSolver)
    n = {"i": 0}

    def fetch():
        n["i"] += 1
        return b"always-ambiguous"

    monkeypatch.setattr(solver, "recognize", lambda png: None)
    assert solver.solve(fetch, max_cycles=4, pause=0) is None
    assert n["i"] == 4
