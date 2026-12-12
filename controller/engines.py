"""VL / PP-OCRv6 引擎生命周期。

默认清单：

- ``vl``：按 ``paddle-vlm-server → paddle-vl18`` 启动，健康端口 7862、8118，
  停止时反向；两个端口都返回 200–399 才 ready。
- ``v6``：过渡期旧 ``paddleocr-gpu`` / 5561，可通过 :class:`EngineSpec`
  替换为新容器 / 7861。

所有启动/停止都经 :class:`controller.agents.AgentClient` 的统一动作闸门；本模块
不直接发 docker 变更请求。启动失败会反向清理已启动容器；``stop_all`` 反向停止
全部引擎，任一失败抛 :class:`EngineStopError`，绝不宣称成功。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

import httpx

ENGINE_ORDER = ("vl", "v6")

VL_CONTAINERS = ("paddle-vlm-server", "paddle-vl18")
VL_HEALTH_PORTS = (7862, 8118)
V6_CONTAINER = "paddleocr-gpu"
V6_HEALTH_PORT = 5561


class EngineError(Exception):
    """引擎生命周期错误。"""


class UnknownEngine(EngineError):
    def __init__(self, engine: str) -> None:
        self.engine = engine
        super().__init__(f"未知引擎: {engine}")


class EngineStartTimeout(EngineError):
    def __init__(self, engine: str, timeout_s: float) -> None:
        self.engine = engine
        self.timeout_s = timeout_s
        super().__init__(f"引擎 {engine} 在 {timeout_s:g} 秒内未 ready")


class EngineStopError(EngineError):
    def __init__(self, failures: dict[str, Exception]) -> None:
        self.failures = dict(failures)
        names = ", ".join(sorted(self.failures))
        super().__init__(f"引擎停止失败: {names}")


@dataclass(frozen=True)
class EngineSpec:
    """单个引擎的容器顺序与健康检查端口。"""

    name: str
    containers: tuple[str, ...]
    health_ports: tuple[int, ...]
    start_timeout_s: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "containers", tuple(self.containers))
        object.__setattr__(self, "health_ports", tuple(self.health_ports))
        if not self.containers:
            raise ValueError("EngineSpec.containers 不能为空")
        if not self.health_ports:
            raise ValueError("EngineSpec.health_ports 不能为空")
        if self.start_timeout_s <= 0:
            raise ValueError("EngineSpec.start_timeout_s 必须大于 0")


def default_vl_spec(settings) -> EngineSpec:
    return EngineSpec(
        name="vl",
        containers=VL_CONTAINERS,
        health_ports=VL_HEALTH_PORTS,
        start_timeout_s=settings.vl_start_timeout_s,
    )


def default_v6_spec(settings) -> EngineSpec:
    return EngineSpec(
        name="v6",
        containers=(V6_CONTAINER,),
        health_ports=(V6_HEALTH_PORT,),
        start_timeout_s=settings.v6_start_timeout_s,
    )


class EngineManager:
    """启动/停止/健康检查与 GPU 空闲校验。"""

    def __init__(
        self,
        agent,
        settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        vl_spec: EngineSpec | None = None,
        v6_spec: EngineSpec | None = None,
        health_host: str = "127.0.0.1",
        health_scheme: str = "http",
        health_path: str = "/health",
        sleep=None,
        monotonic=None,
        poll_interval_s: float = 1.0,
    ) -> None:
        self._agent = agent
        self._settings = settings
        self._specs = {
            "vl": vl_spec if vl_spec is not None else default_vl_spec(settings),
            "v6": v6_spec if v6_spec is not None else default_v6_spec(settings),
        }
        self._health_host = health_host
        self._health_scheme = health_scheme
        self._health_path = health_path
        self._sleep = asyncio.sleep if sleep is None else sleep
        self._monotonic = time.monotonic if monotonic is None else monotonic
        self._poll_interval_s = poll_interval_s
        self._owns_http = http_client is None
        self._http = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(follow_redirects=False, timeout=5.0)
        )

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _spec(self, engine: str) -> EngineSpec:
        try:
            return self._specs[engine]
        except KeyError as exc:
            raise UnknownEngine(engine) from exc

    def _health_url(self, port: int) -> str:
        return (
            f"{self._health_scheme}://{self._health_host}:{port}"
            f"{self._health_path}"
        )

    async def health(self, engine: str) -> bool:
        """所有声明端口都返回 200–399 才 ready；只读，不受动作闸门限制。"""

        spec = self._spec(engine)
        for port in spec.health_ports:
            try:
                response = await self._http.get(
                    self._health_url(port), follow_redirects=False
                )
            except httpx.HTTPError:
                return False
            if not 200 <= response.status_code < 400:
                return False
        return True

    async def start(self, engine: str) -> bool:
        """按清单顺序启动并等待 health；超时反向清理后抛异常。"""

        spec = self._spec(engine)
        started: list[str] = []
        try:
            for container in spec.containers:
                await self._agent.docker_action("start", container)
                started.append(container)
        except Exception:
            await self._best_effort_stop_containers(started)
            raise

        deadline = self._monotonic() + spec.start_timeout_s
        while True:
            if await self.health(engine):
                return True
            if self._monotonic() >= deadline:
                await self._best_effort_stop_containers(spec.containers)
                raise EngineStartTimeout(engine, spec.start_timeout_s)
            await self._sleep(self._poll_interval_s)

    async def stop(self, engine: str) -> None:
        """按启动顺序反向停止；任一失败直接向上抛出。"""

        spec = self._spec(engine)
        for container in reversed(spec.containers):
            await self._agent.docker_action("stop", container)

    async def stop_all(self) -> None:
        """反向停止全部引擎（v6 → vl），失败聚合后抛出。"""

        failures: dict[str, Exception] = {}
        for engine in reversed(ENGINE_ORDER):
            try:
                await self.stop(engine)
            except Exception as exc:  # noqa: BLE001 - 聚合后统一抛出
                failures[engine] = exc
        if failures:
            raise EngineStopError(failures)

    async def gpu_free_ok(self) -> bool:
        """整卡 ``used_mb <= threshold``；GPU 状态不可用时异常向上抛出。"""

        used_mb = await self._agent.gpu_used_mb()
        return used_mb <= self._settings.gpu_free_mb_threshold

    async def _best_effort_stop_containers(self, containers) -> None:
        for container in reversed(tuple(containers)):
            try:
                await self._agent.docker_action("stop", container)
            except Exception:  # noqa: BLE001 - 清理失败不覆盖原始异常
                continue
