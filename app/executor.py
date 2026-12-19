"""串行执行器: 手动触发与定时触发共用一把锁 + 单工作线程, 保证任何时刻只有一个任务在访问站点。"""
import logging
import queue
import threading
from typing import Callable

log = logging.getLogger("xqctk.executor")


class Executor:
    def __init__(self, runner, on_done: Callable[[int], None] | None = None) -> None:
        self.runner = runner
        self.on_done = on_done  # 手动任务结束后的回调 (调度器用它重新规划下次执行时间)
        self._lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self.current: dict | None = None  # 正在执行的任务, 供面板显示

    def run(self, account_id: int, task: str, trigger: str = "manual"):
        """阻塞执行 (定时器线程直接调用); 手动任务请用 submit。"""
        with self._lock:
            self.current = {"account_id": account_id, "task": task, "trigger": trigger}
            try:
                return self.runner.run(account_id, task, trigger)
            finally:
                self.current = None
                # 定时任务由调度器自己规划; 手动任务在这里补上 (比如当天手动重提过就跳过当天槽位)
                if trigger == "manual" and self.on_done:
                    try:
                        self.on_done(account_id)
                    except Exception:  # 规划失败不能把已经跑完的任务结果吞掉
                        log.exception("账号 %s 的任务结束后重新规划失败", account_id)

    def submit(self, account_id: int, task: str, trigger: str = "manual") -> None:
        """排队执行, 立即返回; 页面靠刷新查看进度。"""
        self._queue.put((account_id, task, trigger))
        self.start()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="xqctk-manual", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while True:
            account_id, task, trigger = self._queue.get()
            try:
                self.run(account_id, task, trigger)
            finally:
                self._queue.task_done()

    def pending(self) -> int:
        return self._queue.qsize()
