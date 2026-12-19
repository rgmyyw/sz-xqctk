"""应用入口: `uvicorn app.main:app --factory`。组装存储、调度、执行器、通知与 Web 面板。"""
from __future__ import annotations

import logging
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from .executor import Executor
from .notify import Notifier, to_memory
from .scheduler import Scheduler
from .store import Store
from .tasks.runner import Runner
from .web.app import AppContext, create_app
from .web.auth import Auth
from .xqctk.crypto import derive_key

log = logging.getLogger("xqctk")


class LazySolver:
    """首次真正需要识别验证码时才加载 onnx 模型 (约 1 秒), 不拖慢启动。"""

    def __init__(self) -> None:
        self._inner = None

    def solve(self, *args, **kwargs):
        if self._inner is None:
            from .xqctk.captcha import CaptchaSolver

            self._inner = CaptchaSolver()
        return self._inner.solve(*args, **kwargs)


def _secret_key(data_dir: Path) -> str:
    """SECRET_KEY 环境变量优先; 没配就在数据目录生成一把并保存 (权限 600), 下次启动沿用。"""
    env = os.environ.get("SECRET_KEY", "").strip()
    if env:
        return env
    key_file = data_dir / "secret_key"
    if key_file.exists():
        saved = key_file.read_text(encoding="utf-8").strip()
        # 空文件 (写入中途被杀留下的) 不能沿用: 空密钥派生出的加密密钥人人可算
        if saved:
            return saved
    key = secrets.token_hex(32)
    key_file.write_text(key + "\n", encoding="utf-8")
    try:
        key_file.chmod(0o600)
    except OSError:
        pass
    return key


def build_context(data_dir: str | Path | None = None) -> AppContext:
    data_dir = Path(data_dir or os.environ.get("DATA_DIR", "./data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    secret = _secret_key(data_dir)
    store = Store(data_dir / "xqctk.sqlite3", cred_key=derive_key(secret, "cred"))
    store.init()
    auth = Auth(store, derive_key(secret, "session"))
    auth.bootstrap(os.environ.get("ADMIN_PASSWORD"))
    notifier = Notifier().configure(to_memory(store.get_setting("notify"), store.cred_key))
    runner = Runner(store, solver=LazySolver(), notifier=notifier)
    scheduler = Scheduler(store, runner)
    # 定时任务跑完由调度器自己规划; 手动任务跑完经 on_done 回到调度器重新规划
    scheduler.runner = executor = Executor(runner, on_done=scheduler.plan_account)
    return AppContext(store=store, auth=auth, executor=executor, notifier=notifier, scheduler=scheduler)


def app() -> FastAPI:
    ctx = build_context()
    scheduler = ctx.scheduler

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        recovered = ctx.store.recover_stale_runs()
        if recovered:
            log.warning("回收了 %d 条被中断的任务记录", recovered)
        scheduler.plan_all()
        scheduler.start()
        log.info("深圳小汽车指标助手已启动, 数据目录 %s", ctx.store.path)
        try:
            yield
        finally:
            scheduler.stop()

    application = create_app(ctx)
    application.router.lifespan_context = lifespan
    return application


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    import uvicorn

    uvicorn.run("app.main:app", factory=True, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8080")))


if __name__ == "__main__":
    main()
