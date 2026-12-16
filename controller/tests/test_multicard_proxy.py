"""多卡控制器前端代理与入口接线测试（Task 3）。

覆盖：
- FrontProxy 两站点按 engine 选择实例、流式转发、最小 active 与容量占用；
- 无可用实例等待 5 秒后返回 503 ``engine_not_loaded``；
- 拒绝非回环 upstream；
- API ``_snapshot_fields`` 透传 ``cards/leases/config`` 且 legacy 输出不变，
  ``create_app`` 兼容异步 ``ensure/touch``；
- ``build_runtime`` 在 multicard=1 时选择 ``MultiCardService`` + ``FrontProxy``，
  cards 文件缺失/非法 fail-closed；
- deploy 多卡示例与 env 模板注释项。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from controller.__main__ import ConfigError, build_runtime
from controller.api import _snapshot_fields, create_app
from controller.center_config import AllowedConfig, CenterConfigClient
from controller.config import ControllerSettings
from controller.front_proxy import FrontProxy, NO_INSTANCE_WAIT_S
from controller.lease import LeaseClient, LeaseInfo
from controller.multicard import (
    AgentContainerBackend,
    DockerCliBackend,
    MultiCardService,
)
from controller.multicard_config import (
    MAX_CARD_SPECS_BYTES,
    CardEngineSpec,
    CardSpec,
    CardSpecs,
    load_card_specs,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = REPO_ROOT / "deploy"
CARDS_EXAMPLE = DEPLOY_DIR / "paddleocr-cards.example.json"
ENV_EXAMPLE = DEPLOY_DIR / "paddleocr-controller.env.example"

TOKEN = "controller-test-token-0123456789"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_settings(**overrides) -> ControllerSettings:
    values = {
        "enabled": True,
        "dry_run": False,
        "takeover": True,
        "lease_ttl_s": 3600,
        "idle_grace_s": 5,
        "stop_retry_base_s": 1,
        "release_retry_base_s": 1,
        "gpu_free_mb_threshold": 1024,
        "instance_capacity": 1,
        "config_ttl_s": 60,
        "controller_token_file": "/etc/paddleocr/controller.token",
    }
    values.update(overrides)
    with mock.patch.dict(os.environ, {}, clear=True):
        return ControllerSettings(**values)


def make_engine_spec(port: int) -> CardEngineSpec:
    return CardEngineSpec(
        containers=(f"container-{port}",),
        health_urls=(f"http://127.0.0.1:{port}/health",),
        upstream=f"http://127.0.0.1:{port}",
    )


def make_card_specs(gpus, front: dict[str, str], ports: dict[int, dict]):
    cards = {}
    for gpu in gpus:
        cards[gpu] = CardSpec(
            gpu=gpu,
            vl=make_engine_spec(ports[gpu]["vl"]),
            v6=make_engine_spec(ports[gpu]["v6"]),
        )
    return CardSpecs(
        front={
            engine: {"listen": front[engine]} for engine in ("vl", "v6")
        },
        cards=cards,
    )


async def start_site(app: web.Application):
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    return runner, port


class FakeLeaseClient:
    def __init__(self, ttl_s: int = 3600) -> None:
        self.ttl_s = ttl_s
        self._next = 0

    async def acquire(self, wait_s, *, gpus=None, group_id=None):
        self._next += 1
        return LeaseInfo(
            lease_id=f"lease-{gpus[0]}-{self._next}",
            epoch=1,
            server_id="server-70",
            gpus=list(gpus),
            workers=1,
            expires_at=time.time() + self.ttl_s,
            group_id=group_id or "default",
        )

    async def renew(self, lease):
        return lease

    async def release(self, lease):
        return None


class FakeAgent:
    def __init__(self) -> None:
        self.used_mb = 0

    async def gpu_used_mb(self, gpu_index):
        return self.used_mb


class FakeBackend:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.stopped: list[str] = []

    async def start(self, name: str) -> None:
        self.started.append(name)

    async def stop(self, name: str) -> None:
        self.stopped.append(name)

    async def list_states(self) -> dict[str, str]:
        return {}


class FakeCenterConfig:
    def __init__(self, allowed: AllowedConfig) -> None:
        self.allowed = allowed

    async def fetch(self) -> AllowedConfig:
        return self.allowed


async def healthy_get(url: str) -> int:
    return 200


class FakeSlot:
    def __init__(self, gpu: int) -> None:
        self.gpu = gpu


class ScriptedService:
    """最小代理服务替身：记录选择/释放，按脚本返回实例。"""

    def __init__(self, *, select_result=None, upstreams=None) -> None:
        self.select_result = select_result
        self.upstreams = upstreams or {}
        self.select_calls: list[tuple[str, float]] = []
        self.release_calls: list[tuple[str, int]] = []

    async def select_proxy_instance(self, engine, *, wait_s=0.0):
        self.select_calls.append((engine, wait_s))
        if callable(self.select_result):
            return self.select_result(engine)
        return self.select_result

    async def release_proxy_instance(self, engine, gpu) -> None:
        self.release_calls.append((engine, gpu))

    def instance_upstream(self, engine, gpu) -> str:
        return self.upstreams[engine]


class FrontProxyTestBase(unittest.IsolatedAsyncioTestCase):
    async def start_proxy(self, service, card_specs, **kwargs) -> FrontProxy:
        proxy = FrontProxy(service, card_specs, **kwargs)
        await proxy.start()
        self.addAsyncCleanup(proxy.aclose)
        return proxy


class ProxyRoutingAndStreamingTest(FrontProxyTestBase):
    async def test_proxy_routes_vl_and_v6_sites_by_engine(self):
        received: list[tuple[str, str]] = []

        async def make_upstream(label: str) -> int:
            app = web.Application()

            async def handler(request: web.Request) -> web.Response:
                received.append((label, request.path))
                return web.Response(text=f"from-{label}")

            app.router.add_route("*", "/{tail:.*}", handler)
            runner, port = await start_site(app)
            self.addAsyncCleanup(runner.cleanup)
            return port

        vl_port = await make_upstream("vl")
        v6_port = await make_upstream("v6")
        front_vl = free_port()
        front_v6 = free_port()
        specs = make_card_specs(
            [0],
            {
                "vl": f"127.0.0.1:{front_vl}",
                "v6": f"127.0.0.1:{front_v6}",
            },
            {0: {"vl": vl_port, "v6": v6_port}},
        )
        service = ScriptedService(
            select_result=FakeSlot(0),
            upstreams={
                "vl": f"http://127.0.0.1:{vl_port}",
                "v6": f"http://127.0.0.1:{v6_port}",
            },
        )
        await self.start_proxy(service, specs, select_wait_s=0.01)

        async with aiohttp.ClientSession() as client:
            async with client.get(
                f"http://127.0.0.1:{front_vl}/health"
            ) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(await resp.text(), "from-vl")
            async with client.get(
                f"http://127.0.0.1:{front_v6}/ocr"
            ) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(await resp.text(), "from-v6")

        self.assertEqual(
            [engine for engine, _ in service.select_calls], ["vl", "v6"]
        )
        self.assertEqual(
            service.release_calls, [("vl", 0), ("v6", 0)]
        )
        self.assertEqual(
            sorted(received), [("v6", "/ocr"), ("vl", "/health")]
        )

    async def test_proxy_forwards_method_path_headers_and_body(self):
        captured: dict = {}

        async def echo(request: web.Request) -> web.Response:
            body = await request.read()
            captured.update(
                {
                    "method": request.method,
                    "raw_path": request.raw_path,
                    "header": request.headers.get("X-Custom"),
                    "content_type": request.headers.get("Content-Type"),
                    "body": body,
                }
            )
            return web.json_response(
                {"echo": captured["raw_path"]},
                status=201,
                headers={"X-Upstream": "yes"},
            )

        upstream_app = web.Application()
        upstream_app.router.add_post("/echo", echo)
        runner, upstream_port = await start_site(upstream_app)
        self.addAsyncCleanup(runner.cleanup)

        front_vl = free_port()
        specs = make_card_specs(
            [0],
            {"vl": f"127.0.0.1:{front_vl}", "v6": f"127.0.0.1:{free_port()}"},
            {0: {"vl": upstream_port, "v6": free_port()}},
        )
        service = ScriptedService(
            select_result=FakeSlot(0),
            upstreams={
                "vl": f"http://127.0.0.1:{upstream_port}",
                "v6": "http://127.0.0.1:1",
            },
        )
        await self.start_proxy(service, specs, select_wait_s=0.01)

        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"http://127.0.0.1:{front_vl}/echo?foo=bar&x=1",
                data=b"hello-body",
                headers={
                    "X-Custom": "abc",
                    "Content-Type": "text/plain",
                },
            ) as resp:
                self.assertEqual(resp.status, 201)
                self.assertEqual(resp.headers.get("X-Upstream"), "yes")
                payload = await resp.json()
                self.assertEqual(payload["echo"], "/echo?foo=bar&x=1")

        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["raw_path"], "/echo?foo=bar&x=1")
        self.assertEqual(captured["header"], "abc")
        self.assertEqual(captured["content_type"], "text/plain")
        self.assertEqual(captured["body"], b"hello-body")
        self.assertEqual(service.release_calls, [("vl", 0)])

    async def test_proxy_streams_request_body_chunks(self):
        chunks_received: list[bytes] = []

        async def upstream_handler(
            request: web.Request,
        ) -> web.Response:
            async for chunk in request.content.iter_chunked(4):
                if chunk:
                    chunks_received.append(chunk)
            return web.Response(text="ok")

        upstream_app = web.Application()
        upstream_app.router.add_post("/upload", upstream_handler)
        runner, upstream_port = await start_site(upstream_app)
        self.addAsyncCleanup(runner.cleanup)

        front_vl = free_port()
        specs = make_card_specs(
            [0],
            {"vl": f"127.0.0.1:{front_vl}", "v6": f"127.0.0.1:{free_port()}"},
            {0: {"vl": upstream_port, "v6": free_port()}},
        )
        service = ScriptedService(
            select_result=FakeSlot(0),
            upstreams={
                "vl": f"http://127.0.0.1:{upstream_port}",
                "v6": "http://127.0.0.1:1",
            },
        )
        await self.start_proxy(service, specs, select_wait_s=0.01)

        async def body_iter():
            yield b"chunk1-"
            await asyncio.sleep(0)
            yield b"chunk2"

        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"http://127.0.0.1:{front_vl}/upload",
                data=body_iter(),
            ) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(await resp.text(), "ok")

        self.assertEqual(b"".join(chunks_received), b"chunk1-chunk2")
        self.assertEqual(service.release_calls, [("vl", 0)])

    async def test_proxy_does_not_add_accept_encoding(self):
        captured = {}

        async def handler(request: web.Request) -> web.Response:
            if request.path == "/health":
                return web.Response(text="ok")
            captured["accept_encoding"] = request.headers.get(
                "Accept-Encoding"
            )
            return web.Response(text="ok")

        upstream_app = web.Application()
        upstream_app.router.add_route("*", "/{tail:.*}", handler)
        runner, upstream_port = await start_site(upstream_app)
        self.addAsyncCleanup(runner.cleanup)

        front_vl = free_port()
        specs = make_card_specs(
            [0],
            {"vl": f"127.0.0.1:{front_vl}", "v6": f"127.0.0.1:{free_port()}"},
            {0: {"vl": upstream_port, "v6": free_port()}},
        )
        service = ScriptedService(
            select_result=FakeSlot(0),
            upstreams={
                "vl": f"http://127.0.0.1:{upstream_port}",
                "v6": "http://127.0.0.1:1",
            },
        )
        await self.start_proxy(service, specs, select_wait_s=0.01)

        async with aiohttp.ClientSession(
            skip_auto_headers={"Accept-Encoding"}
        ) as client:
            async with client.get(
                f"http://127.0.0.1:{front_vl}/echo"
            ) as resp:
                self.assertEqual(resp.status, 200)
                await resp.read()

        self.assertIsNone(captured["accept_encoding"])

    async def test_proxy_streams_response_chunks_incrementally(self):
        chunk1_sent = asyncio.Event()
        release_chunk2 = asyncio.Event()

        async def stream_handler(request: web.Request) -> web.StreamResponse:
            response = web.StreamResponse(
                status=200, headers={"Content-Type": "text/plain"}
            )
            await response.prepare(request)
            await response.write(b"part1-")
            chunk1_sent.set()
            await release_chunk2.wait()
            await response.write(b"part2")
            await response.write_eof()
            return response

        upstream_app = web.Application()
        upstream_app.router.add_get("/stream", stream_handler)
        runner, upstream_port = await start_site(upstream_app)
        self.addAsyncCleanup(runner.cleanup)

        front_vl = free_port()
        specs = make_card_specs(
            [0],
            {"vl": f"127.0.0.1:{front_vl}", "v6": f"127.0.0.1:{free_port()}"},
            {0: {"vl": upstream_port, "v6": free_port()}},
        )
        service = ScriptedService(
            select_result=FakeSlot(0),
            upstreams={
                "vl": f"http://127.0.0.1:{upstream_port}",
                "v6": "http://127.0.0.1:1",
            },
        )
        await self.start_proxy(service, specs, select_wait_s=0.01)

        async with aiohttp.ClientSession() as client:
            async with client.get(
                f"http://127.0.0.1:{front_vl}/stream"
            ) as resp:
                self.assertEqual(resp.status, 200)
                await asyncio.wait_for(chunk1_sent.wait(), timeout=2)
                first = await asyncio.wait_for(
                    resp.content.readany(), timeout=2
                )
                self.assertEqual(first, b"part1-")
                release_chunk2.set()
                rest = await resp.read()
                self.assertEqual(rest, b"part2")

        self.assertEqual(service.release_calls, [("vl", 0)])

    async def test_proxy_waits_5s_and_returns_503_when_no_instance(self):
        front_vl = free_port()
        specs = make_card_specs(
            [],
            {"vl": f"127.0.0.1:{front_vl}", "v6": f"127.0.0.1:{free_port()}"},
            {},
        )
        service = ScriptedService(select_result=None)
        await self.start_proxy(service, specs)

        async with aiohttp.ClientSession() as client:
            async with client.get(
                f"http://127.0.0.1:{front_vl}/health"
            ) as resp:
                self.assertEqual(resp.status, 503)
                self.assertEqual(
                    await resp.json(), {"error": "engine_not_loaded"}
                )

        self.assertEqual(len(service.select_calls), 1)
        self.assertEqual(service.select_calls[0][0], "vl")
        self.assertEqual(service.select_calls[0][1], NO_INSTANCE_WAIT_S)
        self.assertEqual(NO_INSTANCE_WAIT_S, 5.0)
        self.assertEqual(service.release_calls, [])

    async def test_proxy_rejects_non_loopback_upstream(self):
        front_vl = free_port()
        specs = make_card_specs(
            [],
            {"vl": f"127.0.0.1:{front_vl}", "v6": f"127.0.0.1:{free_port()}"},
            {},
        )
        service = ScriptedService(
            select_result=FakeSlot(0),
            upstreams={"vl": "http://192.168.0.50:17862"},
        )
        await self.start_proxy(service, specs, select_wait_s=0.01)

        async with aiohttp.ClientSession() as client:
            async with client.get(
                f"http://127.0.0.1:{front_vl}/health"
            ) as resp:
                self.assertEqual(resp.status, 502)
                self.assertEqual(
                    await resp.json(), {"error": "invalid_upstream"}
                )

        self.assertEqual(service.release_calls, [("vl", 0)])


class RealServiceProxyTest(FrontProxyTestBase):
    async def _make_harness(
        self, *, gpus=(0,), capacity: int = 1, select_wait_s: float = 0.05
    ):
        upstream_ports = {}
        received: list[tuple[int, str]] = []
        blockers: dict[int, asyncio.Event] = {}
        for gpu in gpus:
            app = web.Application()
            event = asyncio.Event()
            event.set()
            blockers[gpu] = event

            async def handler(
                request: web.Request, gpu=gpu
            ) -> web.Response:
                if request.path == "/health":
                    return web.Response(text="ok")
                received.append((gpu, request.path))
                await blockers[gpu].wait()
                return web.Response(text=f"gpu-{gpu}")

            app.router.add_route("*", "/{tail:.*}", handler)
            runner, port = await start_site(app)
            self.addAsyncCleanup(runner.cleanup)
            upstream_ports[gpu] = {"port": port}

        ports = {
            gpu: {
                "vl": upstream_ports[gpu]["port"],
                "v6": free_port(),
            }
            for gpu in gpus
        }
        front = {
            "vl": f"127.0.0.1:{free_port()}",
            "v6": f"127.0.0.1:{free_port()}",
        }
        specs = make_card_specs(gpus, front, ports)
        settings = make_settings(instance_capacity=capacity)
        lease = FakeLeaseClient(settings.lease_ttl_s)
        agent = FakeAgent()
        backend = FakeBackend()
        center_config = FakeCenterConfig(
            AllowedConfig(
                server_id="server-70",
                epoch=1,
                revision=1,
                vl_gpus=tuple(gpus),
                v6_gpus=tuple(gpus),
            )
        )
        service = MultiCardService(
            settings,
            specs,
            lease,
            agent,
            backend,
            center_config,
            sleep=asyncio.sleep,
            http_get=healthy_get,
        )
        await service.startup()
        self.addAsyncCleanup(service.aclose)
        proxy = FrontProxy(
            service, specs, select_wait_s=select_wait_s
        )
        await proxy.start()
        self.addAsyncCleanup(proxy.aclose)

        async def _release_blockers() -> None:
            for event in blockers.values():
                event.set()

        self.addAsyncCleanup(_release_blockers)
        return SimpleNamespace(
            service=service,
            specs=specs,
            front=front,
            received=received,
            blockers=blockers,
            agent=agent,
            proxy=proxy,
        )

    async def test_proxy_holds_capacity_and_releases_and_prefers_least_active(
        self,
    ):
        h = await self._make_harness(gpus=(0, 1), capacity=2)
        # 两张卡各加载一个 VL 实例并释放 seed 请求。
        await asyncio.gather(
            h.service.ensure("vl", "seed-1", 5),
            h.service.ensure("vl", "seed-2", 5),
        )
        await h.service.touch("vl", "seed-1", "end")
        await h.service.touch("vl", "seed-2", "end")
        snap = h.service.snapshot()
        self.assertTrue(
            all(card["vl"]["state"] == "ready" for card in snap["cards"])
        )

        # 手动占用 gpu0 一个代理槽位，使 gpu0 active=1 > gpu1 active=0。
        held = await h.service.select_proxy_instance("vl", wait_s=0)
        self.assertEqual(held.gpu, 0)

        # 转发期间代理槽位占用容量，请求结束后释放。
        h.blockers[0].clear()
        h.blockers[1].clear()
        async with aiohttp.ClientSession() as client:
            task = asyncio.create_task(
                self._get(client, h.front["vl"], "/ocr")
            )
            for _ in range(200):
                if h.received:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(h.received)
            used_gpu = h.received[0][0]
            self.assertEqual(used_gpu, 1)
            states = {
                card["gpu"]: card["vl"]
                for card in h.service.snapshot()["cards"]
            }
            self.assertEqual(states[1]["proxy_active"], 1)
            self.assertEqual(states[1]["active"], 1)
            self.assertEqual(states[0]["proxy_active"], 1)
            # 两卡各剩 1 个空位：依次占满后再选择必须返回 None。
            extra0 = await h.service.select_proxy_instance("vl", wait_s=0)
            self.assertEqual(extra0.gpu, 0)
            extra1 = await h.service.select_proxy_instance("vl", wait_s=0)
            self.assertEqual(extra1.gpu, 1)
            self.assertIsNone(
                await h.service.select_proxy_instance("vl", wait_s=0)
            )
            h.blockers[1].set()
            status, body = await asyncio.wait_for(task, timeout=2)
            self.assertEqual((status, body), (200, "gpu-1"))

        states = {
            card["gpu"]: card["vl"] for card in h.service.snapshot()["cards"]
        }
        # 请求结束后仅释放它占用的 gpu1 槽位；手动占用的槽位仍在。
        self.assertEqual(states[1]["proxy_active"], 1)
        self.assertEqual(states[0]["proxy_active"], 2)
        await h.service.release_proxy_instance("vl", 0)
        await h.service.release_proxy_instance("vl", 0)
        await h.service.release_proxy_instance("vl", 1)
        states = {
            card["gpu"]: card["vl"] for card in h.service.snapshot()["cards"]
        }
        self.assertEqual(states[0]["proxy_active"], 0)
        self.assertEqual(states[1]["proxy_active"], 0)

    async def test_proxy_full_capacity_returns_503(self):
        h = await self._make_harness(gpus=(0,), capacity=1, select_wait_s=0.05)
        await h.service.ensure("vl", "seed", 5)
        await h.service.touch("vl", "seed", "end")
        held = await h.service.select_proxy_instance("vl", wait_s=0)
        self.assertIsNotNone(held)

        async with aiohttp.ClientSession() as client:
            status, body = await self._get(
                client, h.front["vl"], "/health"
            )
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body), {"error": "engine_not_loaded"})
        await h.service.release_proxy_instance("vl", 0)

    async def test_proxy_cancellation_releases_proxy_active_synchronously(
        self,
    ):
        h = await self._make_harness(gpus=(0,), capacity=1)
        await h.service.ensure("vl", "seed", 5)
        await h.service.touch("vl", "seed", "end")
        entered = asyncio.Event()

        async def blocked(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        h.proxy._forward_to = blocked
        task = asyncio.create_task(h.proxy._forward("vl", object()))
        await asyncio.wait_for(entered.wait(), timeout=2)
        states = {
            card["gpu"]: card["vl"] for card in h.service.snapshot()["cards"]
        }
        self.assertEqual(states[0]["proxy_active"], 1)

        # 持锁迫使异步 release 路径阻塞；同步 release 必须不受影响。
        async with h.service._lock:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1)
            states = {
                card["gpu"]: card["vl"]
                for card in h.service.snapshot()["cards"]
            }
            self.assertEqual(states[0]["proxy_active"], 0)

    async def test_proxy_client_disconnect_releases_proxy_active(self):
        h = await self._make_harness(gpus=(0,), capacity=1)
        await h.service.ensure("vl", "seed", 5)
        await h.service.touch("vl", "seed", "end")
        h.blockers[0].clear()
        session = aiohttp.ClientSession()
        self.addAsyncCleanup(session.close)

        async def request_once():
            try:
                async with session.get(
                    f"http://{h.front['vl']}/ocr"
                ) as resp:
                    await resp.read()
            except Exception:
                pass

        request_task = asyncio.create_task(request_once())
        for _ in range(200):
            if h.received:
                break
            await asyncio.sleep(0.01)
        self.assertTrue(h.received)
        states = {
            card["gpu"]: card["vl"] for card in h.service.snapshot()["cards"]
        }
        self.assertEqual(states[0]["proxy_active"], 1)

        request_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request_task
        h.blockers[0].set()
        for _ in range(100):
            states = {
                card["gpu"]: card["vl"]
                for card in h.service.snapshot()["cards"]
            }
            if states[0]["proxy_active"] == 0:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(states[0]["proxy_active"], 0)

    async def test_stale_selection_does_not_release_reused_slot(self):
        h = await self._make_harness(gpus=(0,), capacity=1)
        await h.service.ensure("vl", "seed", 5)
        await h.service.touch("vl", "seed", "end")
        stale = await h.service.select_proxy_instance("vl", wait_s=0)
        self.assertIsNotNone(stale)
        self.assertEqual(stale.gpu, 0)
        self.assertEqual(
            h.service.snapshot()["cards"][0]["vl"]["proxy_active"], 1
        )

        # 租约丢失清理并重新加载同一卡/同一槽位：代次必须变化。
        card = h.service._cards[0]
        await h.service._handle_lease_lost(card, "lease_lost")
        await h.service.ensure("vl", "fresh", 5)
        await h.service.touch("vl", "fresh", "end")
        fresh = await h.service.select_proxy_instance("vl", wait_s=0)
        self.assertIsNotNone(fresh)
        self.assertEqual(fresh.gpu, 0)
        self.assertGreater(fresh.epoch, stale.epoch)
        self.assertEqual(
            h.service.snapshot()["cards"][0]["vl"]["proxy_active"], 1
        )

        # 旧代次释放不得误减新实例占用。
        await h.service.release_proxy_instance(
            "vl", 0, epoch=stale.epoch
        )
        self.assertEqual(
            h.service.snapshot()["cards"][0]["vl"]["proxy_active"], 1
        )
        self.assertFalse(h.service.release_proxy_selection(stale))
        self.assertEqual(
            h.service.snapshot()["cards"][0]["vl"]["proxy_active"], 1
        )

        self.assertTrue(h.service.release_proxy_selection(fresh))
        self.assertEqual(
            h.service.snapshot()["cards"][0]["vl"]["proxy_active"], 0
        )

    async def _get(self, client, base: str, path: str):
        async with client.get(f"http://{base}{path}") as resp:
            return resp.status, await resp.text()


class ApiSnapshotCompatTest(unittest.IsolatedAsyncioTestCase):
    def test_snapshot_fields_passthrough_and_legacy_unchanged(self):
        legacy = {
            "state": "ready",
            "enabled": True,
            "engines": {"vl": {}, "v6": {}},
            "gpu_free": True,
        }
        legacy_payload = _snapshot_fields(legacy)
        for field in ("cards", "leases", "config"):
            self.assertNotIn(field, legacy_payload)

        cards = [{"gpu": 0, "vl": {"state": "ready"}}]
        leases = [{"gpu": 0, "lease_id": "lease-1"}]
        config = {"server_id": "server-70", "allowed": {"vl": [0]}}
        enriched = dict(
            legacy, cards=cards, leases=leases, config=config
        )
        payload = _snapshot_fields(enriched)
        self.assertEqual(payload["cards"], cards)
        self.assertEqual(payload["leases"], leases)
        self.assertEqual(payload["config"], config)
        self.assertEqual(payload["gpu"], {"free": True})

    async def test_create_app_accepts_async_multicard_service(self):
        cards = [{"gpu": 0, "vl": {"state": "ready"}, "v6": {}}]
        leases = [{"gpu": 0, "lease_id": "lease-1"}]
        config = {"server_id": "server-70"}
        snapshot = {
            "state": "ready",
            "enabled": True,
            "dry_run": False,
            "takeover": True,
            "write_operations_available": True,
            "lease": None,
            "engines": {"vl": {}, "v6": {}},
            "inflight": {"total": 0, "vl": 0, "v6": 0},
            "ensure_waiters": 0,
            "operation": None,
            "recovery_until": None,
            "last_error": None,
            "gpu_free": True,
            "startup_pending": False,
            "owner_verified": False,
            "cards": cards,
            "leases": leases,
            "config": config,
        }

        class AsyncService:
            supports_engine_both = False

            def __init__(self) -> None:
                self.touch_calls = []

            def snapshot(self):
                return snapshot

            def health_snapshot(self):
                return {
                    "state": "ready",
                    "startup_pending": False,
                    "lease_held": True,
                    "engines": {"vl": {}, "v6": {}},
                    "inflight": {"total": 0, "vl": 0, "v6": 0},
                    "gpu_free": True,
                }

            async def ensure(self, engine, request_id, wait_s):
                return snapshot

            async def touch(self, engine, request_id, phase):
                self.touch_calls.append((engine, request_id, phase))
                return {
                    "engine": engine,
                    "phase": phase,
                    "active_count": 0,
                    "state": "ready",
                }

        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "controller.token"
            token_file.write_text(f"{TOKEN}\n", encoding="utf-8")
            os.chmod(token_file, 0o600)
            settings = ControllerSettings(
                controller_token_file=token_file,
                enabled=True,
                dry_run=False,
                takeover=True,
            )
            service = AsyncService()
            app = create_app(settings, service, version="9.9.9")
            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            self.addAsyncCleanup(client.close)

            response = await client.get(
                "/status", headers={"X-Controller-Token": TOKEN}
            )
            self.assertEqual(response.status, 200)
            payload = await response.json()
            self.assertEqual(payload["cards"], cards)
            self.assertEqual(payload["leases"], leases)
            self.assertEqual(payload["config"], config)

            response = await client.post(
                "/touch",
                json={
                    "engine": "vl",
                    "request_id": "req-1",
                    "phase": "heartbeat",
                },
                headers={"X-Controller-Token": TOKEN},
            )
            self.assertEqual(response.status, 200)
            body = await response.json()
            self.assertEqual(body["phase"], "heartbeat")
            self.assertEqual(
                service.touch_calls, [("vl", "req-1", "heartbeat")]
            )

            response = await client.post(
                "/ensure",
                json={
                    "engine": "both",
                    "request_id": "req-both",
                    "wait_s": 10,
                },
                headers={"X-Controller-Token": TOKEN},
            )
            self.assertEqual(response.status, 400)
            self.assertEqual(
                (await response.json())["error"],
                "engine_both_unsupported",
            )

            response = await client.post(
                "/warmup",
                json={"engine": "vl"},
                headers={"X-Controller-Token": TOKEN},
            )
            self.assertEqual(response.status, 503)
            self.assertEqual(
                (await response.json())["error"], "unsupported_operation"
            )


class BuildRuntimeMulticardTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cards_file = self.tmp / "cards.json"
        self.cards_file.write_text(
            json.dumps(
                {
                    "front": {
                        "vl": {"listen": "127.0.0.1:7862"},
                        "v6": {"listen": "127.0.0.1:5561"},
                    },
                    "cards": {
                        "0": {
                            "vl": {
                                "containers": ["paddle-vlm-server-0"],
                                "health_urls": [
                                    "http://127.0.0.1:17862/health"
                                ],
                                "upstream": "http://127.0.0.1:17862",
                            },
                            "v6": {
                                "containers": ["paddleocr-gpu-0"],
                                "health_urls": [
                                    "http://127.0.0.1:15561/health"
                                ],
                                "upstream": "http://127.0.0.1:15561",
                            },
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        os.chmod(self.cards_file, 0o600)
        self.center_token = self._write_secret("center.token")
        self.agent_token = self._write_secret("agent.token")

    def _write_secret(self, name: str) -> Path:
        path = self.tmp / name
        path.write_text("credential-token\n", encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def _env(self, **overrides) -> dict[str, str]:
        env = {
            "PADDLEOCR_CTRL_CENTER_URL": "https://127.0.0.1:8443",
            "PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578",
            "PADDLEOCR_CTRL_CENTER_TOKEN_FILE": str(self.center_token),
            "PADDLEOCR_CTRL_AGENT_TOKEN_FILE": str(self.agent_token),
            "PADDLEOCR_CTRL_STATE_FILE": str(self.tmp / "state.json"),
            "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE": str(
                self.tmp / "recovery.lock"
            ),
            "PADDLEOCR_CTRL_TAKEOVER_OK_FILE": str(self.tmp / "takeover.ok"),
        }
        env.update(overrides)
        return env

    def _settings(self, **overrides) -> ControllerSettings:
        values = {
            "enabled": True,
            "dry_run": True,
            "takeover": False,
            "multicard": True,
            "card_specs_file": self.cards_file,
        }
        values.update(overrides)
        return ControllerSettings(**values)

    def test_multicard_builds_multicard_service_and_front_proxy(self) -> None:
        async def scenario() -> None:
            runtime = build_runtime(self._settings(), self._env())
            try:
                self.assertIsInstance(runtime.service, MultiCardService)
                self.assertIsInstance(runtime.front_proxy, FrontProxy)
                self.assertIsInstance(
                    runtime.center_config, CenterConfigClient
                )
                self.assertIsInstance(runtime.lease, LeaseClient)
                self.assertIsNotNone(runtime.agent)
                self.assertTrue(runtime.multicard)
                self.assertIsNone(runtime.engines)
                self.assertEqual(
                    runtime.service.card_specs.front["vl"]["listen"],
                    "127.0.0.1:7862",
                )
                # 默认 agent 后端。
                self.assertIsInstance(
                    runtime.service._backend, AgentContainerBackend
                )
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario())

    def test_docker_backend_selected(self) -> None:
        async def scenario() -> None:
            settings = self._settings(container_backend="docker")
            runtime = build_runtime(settings, self._env())
            try:
                self.assertIsInstance(
                    runtime.service._backend, DockerCliBackend
                )
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario())

    def test_legacy_settings_still_build_controller_service(self) -> None:
        from controller.service import ControllerService

        async def scenario() -> None:
            settings = self._settings(
                multicard=False, card_specs_file=None
            )
            runtime = build_runtime(settings, self._env())
            try:
                self.assertIsInstance(runtime.service, ControllerService)
                self.assertFalse(runtime.multicard)
                self.assertIsNone(runtime.front_proxy)
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario())

    def test_missing_cards_file_setting_fails_closed(self) -> None:
        with self.assertRaises(ConfigError):
            build_runtime(
                self._settings(card_specs_file=None), self._env()
            )

    def test_missing_cards_file_path_fails_closed(self) -> None:
        with self.assertRaises(ConfigError):
            build_runtime(
                self._settings(
                    card_specs_file=self.tmp / "missing.json"
                ),
                self._env(),
            )

    def test_invalid_cards_file_content_fails_closed(self) -> None:
        bad = self.tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        os.chmod(bad, 0o600)
        with self.assertRaises(ConfigError):
            build_runtime(
                self._settings(card_specs_file=bad), self._env()
            )

        structurally_bad = self.tmp / "bad-shape.json"
        structurally_bad.write_text(
            json.dumps({"front": {}, "cards": {}}), encoding="utf-8"
        )
        os.chmod(structurally_bad, 0o600)
        with self.assertRaises(ConfigError):
            build_runtime(
                self._settings(card_specs_file=structurally_bad),
                self._env(),
            )


    def test_insecure_cards_files_fail_closed(self) -> None:
        target = self.tmp / "target.json"
        target.write_text(self.cards_file.read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(target, 0o600)
        link = self.tmp / "link.json"
        link.symlink_to(target)
        wide = self.tmp / "wide.json"
        wide.write_text(self.cards_file.read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(wide, 0o644)
        oversized = self.tmp / "large.json"
        oversized.write_bytes(b"{" + b" " * MAX_CARD_SPECS_BYTES)
        os.chmod(oversized, 0o600)

        for path in (link, wide, oversized):
            with self.subTest(path=path.name):
                with self.assertRaises(ConfigError):
                    build_runtime(
                        self._settings(card_specs_file=path), self._env()
                    )


class CardsFileSecurityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.valid_text = json.dumps(
            {
                "front": {
                    "vl": {"listen": "127.0.0.1:7862"},
                    "v6": {"listen": "127.0.0.1:5561"},
                },
                "cards": {
                    "0": {
                        "vl": {
                            "containers": ["vl-0"],
                            "health_urls": ["http://127.0.0.1:17862/health"],
                            "upstream": "http://127.0.0.1:17862",
                        },
                        "v6": {
                            "containers": ["v6-0"],
                            "health_urls": ["http://127.0.0.1:15561/health"],
                            "upstream": "http://127.0.0.1:15561",
                        },
                    }
                },
            }
        )

    def _write(self, name: str, mode: int = 0o600, text=None) -> Path:
        path = self.tmp / name
        path.write_text(
            self.valid_text if text is None else text, encoding="utf-8"
        )
        os.chmod(path, mode)
        return path

    def test_secure_0600_regular_file_loads(self) -> None:
        specs = load_card_specs(self._write("cards.json"))
        self.assertEqual(set(specs.cards), {0})

    def test_symlink_is_rejected(self) -> None:
        target = self._write("target.json")
        link = self.tmp / "link.json"
        link.symlink_to(target)
        with self.assertRaises(ValueError):
            load_card_specs(link)

    def test_insecure_permissions_are_rejected(self) -> None:
        for mode in (0o644, 0o640, 0o604, 0o700, 0o400, 0o4600):
            with self.subTest(mode=oct(mode)):
                path = self._write(f"cards-{mode:o}.json", mode=mode)
                with self.assertRaises(ValueError):
                    load_card_specs(path)

    def test_non_regular_files_are_rejected_without_blocking(self) -> None:
        with self.subTest(kind="directory"):
            with self.assertRaises(ValueError):
                load_card_specs(self.tmp)
        fifo = self.tmp / "cards.fifo"
        os.mkfifo(fifo)
        with self.subTest(kind="fifo"):
            with self.assertRaises(ValueError):
                load_card_specs(fifo)

    def test_oversized_empty_and_relative_paths_are_rejected(self) -> None:
        oversized = self.tmp / "large.json"
        oversized.write_bytes(b"{" + b" " * MAX_CARD_SPECS_BYTES)
        os.chmod(oversized, 0o600)
        with self.assertRaises(ValueError):
            load_card_specs(oversized)
        empty = self._write("empty.json", text="")
        with self.assertRaises(ValueError):
            load_card_specs(empty)
        valid = self._write("cards.json")
        with self.assertRaises(ValueError):
            load_card_specs(Path(os.path.relpath(valid, Path.cwd())))


class DeployMulticardArtifactsTest(unittest.TestCase):
    def test_cards_example_matches_design_and_loads(self) -> None:
        self.assertTrue(CARDS_EXAMPLE.is_file())
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "cards.json"
            copy.write_bytes(CARDS_EXAMPLE.read_bytes())
            os.chmod(copy, 0o600)
            specs = load_card_specs(copy)
        self.assertEqual(specs.front["vl"]["listen"], "127.0.0.1:7862")
        self.assertEqual(specs.front["v6"]["listen"], "127.0.0.1:5561")
        self.assertEqual(set(specs.cards), {0})
        card0 = specs.cards[0]
        self.assertEqual(
            card0.vl.containers,
            ("paddle-vlm-server-0", "paddle-vl18-0"),
        )
        self.assertEqual(card0.vl.upstream, "http://127.0.0.1:17862")
        self.assertEqual(card0.v6.containers, ("paddleocr-gpu-0",))
        self.assertEqual(card0.v6.upstream, "http://127.0.0.1:15561")

    def test_env_example_mentions_multicard_as_commented_options(self) -> None:
        source = ENV_EXAMPLE.read_text(encoding="utf-8")
        for key in (
            "PADDLEOCR_CTRL_MULTICARD",
            "PADDLEOCR_CTRL_CARD_SPECS_FILE",
            "PADDLEOCR_CTRL_INSTANCE_CAPACITY",
            "PADDLEOCR_CTRL_CONFIG_TTL_S",
            "PADDLEOCR_CTRL_CONTAINER_BACKEND",
        ):
            self.assertIn(key, source)
        active_lines = [
            line.strip()
            for line in source.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertFalse(
            any(
                line.startswith("PADDLEOCR_CTRL_MULTICARD=")
                for line in active_lines
            )
        )
