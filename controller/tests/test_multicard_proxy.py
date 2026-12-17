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
import copy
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
from controller.card_cleanup import CardCleaner
from controller.center_config import AllowedConfig, CenterConfigClient
from controller.config import ControllerSettings
from controller.front_proxy import (
    FrontProxy,
    NO_INSTANCE_WAIT_S,
    build_upstream_target,
    validate_request_path,
)
from controller.lease import LeaseClient, LeaseInfo
from controller.multicard import (
    AgentContainerBackend,
    DockerCliBackend,
    MultiCardService,
    StartupFailedError,
)
from controller.multicard_config import (
    MAX_CARD_SPECS_BYTES,
    CardEngineSpec,
    CardSpec,
    CardSpecs,
    load_card_specs,
)
from controller.service import WriteUnavailableError
from controller.tests.test_card_cleanup import TEST_CA_PEM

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
        self.states: dict[str, str] = {}
        self.fail_list = False

    async def start(self, name: str) -> None:
        self.started.append(name)

    async def stop(self, name: str) -> None:
        self.stopped.append(name)

    async def list_states(self) -> dict[str, str]:
        if self.fail_list:
            raise RuntimeError("docker ps failed")
        return dict(self.states)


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


    def test_request_path_and_target_validation(self) -> None:
        upstream = "http://127.0.0.1:17862"
        self.assertEqual(
            build_upstream_target(upstream, "/echo?foo=bar&x=1"),
            "http://127.0.0.1:17862/echo?foo=bar&x=1",
        )
        self.assertEqual(
            build_upstream_target(upstream, "/a%2Fb?x=%20"),
            "http://127.0.0.1:17862/a%2Fb?x=%20",
        )
        for bad_path in (
            "http://evil.example/x",
            "//evil.example/x",
            "/\\evil",
            "/a b",
            "/a\x00",
            "/path#frag",
            "",
            "relative",
        ):
            with self.subTest(path=bad_path):
                with self.assertRaises(ValueError):
                    validate_request_path(bad_path)
                with self.assertRaises(ValueError):
                    build_upstream_target(upstream, bad_path)
        for bad_upstream in (
            "http://127.0.0.1:17862/api",
            "http://user:pw@127.0.0.1:17862",
            "http://127.0.0.1:17862?x=1",
            "http://10.0.0.1:17862",
        ):
            with self.subTest(upstream=bad_upstream):
                with self.assertRaises(ValueError):
                    build_upstream_target(bad_upstream, "/x")

    async def test_proxy_rejects_non_origin_form_raw_path(self):
        front_vl = free_port()
        specs = make_card_specs(
            [],
            {"vl": f"127.0.0.1:{front_vl}", "v6": f"127.0.0.1:{free_port()}"},
            {},
        )
        service = ScriptedService(
            select_result=FakeSlot(0),
            upstreams={"vl": "http://127.0.0.1:17862"},
        )
        await self.start_proxy(service, specs, select_wait_s=0.01)

        for target in (b"//evil.example/x", b"http://evil.example/x"):
            with self.subTest(target=target):
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", front_vl
                )
                try:
                    writer.write(
                        b"GET " + target + b" HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\nConnection: close\r\n\r\n"
                    )
                    await writer.drain()
                    response = await asyncio.wait_for(
                        reader.read(), timeout=2
                    )
                finally:
                    writer.close()
                    await writer.wait_closed()
                self.assertTrue(
                    response.startswith(b"HTTP/1.1 400"), response[:80]
                )
        self.assertEqual(service.select_calls, [])
        self.assertEqual(service.release_calls, [])


class RealServiceProxyTest(FrontProxyTestBase):
    async def _make_harness(
        self,
        *,
        gpus=(0,),
        capacity: int = 1,
        select_wait_s: float = 0.05,
        backend=None,
        takeover_ok_path=None,
        start_service: bool = True,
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
        backend = backend if backend is not None else FakeBackend()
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
            takeover_ok_path=takeover_ok_path,
        )
        self.addAsyncCleanup(service.aclose)
        if start_service:
            await service.startup()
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
        # 两张卡各加载一个 VL 实例并保持 ensure 预约（网关先 ensure 再代理）。
        await asyncio.gather(
            h.service.ensure("vl", "seed-1", 5),
            h.service.ensure("vl", "seed-2", 5),
        )
        # gpu0 再加一个预约，使 gpu0 active_rids=2 > gpu1 active_rids=1。
        await h.service.touch("vl", "res-extra-0", "heartbeat")
        snap = h.service.snapshot()
        self.assertTrue(
            all(card["vl"]["state"] == "ready" for card in snap["cards"])
        )

        # 手动占用最少 active 的 gpu1 一个代理槽位。
        held = await h.service.select_proxy_instance("vl", wait_s=0)
        self.assertIsNotNone(held)
        self.assertEqual(held.gpu, 1)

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
            self.assertEqual(used_gpu, 0)
            states = {
                card["gpu"]: card["vl"]
                for card in h.service.snapshot()["cards"]
            }
            self.assertEqual(states[0]["active_requests"], 2)
            self.assertEqual(states[0]["proxy_active"], 1)
            self.assertEqual(states[0]["active"], 2)
            self.assertEqual(states[1]["active_requests"], 1)
            self.assertEqual(states[1]["proxy_active"], 1)
            self.assertEqual(states[1]["active"], 1)
            # gpu0 还有 1 个未消费预约；gpu1 预约已消费，满容量后返回 None。
            extra0 = await h.service.select_proxy_instance("vl", wait_s=0)
            self.assertIsNotNone(extra0)
            self.assertEqual(extra0.gpu, 0)
            self.assertIsNone(
                await h.service.select_proxy_instance("vl", wait_s=0)
            )
            h.blockers[0].set()
            status, body = await asyncio.wait_for(task, timeout=2)
            self.assertEqual((status, body), (200, "gpu-0"))

        states = {
            card["gpu"]: card["vl"] for card in h.service.snapshot()["cards"]
        }
        # 请求结束后仅释放它占用的 gpu0 槽位；手动占用的槽位仍在。
        self.assertEqual(states[0]["proxy_active"], 1)
        self.assertEqual(states[1]["proxy_active"], 1)
        self.assertTrue(h.service.release_proxy_selection(held))
        self.assertTrue(h.service.release_proxy_selection(extra0))
        states = {
            card["gpu"]: card["vl"] for card in h.service.snapshot()["cards"]
        }
        self.assertEqual(states[0]["proxy_active"], 0)
        self.assertEqual(states[1]["proxy_active"], 0)
        await h.service.touch("vl", "seed-1", "end")
        await h.service.touch("vl", "seed-2", "end")
        await h.service.touch("vl", "res-extra-0", "end")

    async def test_proxy_full_capacity_returns_503(self):
        h = await self._make_harness(gpus=(0,), capacity=1, select_wait_s=0.05)
        await h.service.ensure("vl", "seed", 5)
        held = await h.service.select_proxy_instance("vl", wait_s=0)
        self.assertIsNotNone(held)

        async with aiohttp.ClientSession() as client:
            status, body = await self._get(
                client, h.front["vl"], "/health"
            )
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body), {"error": "engine_not_loaded"})
        self.assertTrue(h.service.release_proxy_selection(held))
        await h.service.touch("vl", "seed", "end")

    async def test_proxy_cancellation_releases_proxy_active_synchronously(
        self,
    ):
        h = await self._make_harness(gpus=(0,), capacity=1)
        await h.service.ensure("vl", "seed", 5)
        entered = asyncio.Event()

        async def blocked(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        h.proxy._forward_to = blocked
        fake_request = SimpleNamespace(
            raw_path="/ocr", method="GET", headers={}
        )
        task = asyncio.create_task(
            h.proxy._forward("vl", fake_request)
        )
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

    async def test_startup_without_takeover_ok_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            takeover_ok = Path(tmp) / "takeover.ok"
            backend = FakeBackend()
            h = await self._make_harness(
                gpus=(0,),
                backend=backend,
                takeover_ok_path=takeover_ok,
                start_service=False,
            )
            running = h.specs.cards[0].vl.containers[0]
            backend.states = {running: "running"}
            await h.service.startup()
            self.assertEqual(backend.stopped, [])
            snap = h.service.snapshot()
            self.assertFalse(snap["write_operations_available"])
            self.assertEqual(snap["cards"][0]["vl"]["state"], "stop_failed")
            self.assertEqual(
                snap["cards"][0]["vl"]["last_error"], "write_unavailable"
            )
            self.assertFalse(
                h.service.health_snapshot()["write_operations_available"]
            )
            with self.assertRaises(WriteUnavailableError):
                await h.service.ensure("vl", "req-1", 5)

            takeover_ok.write_text("ok\n", encoding="utf-8")
            self.assertTrue(
                h.service.snapshot()["write_operations_available"]
            )
            await h.service.tick()
            self.assertEqual(backend.stopped, [running])
            self.assertEqual(backend.started, [])

    async def test_startup_failure_does_not_enter_writable(self):
        with tempfile.TemporaryDirectory() as tmp:
            takeover_ok = Path(tmp) / "takeover.ok"
            takeover_ok.write_text("ok\n", encoding="utf-8")
            backend = FakeBackend()
            backend.fail_list = True
            h = await self._make_harness(
                gpus=(0,),
                backend=backend,
                takeover_ok_path=takeover_ok,
                start_service=False,
            )
            with self.assertRaises(StartupFailedError):
                await h.service.startup()

            snap = h.service.snapshot()
            self.assertFalse(snap["write_operations_available"])
            self.assertEqual(snap["state"], "degraded")
            self.assertIn("startup_failed", snap["last_error"])
            with self.assertRaises(WriteUnavailableError):
                await h.service.ensure("vl", "req-1", 5)
            await h.service.touch("vl", "req-1", "start") if False else None
            with self.assertRaises(WriteUnavailableError):
                await h.service.touch("vl", "req-1", "start")
            await h.service.tick()
            self.assertEqual(backend.started, [])
            self.assertEqual(backend.stopped, [])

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


    def test_agent_and_center_url_validation(self) -> None:
        accepted = (
            ("loopback_ipv4", {}),
            (
                "loopback_ipv6",
                {"PADDLEOCR_CTRL_AGENT_URL": "http://[::1]:5578"},
            ),
            (
                "localhost_http",
                {"PADDLEOCR_CTRL_AGENT_URL": "http://localhost:5578"},
            ),
            (
                "lan_allowlisted",
                {
                    "PADDLEOCR_CTRL_AGENT_URL": "http://192.168.0.70:5578",
                    "PADDLEOCR_CTRL_AGENT_ALLOWED_HOSTS": "192.168.0.70",
                },
            ),
            (
                "https_agent",
                {
                    "PADDLEOCR_CTRL_AGENT_URL": "https://agent.example:5578"
                },
            ),
        )
        rejected = (
            ("http_domain", {"PADDLEOCR_CTRL_AGENT_URL": "http://agent.local:5578"}),
            ("http_external_ip", {"PADDLEOCR_CTRL_AGENT_URL": "http://8.8.8.8:5578"}),
            ("http_unspecified", {"PADDLEOCR_CTRL_AGENT_URL": "http://0.0.0.0:5578"}),
            ("http_multicast", {"PADDLEOCR_CTRL_AGENT_URL": "http://224.0.0.1:5578"}),
            ("lan_without_allowlist", {"PADDLEOCR_CTRL_AGENT_URL": "http://192.168.0.70:5578"}),
            ("agent_userinfo", {"PADDLEOCR_CTRL_AGENT_URL": "http://user:pw@127.0.0.1:5578"}),
            ("agent_query", {"PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578?x=1"}),
            ("agent_fragment", {"PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578#f"}),
            ("agent_path", {"PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578/agent"}),
            ("agent_scheme", {"PADDLEOCR_CTRL_AGENT_URL": "ftp://127.0.0.1:5578"}),
            ("agent_port", {"PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:99999"}),
            (
                "allowlist_domain",
                {
                    "PADDLEOCR_CTRL_AGENT_URL": "http://192.168.0.70:5578",
                    "PADDLEOCR_CTRL_AGENT_ALLOWED_HOSTS": "agent.local",
                },
            ),
            ("center_http", {"PADDLEOCR_CTRL_CENTER_URL": "http://127.0.0.1:8443"}),
            ("center_userinfo", {"PADDLEOCR_CTRL_CENTER_URL": "https://u@127.0.0.1:8443"}),
            ("center_query", {"PADDLEOCR_CTRL_CENTER_URL": "https://127.0.0.1:8443?x=1"}),
            ("center_fragment", {"PADDLEOCR_CTRL_CENTER_URL": "https://127.0.0.1:8443#f"}),
            ("center_path", {"PADDLEOCR_CTRL_CENTER_URL": "https://127.0.0.1:8443/api"}),
            ("center_no_host", {"PADDLEOCR_CTRL_CENTER_URL": "https://"}),
        )

        async def build_ok():
            for name, overrides in accepted:
                with self.subTest(name=name):
                    runtime = build_runtime(
                        self._settings(), self._env(**overrides)
                    )
                    try:
                        self.assertIsInstance(
                            runtime.service, MultiCardService
                        )
                    finally:
                        await runtime.service.aclose()
                        await runtime.aclose()

        asyncio.run(build_ok())

        for name, overrides in rejected:
            with self.subTest(name=name):
                with self.assertRaises(ConfigError):
                    build_runtime(self._settings(), self._env(**overrides))

    def test_cleanup_url_builds_card_cleaner_from_env_and_fails_closed(self) -> None:
        token = self._write_secret("imagehub.token")
        url = "https://127.0.0.1:5569/api/internal/image/release"
        env = self._env(
            PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
            PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(token),
            PADDLEOCR_CTRL_CARD_CLEANUP_TIMEOUT_S="12",
            PADDLEOCR_CTRL_CARD_CLEANUP_WAIT_S="7",
        )

        async def scenario() -> None:
            runtime = build_runtime(self._settings(), env)
            try:
                cleaner = runtime.service._card_cleaner
                self.assertIsInstance(cleaner, CardCleaner)
                self.assertEqual(cleaner._url, url)
                self.assertEqual(cleaner._token, "credential-token")
                self.assertEqual(cleaner._timeout_s, 12.0)
                self.assertEqual(cleaner._wait_s, 7.0)
                self.assertNotIn(
                    "credential-token",
                    json.dumps(runtime.service.snapshot()),
                )
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario())

        settings = self._settings(
            card_cleanup_url=url,
            card_cleanup_token_file=token,
            card_cleanup_timeout_s=5,
            card_cleanup_wait_s=6,
        )

        async def scenario_settings() -> None:
            runtime = build_runtime(settings, self._env())
            try:
                cleaner = runtime.service._card_cleaner
                self.assertEqual(cleaner._url, url)
                self.assertEqual(cleaner._timeout_s, 5.0)
                self.assertEqual(cleaner._wait_s, 6.0)
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario_settings())

        missing = self.tmp / "missing-cleanup.token"
        for bad_env in (
            self._env(
                PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
                PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(missing),
            ),
            self._env(
                PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
                PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=None,
            ),
            self._env(
                PADDLEOCR_CTRL_CARD_CLEANUP_URL="http://10.0.0.5:5569/release",
                PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(token),
            ),
            self._env(
                PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
                PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(token),
                PADDLEOCR_CTRL_CARD_CLEANUP_CA_FILE=str(
                    self.tmp / "missing-ca.pem"
                ),
            ),
            self._env(
                PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
                PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(token),
                PADDLEOCR_CTRL_CARD_CLEANUP_TIMEOUT_S="-1",
            ),
        ):
            env_copy = {k: v for k, v in bad_env.items() if v is not None}
            with self.assertRaises(ConfigError):
                build_runtime(self._settings(), env_copy)
        # 显式空 URL 时不需要 token 文件，也不启用清理。
        async def scenario_empty() -> None:
            runtime = build_runtime(
                self._settings(), self._env()
            )
            try:
                cleaner = runtime.service._card_cleaner
                self.assertEqual(cleaner._url, "")
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario_empty())

        wide = self.tmp / "wide-imagehub.token"
        wide.write_text("credential-token\n", encoding="utf-8")
        os.chmod(wide, 0o644)
        with self.assertRaises(ConfigError):
            build_runtime(
                self._settings(),
                self._env(
                    PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
                    PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(wide),
                ),
            )

        # 配置 URL 时 CA 必须是安全普通文件（符号链接/group-writable 拒绝）。
        ca = self.tmp / "imagehub.crt"
        ca.write_text(TEST_CA_PEM, encoding="utf-8")
        os.chmod(ca, 0o644)

        async def scenario_valid_ca() -> None:
            import ssl

            runtime = build_runtime(
                self._settings(),
                self._env(
                    PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
                    PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(token),
                    PADDLEOCR_CTRL_CARD_CLEANUP_CA_FILE=str(ca),
                ),
            )
            try:
                self.assertIsInstance(
                    runtime.service._card_cleaner._ssl_context,
                    ssl.SSLContext,
                )
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario_valid_ca())

        ca_link = self.tmp / "imagehub-link.crt"
        ca_link.symlink_to(ca)
        with self.assertRaises(ConfigError):
            build_runtime(
                self._settings(),
                self._env(
                    PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
                    PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(token),
                    PADDLEOCR_CTRL_CARD_CLEANUP_CA_FILE=str(ca_link),
                ),
            )
        os.chmod(ca, 0o664)
        with self.assertRaises(ConfigError):
            build_runtime(
                self._settings(),
                self._env(
                    PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
                    PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(token),
                    PADDLEOCR_CTRL_CARD_CLEANUP_CA_FILE=str(ca),
                ),
            )

    def test_unconfigured_cleanup_ignores_leftover_env(self) -> None:
        env = self._env(
            PADDLEOCR_CTRL_MULTICARD="1",
            PADDLEOCR_CTRL_CARD_SPECS_FILE=str(self.cards_file),
            PADDLEOCR_CTRL_CARD_CLEANUP_CA_FILE=str(
                self.tmp / "missing-ca.pem"
            ),
            PADDLEOCR_CTRL_CARD_CLEANUP_TIMEOUT_S="-1",
            PADDLEOCR_CTRL_CARD_CLEANUP_WAIT_S="not-a-number",
        )
        with mock.patch.dict(os.environ, env, clear=True):
            settings = ControllerSettings.from_env()
        self.assertEqual(settings.card_cleanup_timeout_s, 30.0)
        self.assertEqual(settings.card_cleanup_wait_s, 30.0)
        self.assertTrue(settings.multicard)

        async def scenario() -> None:
            runtime = build_runtime(settings, env)
            try:
                cleaner = runtime.service._card_cleaner
                self.assertEqual(cleaner._url, "")
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario())

        token = self._write_secret("imagehub-strict.token")
        url = "https://127.0.0.1:5569/api/internal/image/release"
        bad_env = self._env(
            PADDLEOCR_CTRL_MULTICARD="1",
            PADDLEOCR_CTRL_CARD_SPECS_FILE=str(self.cards_file),
            PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
            PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(token),
            PADDLEOCR_CTRL_CARD_CLEANUP_TIMEOUT_S="not-a-number",
        )
        with mock.patch.dict(os.environ, bad_env, clear=True):
            strict_settings = ControllerSettings.from_env()
        with self.assertRaises(ConfigError):
            build_runtime(strict_settings, bad_env)

    def test_takeover_ok_file_controls_multicard_write_gate(self) -> None:
        takeover_ok = self.tmp / "takeover.ok"
        settings = self._settings(
            enabled=True,
            dry_run=False,
            takeover=True,
            controller_token_file="/etc/paddleocr/controller.token",
        )
        env = self._env(
            PADDLEOCR_CTRL_TAKEOVER_OK_FILE=str(takeover_ok)
        )

        async def scenario() -> None:
            runtime = build_runtime(settings, env)
            try:
                self.assertFalse(
                    runtime.service.snapshot()[
                        "write_operations_available"
                    ]
                )
                takeover_ok.write_text("ok\n", encoding="utf-8")
                self.assertTrue(
                    runtime.service.snapshot()[
                        "write_operations_available"
                    ]
                )
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario())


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

    def _load_payload(self, payload) -> None:
        path = self._write(
            "layout.json", text=json.dumps(payload)
        )
        load_card_specs(path)

    def test_front_and_upstream_uniqueness_and_conflicts(self) -> None:
        base = json.loads(self.valid_text)

        def case(name: str, mutate) -> None:
            payload = copy.deepcopy(base)
            mutate(payload)
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    self._load_payload(payload)

        case(
            "same_front_listen",
            lambda p: p["front"]["v6"].update(listen="127.0.0.1:7862"),
        )
        case(
            "front_localhost_conflict",
            lambda p: p["front"]["v6"].update(listen="localhost:7862"),
        )
        case(
            "same_card_upstream",
            lambda p: p["cards"]["0"]["v6"].update(
                upstream="http://127.0.0.1:17862"
            ),
        )
        case(
            "upstream_equals_front",
            lambda p: p["cards"]["0"]["vl"].update(
                upstream="http://127.0.0.1:7862"
            ),
        )
        case(
            "duplicate_container",
            lambda p: p["cards"]["0"]["v6"].update(containers=["vl-0"]),
        )
        case(
            "upstream_path",
            lambda p: p["cards"]["0"]["vl"].update(
                upstream="http://127.0.0.1:17862/api"
            ),
        )
        case(
            "upstream_query",
            lambda p: p["cards"]["0"]["vl"].update(
                upstream="http://127.0.0.1:17862?x=1"
            ),
        )

        payload = copy.deepcopy(base)
        payload["cards"]["1"] = copy.deepcopy(payload["cards"]["0"])
        payload["cards"]["1"]["vl"].update(
            containers=["vl-1"],
            upstream="http://127.0.0.1:27862",
            health_urls=["http://127.0.0.1:27862/health"],
        )
        payload["cards"]["1"]["v6"].update(
            containers=["v6-1"],
            upstream="http://127.0.0.1:25561",
            health_urls=["http://127.0.0.1:25561/health"],
        )
        payload["cards"]["1"]["vl"]["upstream"] = "http://127.0.0.1:17862"
        with self.subTest(name="duplicate_upstream_across_cards"):
            with self.assertRaises(ValueError):
                self._load_payload(payload)

    def test_invalid_utf8_bytes_are_rejected(self) -> None:
        path = self.tmp / "bad-utf8.json"
        path.write_bytes(b"\xff\xfe{}")
        os.chmod(path, 0o600)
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
            "PADDLEOCR_CTRL_AGENT_ALLOWED_HOSTS",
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
