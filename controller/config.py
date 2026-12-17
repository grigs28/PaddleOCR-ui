"""控制器独立配置。

只读取 ``PADDLEOCR_CTRL_`` 前缀的环境变量，显式不读取 UI 的 ``.env``。
所有真实动作受三重闸门约束：``ENABLED=1``、``DRY_RUN=0``、``TAKEOVER=1``。
"""

from __future__ import annotations

import math
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _normalize_token_path_text(value: str) -> str | None:
    """把空串/纯空白以及 "."、"./"（含首尾空白）归一为未配置。"""

    stripped = value.strip()
    if not stripped:
        return None
    if stripped.rstrip("/") == ".":
        return None
    return stripped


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
    gpu: int = Field(default=0, ge=0)

    lease_ttl_s: int = Field(default=3600, gt=0)
    lease_wait_total_s: int = Field(default=9000, gt=0)
    lease_wait_chunk_s: int = Field(default=600, gt=0)
    renew_at_ratio: float = Field(default=0.33, gt=0, lt=1)

    # 用户明确：空闲宽限最多 5 秒，且不能为 0/负数。
    idle_grace_s: int = Field(default=5, ge=1, le=5)
    # 0 或负值会让所有活动立即 stale，可能误清长任务，必须 > 0。
    activity_stale_s: int = Field(default=14400, gt=0)
    # 恢复静默期保护重启后的长请求，0 会关闭该保护，必须 > 0。
    recovery_grace_s: int = Field(default=60, gt=0)

    vl_start_timeout_s: int = Field(default=900, gt=0)
    v6_start_timeout_s: int = Field(default=300, gt=0)
    gpu_free_mb_threshold: int = Field(default=1024, ge=0)
    warmup_hold_s: int = Field(default=300, ge=0)
    shutdown_drain_timeout_s: int = Field(default=10800, ge=0)
    # 接管期间周期性复核 5562 owner 三字段；失配进入 owner_mismatch。
    owner_recheck_s: int = Field(default=30, gt=0)
    # 引擎 stop / 全域 release 失败后的指数退避（秒）。
    stop_retry_base_s: int = Field(default=1, gt=0)
    release_retry_base_s: int = Field(default=1, gt=0)

    # 受控文件路径；内容（token）绝不进入配置模板、日志、状态或响应。
    controller_token_file: Path | None = None

    # 多卡按需模式；默认关闭，保持 legacy 单卡路径完全不变。
    multicard: bool = False
    card_specs_file: Path | None = None
    instance_capacity: int = Field(default=1, ge=1)
    config_ttl_s: int = Field(default=60, gt=0)
    container_backend: str = "agent"

    # 租约后清卡（ImageHub 等外部占用）；默认关闭，未配置时 GPU 不空即拒绝加载。
    card_cleanup_url: str = ""
    card_cleanup_token_file: Path | None = None
    card_cleanup_ca_file: str = ""
    card_cleanup_timeout_s: float = Field(default=30.0, gt=0)
    card_cleanup_wait_s: float = Field(default=30.0, gt=0)

    @field_validator("controller_token_file", mode="before")
    @classmethod
    def _normalize_controller_token_file(cls, value):
        """None/空串/纯空白统一视为未配置，避免 fail-open。"""

        if value is None:
            return None
        if isinstance(value, str):
            return _normalize_token_path_text(value)
        if isinstance(value, Path):
            # Path("") 等价于 Path(".")，同样不是有效的 token 文件。
            normalized = _normalize_token_path_text(str(value))
            return Path(normalized) if normalized is not None else None
        return value

    @field_validator("card_specs_file", mode="before")
    @classmethod
    def _normalize_card_specs_file(cls, value):
        """空串/纯空白统一视为未配置。"""

        if value is None:
            return None
        if isinstance(value, str):
            normalized = _normalize_token_path_text(value)
            return Path(normalized) if normalized is not None else None
        if isinstance(value, Path):
            normalized = _normalize_token_path_text(str(value))
            return Path(normalized) if normalized is not None else None
        return value

    @field_validator("card_cleanup_token_file", mode="before")
    @classmethod
    def _normalize_card_cleanup_token_file(cls, value):
        """空串/纯空白统一视为未配置。"""

        if value is None:
            return None
        if isinstance(value, str):
            normalized = _normalize_token_path_text(value)
            return Path(normalized) if normalized is not None else None
        if isinstance(value, Path):
            normalized = _normalize_token_path_text(str(value))
            return Path(normalized) if normalized is not None else None
        return value

    @field_validator("card_cleanup_url", "card_cleanup_ca_file", mode="before")
    @classmethod
    def _strip_cleanup_text(cls, value):
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator(
        "card_cleanup_timeout_s",
        "card_cleanup_wait_s",
        mode="before",
    )
    @classmethod
    def _normalize_cleanup_numbers(cls, value):
        """遗留非法超时/等待值归一回默认；配置 URL 时由入口基于原始 env 严格拒绝。"""

        default = 30.0
        if value is None or isinstance(value, bool):
            return default
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        if not math.isfinite(number) or number <= 0:
            return default
        return number

    @field_validator("container_backend")
    @classmethod
    def _validate_container_backend(cls, value):
        if isinstance(value, str):
            value = value.strip().lower()
        if value not in ("agent", "docker"):
            raise ValueError("container_backend 只能是 agent 或 docker")
        return value

    @model_validator(mode="after")
    def _validate_wait_budget(self) -> "ControllerSettings":
        if self.lease_wait_chunk_s > self.lease_wait_total_s:
            raise ValueError(
                "lease_wait_chunk_s 不能大于 lease_wait_total_s"
            )
        return self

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
