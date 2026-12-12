"""统一动作闸门。

真实写动作（租约 acquire/renew/release、Agent docker.start/stop）只能通过
本闸门放行。``DRY_RUN=1`` 或未满足三重闸门时，客户端必须在发出任何 HTTP
请求之前抛 :class:`ActionDenied`；只读的 health/status/gpu.list 不受影响。
"""

from __future__ import annotations


class ActionDenied(Exception):
    """动作被闸门拒绝；调用方不得继续发送变更请求。"""

    def __init__(self, action: str) -> None:
        self.action = action
        super().__init__(f"动作被闸门拒绝: {action}")


class ActionGate:
    """由 ``ControllerSettings.real_actions_allowed`` 驱动的动作闸门。"""

    def __init__(self, allowed: bool) -> None:
        self._allowed = bool(allowed)

    @classmethod
    def from_settings(cls, settings) -> "ActionGate":
        return cls(settings.real_actions_allowed)

    @property
    def allowed(self) -> bool:
        return self._allowed

    def require(self, action: str) -> None:
        """放行真实动作；未通过三重闸门时抛 :class:`ActionDenied`。"""

        if not self._allowed:
            raise ActionDenied(action)
