"""引擎生命周期契约测试（Task 2）。

固定要求：
- VL 启动顺序 ``paddle-vlm-server → paddle-vl18``，停止反向。
- health 必须 7862 与 8118 均返回 200–399 才 ready。
- v6 默认旧 ``paddleocr-gpu``/5561，可替换为新容器/7861。
- ``gpu_free_ok`` 严格使用阈值，GPU 状态不可用不得当空闲。
- ``stop_all`` 反向停止；任一失败不得宣称成功。
- DRY_RUN 下 start/stop 仍被统一动作闸门拒绝。
"""

import os
import unittest
from unittest import mock

import httpx

from controller.actions import ActionDenied
from controller.agent import AgentClient, GpuStatusUnavailable
from controller.config import ControllerSettings
from controller.engines import (
    EngineManager,
    EngineSpec,
    EngineStartTimeout,
    EngineStopError,
    UnknownEngine,
)


def make_settings(**overrides) -> ControllerSettings:
    values = {"enabled": True, "dry_run": False, "takeover": True}
    values.update(overrides)
    with mock.patch.dict(os.environ, {}, clear=True):
        return ControllerSettings(**values)


class FakeAgent:
    def __init__(self, gpu_used: int = 0, failures=()):
        self.calls: list[tuple[str, str]] = []
        self._gpu_used = gpu_used
        self._failures = set(failures)
        self.gpu_error: Exception | None = None

    async def docker_action(self, action: str, container: str) -> dict:
        self.calls.append((action, container))
        if (action, container) in self._failures:
            raise RuntimeError(f"{action} {container} failed")
        return {"container": container}

    async def gpu_used_mb(self) -> int:
        if self.gpu_error is not None:
            raise self.gpu_error
        return self._gpu_used


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def health_client(statuses, seen=None, error_ports=()):
    def handler(request: httpx.Request) -> httpx.Response:
        port = request.url.port
        if seen is not None:
            seen.append(port)
        if port in error_ports:
            raise httpx.ConnectError("connect failed", request=request)
        return httpx.Response(statuses.get(port, 500))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class EngineStartStopOrderTest(unittest.IsolatedAsyncioTestCase):
    async def test_vl_start_order_and_health_ports(self):
        seen_ports = []
        http = health_client({7862: 200, 8118: 200}, seen_ports)
        self.addAsyncCleanup(http.aclose)
        agent = FakeAgent()
        manager = EngineManager(agent, make_settings(), http_client=http)

        ready = await manager.start("vl")

        self.assertTrue(ready)
        self.assertEqual(
            agent.calls,
            [
                ("start", "paddle-vlm-server"),
                ("start", "paddle-vl18"),
            ],
        )
        self.assertEqual(seen_ports, [7862, 8118])

    async def test_vl_stop_order_is_reverse(self):
        http = health_client({7862: 200, 8118: 200})
        self.addAsyncCleanup(http.aclose)
        agent = FakeAgent()
        manager = EngineManager(agent, make_settings(), http_client=http)

        await manager.stop("vl")

        self.assertEqual(
            agent.calls,
            [
                ("stop", "paddle-vl18"),
                ("stop", "paddle-vlm-server"),
            ],
        )

    async def test_default_v6_uses_legacy_container_and_port(self):
        seen_ports = []
        http = health_client({5561: 200}, seen_ports)
        self.addAsyncCleanup(http.aclose)
        agent = FakeAgent()
        manager = EngineManager(agent, make_settings(), http_client=http)

        self.assertTrue(await manager.start("v6"))

        self.assertEqual(agent.calls, [("start", "paddleocr-gpu")])
        self.assertEqual(seen_ports, [5561])

    async def test_v6_container_and_port_are_replaceable(self):
        seen_ports = []
        http = health_client({7861: 200}, seen_ports)
        self.addAsyncCleanup(http.aclose)
        agent = FakeAgent()
        manager = EngineManager(
            agent,
            make_settings(),
            http_client=http,
            v6_spec=EngineSpec(
                name="v6",
                containers=("paddleocr-v6",),
                health_ports=(7861,),
                start_timeout_s=300,
            ),
        )

        self.assertTrue(await manager.start("v6"))
        await manager.stop("v6")

        self.assertEqual(
            agent.calls,
            [("start", "paddleocr-v6"), ("stop", "paddleocr-v6")],
        )
        self.assertEqual(seen_ports, [7861])


class HealthTest(unittest.IsolatedAsyncioTestCase):
    async def test_both_vl_ports_must_be_in_200_to_399(self):
        cases = [
            ({7862: 200, 8118: 200}, True),
            ({7862: 200, 8118: 399}, True),
            ({7862: 302, 8118: 399}, True),
            ({7862: 200, 8118: 400}, False),
            ({7862: 500, 8118: 200}, False),
            ({7862: 200}, False),
        ]
        for statuses, expected in cases:
            with self.subTest(statuses=statuses):
                http = health_client(statuses)
                self.addAsyncCleanup(http.aclose)
                manager = EngineManager(
                    FakeAgent(), make_settings(), http_client=http
                )
                self.assertIs(await manager.health("vl"), expected)

    async def test_connection_error_is_not_ready(self):
        http = health_client({7862: 200, 8118: 200}, error_ports=(8118,))
        self.addAsyncCleanup(http.aclose)
        manager = EngineManager(FakeAgent(), make_settings(), http_client=http)

        self.assertFalse(await manager.health("vl"))

    async def test_unknown_engine_is_rejected(self):
        http = health_client({})
        self.addAsyncCleanup(http.aclose)
        manager = EngineManager(FakeAgent(), make_settings(), http_client=http)

        with self.assertRaises(UnknownEngine):
            await manager.health("mineru")
        with self.assertRaises(UnknownEngine):
            await manager.start("mineru")
        with self.assertRaises(UnknownEngine):
            await manager.stop("mineru")


class GpuFreeTest(unittest.IsolatedAsyncioTestCase):
    async def test_threshold_is_inclusive(self):
        http = health_client({})
        self.addAsyncCleanup(http.aclose)
        for used, expected in ((0, True), (1024, True), (1025, False)):
            with self.subTest(used=used):
                manager = EngineManager(
                    FakeAgent(gpu_used=used),
                    make_settings(),
                    http_client=http,
                )
                self.assertIs(await manager.gpu_free_ok(), expected)

    async def test_gpu_status_unavailable_is_not_free(self):
        http = health_client({})
        self.addAsyncCleanup(http.aclose)
        agent = FakeAgent()
        agent.gpu_error = GpuStatusUnavailable("gpu.list returned []")
        manager = EngineManager(agent, make_settings(), http_client=http)

        with self.assertRaises(GpuStatusUnavailable):
            await manager.gpu_free_ok()


class StartTimeoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_cleans_up_started_containers_and_raises(self):
        http = health_client({7862: 500, 8118: 500})
        self.addAsyncCleanup(http.aclose)
        clock = FakeClock()
        agent = FakeAgent()
        manager = EngineManager(
            agent,
            make_settings(vl_start_timeout_s=10),
            http_client=http,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            poll_interval_s=1,
        )

        with self.assertRaises(EngineStartTimeout) as raised:
            await manager.start("vl")

        self.assertIn("vl", str(raised.exception))
        self.assertGreaterEqual(clock.now, 10)
        self.assertIn(("stop", "paddle-vl18"), agent.calls)
        self.assertIn(("stop", "paddle-vlm-server"), agent.calls)


class StopAllTest(unittest.IsolatedAsyncioTestCase):
    async def test_stop_all_is_reverse_and_reports_success(self):
        http = health_client({})
        self.addAsyncCleanup(http.aclose)
        agent = FakeAgent()
        manager = EngineManager(agent, make_settings(), http_client=http)

        await manager.stop_all()

        self.assertEqual(
            agent.calls,
            [
                ("stop", "paddleocr-gpu"),
                ("stop", "paddle-vl18"),
                ("stop", "paddle-vlm-server"),
            ],
        )

    async def test_stop_all_failure_never_claims_success(self):
        http = health_client({})
        self.addAsyncCleanup(http.aclose)
        agent = FakeAgent(failures={("stop", "paddleocr-gpu")})
        manager = EngineManager(agent, make_settings(), http_client=http)

        with self.assertRaises(EngineStopError) as raised:
            await manager.stop_all()

        self.assertIn("v6", str(raised.exception))
        self.assertIn("v6", raised.exception.failures)


class EngineDryRunTest(unittest.IsolatedAsyncioTestCase):
    async def test_dry_run_start_is_denied_before_agent_http(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json={"ok": True, "data": {}})

        settings = make_settings(enabled=True, dry_run=True, takeover=True)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            agent = AgentClient(settings, "http://71:5578", client=http)
            manager = EngineManager(agent, settings, http_client=http)

            with self.assertRaises(ActionDenied):
                await manager.start("v6")
            with self.assertRaises(ActionDenied):
                await manager.stop("v6")

        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
