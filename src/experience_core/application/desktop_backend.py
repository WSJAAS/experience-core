"""本地后台运行状态；不依赖窗口，窗口隐藏后仍可推进处理与提醒。"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from experience_core.application.schedule import ScheduleService
from experience_core.domain.conversation import ConversationRequest, Extraction
from experience_core.domain.schedule import ScheduleEntry
from experience_core.errors import ExperienceCoreError, InvalidInputError


@dataclass(frozen=True)
class BackendUpdate:
    input_id: str
    succeeded: bool
    message: str


class DesktopBackend:
    """由桌面宿主管理生命周期，小组件和设置只共享这一份后台。"""

    def __init__(self, service: ScheduleService) -> None:
        self.service = service
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="schedule-worker")
        self._interpreter: Callable[[ConversationRequest], Extraction] | None = None
        self.future: Future[None] | None = None
        self._input_id: str | None = None
        self._queue: list[tuple[str, str | None]] = []
        self.stopped = False
        self.status = "后台运行中"
        self.model = ""

    @property
    def configured(self) -> bool:
        return self._interpreter is not None

    @property
    def queued_count(self) -> int:
        return len(self._queue)

    def configure(
        self,
        interpreter: Callable[[ConversationRequest], Extraction] | None,
        *,
        model: str = "",
    ) -> None:
        self._require_running()
        self._interpreter = interpreter
        self.model = model if interpreter is not None else ""
        self.status = "AI 已配置" if self.configured else "AI 未配置，输入仍可本地保存"
        self._start_next()

    def submit(self, text: str, *, selected_entry_id: str | None = None) -> str:
        self._require_running()
        input_id = uuid4().hex
        self.service.submit(text, input_id)
        self.enqueue(input_id, selected_entry_id=selected_entry_id)
        return input_id

    def enqueue(self, input_id: str, *, selected_entry_id: str | None = None) -> None:
        self._require_running()
        item = self.service.read_input(input_id)
        if item.status == "restricted":
            self.status = "这条输入疑似含凭据，只在本地保留"
            return
        if (
            item.status == "done"
            or input_id == self._input_id
            or any(job[0] == input_id for job in self._queue)
        ):
            return
        if not self.configured:
            self.status = "已保存，配置 AI 后可处理这条输入"
            return
        self._queue.append((input_id, selected_entry_id))
        self.status = "消息已保存，等待处理" if self.future is not None else "正在处理"
        self._start_next()

    def _start_next(self) -> None:
        if self.stopped or self.future is not None or not self._queue or self._interpreter is None:
            return
        input_id, selected = self._queue.pop(0)
        self._input_id = input_id
        self.future = self._executor.submit(
            self.service.converse,
            input_id,
            self._interpreter,
            selected_entry_id=selected,
        )

    def poll(
        self,
        notify: Callable[[ScheduleEntry], None],
        *,
        now: datetime | None = None,
    ) -> BackendUpdate | None:
        """由宿主时钟调用；与前台窗口是否可见无关。"""
        if self.stopped:
            return None
        update: BackendUpdate | None = None
        if self.future is not None and self.future.done():
            future, input_id = self.future, self._input_id
            self.future, self._input_id = None, None
            try:
                future.result()
                item = self.service.read_input(input_id or "")
                usage = "未知" if item.prompt_tokens is None else str(item.prompt_tokens)
                self.status = "AI 已回复，输入 token：" + usage
                known = [v for v in (item.prompt_tokens, item.completion_tokens) if v is not None]
                if sum(known) > 8000:
                    self.status += "，本次用量较高"
                update = BackendUpdate(input_id or "", True, self.status)
            except ExperienceCoreError as exc:
                self.status = exc.message + "；输入已保留，可重试"
                update = BackendUpdate(input_id or "", False, self.status)
            except Exception as exc:
                self.status = "处理失败：" + type(exc).__name__ + "；输入已保留"
                update = BackendUpdate(input_id or "", False, self.status)
            self._start_next()
        try:
            self.service.poll_reminders(notify, now=now)
        except Exception as exc:
            self.status = "提醒暂时失败：" + type(exc).__name__
        return update

    def stop(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        self._interpreter = None
        self._queue.clear()
        self._executor.shutdown(wait=False, cancel_futures=True)
        self.status = "后台已退出"

    def _require_running(self) -> None:
        if self.stopped:
            raise InvalidInputError("后台已退出，请重新启动。")
