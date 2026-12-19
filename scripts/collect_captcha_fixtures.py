"""在线采集验证码样本作为测试夹具 (可选, 仅开发时运行; 会对站点产生少量匿名 GET)。

用法: .venv/bin/python scripts/collect_captcha_fixtures.py [目标数量=10] [最大请求次数=30]
产出: tests/fixtures/captcha/NN.png + answers.json, 以及 /tmp/xqctk_captcha_sheet.png 供人工核对。
"""
import io
import json
import sys
import time
from pathlib import Path

import requests
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.xqctk.captcha import CaptchaSolver  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "captcha"
URL = "https://apply.jtys.sz.gov.cn/apply/app/validCodeImage?ee=1"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 16; 24122RKC7C Build/BP2A.250605.031.A3; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/156.0.8078.81 Mobile Safari/537.36 XWEB/1560063 MMWEBSDK/20260502 MMWEBID/4204 REV/379ee0b45c94853caaf778fe44cd28565b749bd1 MicroMessenger/8.0.72.3100(0x28004853) WeChat/arm64 Weixin NetType/5G Language/zh_CN ABI/arm64",
    "Accept": "image/wxpic,image/jxl,image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    "X-Requested-With": "com.tencent.mm",
    "Referer": "https://xqctk.jtys.sz.gov.cn/",
    "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
}


def main() -> None:
    want, budget = int(sys.argv[1]) if len(sys.argv) > 1 else 10, int(sys.argv[2]) if len(sys.argv) > 2 else 30
    OUT.mkdir(parents=True, exist_ok=True)
    solver = CaptchaSolver()
    answers = []
    s = requests.Session()
    s.headers.update(HEADERS)
    got = 0
    for i in range(budget):
        if got >= want:
            break
        r = s.get(URL, timeout=20)
        code = solver.recognize(r.content)
        print(f"#{i:02} raw={solver.read_raw(r.content)!r:8} filtered={solver.read_filtered(r.content)!r:8} -> {code!r}")
        if code:
            got += 1
            (OUT / f"{got:02}.png").write_bytes(r.content)
            answers.append({"file": f"{got:02}.png", "answer": code, "raw": solver.read_raw(r.content)})
        time.sleep(1.0)
    (OUT / "answers.json").write_text(json.dumps(answers, ensure_ascii=False, indent=1), encoding="utf-8")
    # 人工核对用的拼图: 原图放大 3 倍, 标上识别结果
    sheet = Image.new("RGB", (300 * 2, 100 * len(answers)), "white")
    from PIL import ImageDraw

    d = ImageDraw.Draw(sheet)
    for n, a in enumerate(answers):
        img = Image.open(io.BytesIO((OUT / a["file"]).read_bytes())).convert("RGB").resize((300, 90))
        sheet.paste(img, (0, n * 100))
        d.text((310, n * 100 + 35), f"{a['file']}  =>  {a['answer']}", fill="black")
    sheet.save("/tmp/xqctk_captcha_sheet.png")
    print(f"采集完成 {got} 张, 核对图: /tmp/xqctk_captcha_sheet.png")


if __name__ == "__main__":
    main()
