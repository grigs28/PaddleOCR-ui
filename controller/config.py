"""控制器独立配置。

只读取 ``PADDLEOCR_CTRL_`` 前缀的环境变量，显式不读取 UI 的 ``.env``。
所有真实动作受三重闸门约束：``ENABLED=1``、``DRY_RUN=0``、``TAKEOVER=1``。
"""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class ControllerSettings(BaseSettings):
    """域控制器配置。

    默认值保持 fail-closed：未启用、DRY_RUN 开启、不接管、未配置 token 文件。
    """

    model_config = SettingsConfigDict(
        env_prefix="PADDLEOCR_CTRL_",
        env_file=None,
        extra="ignore",
        case_sensitive=False,
    )

    enabled: bool = False
    dry_run: bool = True
    takeover: bool = False

    control_listen: str = "127.0.0.1:7870"
    domain: str = "PADDLEOCR"
    gpu: int = 0

    lease_ttl_s: int = 3600
    lease_wait_total_s: int = 9000
    lease_wait_chunk_s: int = 600
    renew_at_ratio: float = 0.33

    idle_grace_s: int = 5
    activity_stale_s: int = 14400
    recovery_grace_s: int = 60

    vl_start_timeout_s: int = 900
    v6_start_timeout_s: int = 300
    gpu_free_mb_threshold: int = 1024
    warmup_hold_s: int = 300
    shutdown_drain_timeout_s: int = 10800

    # 受控文件路径；内容（token）绝不进入配置模板、日志、状态或响应。
    controller_token_file: Path | None = None

    @classmethod
    def from_env(cls) -> ControllerSettings:
        """从当前环境构造配置；不读取任何 ``.env`` 文件。"""

        return cls()

    @property
    def real_actions_allowed(self) -> bool:
        """真实租约/容器动作的三重闸门。"""

        return self.enabled and not self.dry_run and self.takeover

    @property
    def control_token_configured(self) -> bool:
        """是否配置了控制面 token 文件路径（不校验文件内容）。"""

        return self.controller_token_file is not None

    @property
    def write_operations_available(self) -> bool:
        """真实写操作是否既通过三重闸门又具备鉴权配置。"""

        return self.real_actions_allowed and self.control_token_configured
