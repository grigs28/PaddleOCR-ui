"""本机 PA 入口（5562）placement/直连/健康/安全测试。"""

from __future__ import annotations

import asyncio
import json
import socket
import unittest
from types import SimpleNamespace
from unittest import mock

import aiohttp
from aiohttp import web

from controller.center_config import AllowedConfig, placement_group_id
from controller.config import ControllerSettings
from controller.multicard import (
    PlacementConflictError,
    PlacementNotAdmittedError,
    PlacementRejectedError,
    PlacementReservation,
    PlacementTimeoutError,
    PlacementUnavailableError,
)
from controller.multicard_config import CardEngineSpec, CardSpec, CardSpecs
from controller.pa_ingress import (
    PaIngress,
    parse_ingress_listen,
    parse_placement_headers,
    validate_host_header,
    validate_ingress_path,
)
from controller.tests.test_multicard_service import (
    FakeBackend,
    FakeClock,
    FakeLeaseClient,
    ServiceHarness,
    make_settings as make_service_settings,
)

TOKEN = "controller-secret-token-0123456789"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_ingress_settings(listen="", **overrides) -> ControllerSettings:
    values = {
        "enabled": True,
        "dry_run": False,
        "takeover": True,
        "multicard": True,
        "controller_token_file": "/etc/paddleocr/controller.token",
        "idle_grace_s": 15,
        "ingress_listen": listen,
    }
    values.update(overrides)
    return make_service_settings(**values)


def make_engine_spec(port: int) -> CardEngineSpec:
    return CardEngineSpec(
        containers=(f"c-{port}",),
        health_urls=(f"http://127.0.0.1:{port}/health",),
        upstream=f"http://127.0.0.1:{port}",
    )


def make_specs(gpus=(0,), front_ports=None, upstream_ports=None) -> CardSpecs:
    cards = {
        gpu: CardSpec(
            gpu=gpu,
            vl=make_engine_spec(
                (upstream_ports or {}).get(gpu, {}).get(
                    "vl", 17000 + gpu * 10
                )
            ),
            v6=make_engine_spec(
                (upstream_ports or {}).get(gpu, {}).get(
                    "v6", 18000 + gpu * 10
                )
            ),
        )
        for gpu in gpus
    }
    front_ports = front_ports or {"vl": 7862, "v6": 5561}
    return CardSpecs(
        front={
            "vl": {"listen": f"127.0.0.1:{front_ports['vl']}"},
            "v6": {"listen": f"127.0.0.1:{front_ports['v6']}"},
        },
        cards=cards,
    )


def placement_headers(gpu: int, engine: str, **overrides) -> dict[str, str]:
    headers = {
        "X-Aster-Placement-Id": "plc_test_1",
        "X-Aster-Request-Id": "req-1",
        "X-Aster-Attempt-Id": "att-1",
        "X-Aster-Model": engine,
        "X-Aster-Group-Id": placement_group_id([gpu]),
        "X-Aster-Gpus": json.dumps([gpu]),
        "X-Aster-Workers": "1",
        "X-Aster-Mem-Budget-Mb": "0",
    }
    headers.update(overrides)
    return headers


async def start_site(app: web.Application):
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, int(runner.addresses[0][1])


async def start_echo_server(handler_factory=None):
    received = []
    app = web.Application(client_max_size=0)

    async def default_handler(request: web.Request) -> web.Response:
        body = await request.read()
        received.append(
            {
                "method": request.method,
                "path": request.raw_path,
                "headers": dict(request.headers),
                "body": body,
            }
        )
        return web.Response(
            body=b"upstream:" + body,
            status=200,
            headers={"X-Upstream": "yes"},
        )

    app.router.add_route(
        "*", "/{tail:.*}", handler_factory or default_handler
    )
    runner, port = await start_site(app)
    return runner, port, received


class ScriptedAdoptService:
    def __init__(self, upstreams=None, *, adopt_error=None):
        self.upstreams = upstreams or {}
        self.adopt_error = adopt_error
        self.adopt_calls = []
        self.release_calls = []
        self.adopt_delay = 0.0

    async def adopt_placement(self, placement, *, wait_s=None):
        self.adopt_calls.append((dict(placement), wait_s))
        if self.adopt_delay:
            await asyncio.sleep(self.adopt_delay)
        if self.adopt_error is not None:
            raise self.adopt_error
        gpu = placement["gpus"][0]
        return PlacementReservation(
            engine=placement["model"],
            gpu=gpu,
            epoch=1,
            token="plc:test",
            lease_id="lease-test",
            lease_epoch=1,
        )

    def release_placement_selection(self, reservation):
        self.release_calls.append(reservation)
        return True

    def instance_upstream(self, engine, gpu):
        return self.upstreams[(gpu, engine)]

    def health_snapshot(self):
        return {
            "state": "ready",
            "engines": {
                "vl": {"state": "ready", "loaded": True},
                "v6": {"state": "idle", "loaded": False},
            },
            "inflight": {"total": 1, "vl": 1, "v6": 0},
            "ensure_waiters": 0,
        }


class IngressTestBase(unittest.IsolatedAsyncioTestCase):
    async def start_ingress(
        self,
        service,
        specs,
        settings=None,
        **kwargs,
    ) -> PaIngress:
        listen = f"127.0.0.1:{free_port()}"
        if settings is None:
            settings = make_ingress_settings(listen=listen)
        ingress = PaIngress(service, specs, settings, **kwargs)
        await ingress.start()
        self.addAsyncCleanup(ingress.aclose)
        self._ingress = ingress
        self._base = f"http://127.0.0.1:{ingress.address[1]}"
        return ingress


class PlacementIngressTest(IngressTestBase):
    async def test_placement_streams_to_card_upstream_and_releases(self):
        runner, upstream_port, received = await start_echo_server()
        self.addAsyncCleanup(runner.cleanup)
        service = ScriptedAdoptService(
            upstreams={(0, "vl"): f"http://127.0.0.1:{upstream_port}"}
        )
        specs = make_specs(gpus=(0,))
        await self.start_ingress(service, specs)
        body = json.dumps({"file": "A" * 200000}).encode()
        headers = placement_headers(0, "vl")
        headers["Content-Type"] = "application/json"
        headers["X-Custom"] = "kept"
        headers["X-PA-Internal-Request-Id"] = "forged-client-id"

        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{self._base}/layout-parsing",
                data=body,
                headers=headers,
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get("X-Upstream"), "yes")
                text = await response.text()

        self.assertEqual(text, "upstream:" + body.decode())
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["method"], "POST")
        self.assertEqual(received[0]["path"], "/layout-parsing")
        self.assertEqual(received[0]["headers"].get("X-Custom"), "kept")
        self.assertIsNone(
            received[0]["headers"].get("X-PA-Internal-Request-Id")
        )
        self.assertEqual(json.loads(received[0]["body"]), {"file": "A" * 200000})
        self.assertEqual(len(service.adopt_calls), 1)
        placement, wait_s = service.adopt_calls[0]
        self.assertEqual(placement["domain"], "PADDLEOCR")
        self.assertEqual(placement["model"], "vl")
        self.assertEqual(placement["gpus"], [0])
        self.assertEqual(placement["group_id"], placement_group_id([0]))
        self.assertEqual(placement["placement_id"], "plc_test_1")
        self.assertEqual(placement["request_id"], "req-1")
        self.assertEqual(placement["attempt_id"], "att-1")
        self.assertEqual(placement["workers"], 1)
        self.assertEqual(placement["mem_budget_mb"], 0)
        self.assertEqual(wait_s, 600.0)
        self.assertEqual(len(service.release_calls), 1)

    async def test_placement_ocr_engine_and_model_mismatch(self):
        runner, upstream_port, received = await start_echo_server()
        self.addAsyncCleanup(runner.cleanup)
        service = ScriptedAdoptService(
            upstreams={(0, "v6"): f"http://127.0.0.1:{upstream_port}"}
        )
        await self.start_ingress(service, make_specs(gpus=(0,)))

        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{self._base}/ocr",
                data=b"{}",
                headers=placement_headers(0, "v6"),
            ) as response:
                self.assertEqual(response.status, 200)
                await response.read()
            # 路径/模型不匹配 fail-closed not_admitted。
            async with client.post(
                f"{self._base}/ocr",
                data=b"{}",
                headers=placement_headers(0, "vl"),
            ) as response:
                self.assertEqual(response.status, 400)
                self.assertEqual(
                    response.headers.get(
                        "X-Aster-Not-Admitted-Retryable"
                    ),
                    "0",
                )
                payload = await response.json()
                self.assertEqual(
                    payload,
                    {
                        "error": "not_admitted",
                        "executed": False,
                        "placement_id": "plc_test_1",
                    },
                )
        self.assertEqual(service.adopt_calls[0][0]["model"], "v6")
        self.assertEqual(len(received), 1)

    async def test_placement_headers_missing_or_invalid_fail_closed(self):
        service = ScriptedAdoptService()
        await self.start_ingress(service, make_specs(gpus=(0,)))
        base_headers = placement_headers(0, "vl")
        bad_cases = []
        for name in list(base_headers):
            if name == "X-Aster-Mem-Budget-Mb":
                # 新契约：mem 头缺省按 0（另行单测）。
                continue
            mutated = dict(base_headers)
            mutated.pop(name)
            bad_cases.append(mutated)
        for name, value in (
            ("X-Aster-Placement-Id", "bad"),
            ("X-Aster-Placement-Id", "plc_" + "a" * 130),
            ("X-Aster-Request-Id", ""),
            ("X-Aster-Model", "v6"),
            ("X-Aster-Group-Id", "grp-wrong"),
            ("X-Aster-Gpus", "0"),
            ("X-Aster-Gpus", "[]"),
            ("X-Aster-Gpus", "[0, 1]"),
            ("X-Aster-Gpus", "[1]"),
            ("X-Aster-Gpus", "[true]"),
            ("X-Aster-Gpus", "[0, 0]"),
            ("X-Aster-Workers", "0"),
            ("X-Aster-Workers", "-1"),
            ("X-Aster-Workers", "01"),
            ("X-Aster-Workers", "abc"),
            ("X-Aster-Mem-Budget-Mb", "-1"),
            ("X-Aster-Mem-Budget-Mb", "00"),
        ):
            mutated = dict(base_headers)
            mutated[name] = value
            bad_cases.append(mutated)
        # 部分 placement 头（仅有其他 X-Aster-* 头）也 fail-closed。
        bad_cases.append({"X-Aster-Model": "vl"})

        async with aiohttp.ClientSession() as client:
            for index, headers in enumerate(bad_cases):
                with self.subTest(index=index, headers=headers):
                    async with client.post(
                        f"{self._base}/layout-parsing",
                        data=b"{}",
                        headers=headers,
                    ) as response:
                        self.assertEqual(response.status, 400)
                        self.assertEqual(
                            response.headers.get(
                                "X-Aster-Not-Admitted-Retryable"
                            ),
                            "0",
                        )
                        expected_pid = headers.get(
                            "X-Aster-Placement-Id", ""
                        ).strip()[:256]
                        self.assertEqual(
                            await response.json(),
                            {
                                "error": "not_admitted",
                                "executed": False,
                                "placement_id": expected_pid,
                            },
                        )
        self.assertEqual(service.adopt_calls, [])
        self.assertEqual(service.release_calls, [])

    async def test_placement_not_admitted_and_normal_error_mapping(self):
        not_admitted_cases = [
            (
                PlacementNotAdmittedError(
                    "secret detail",
                    http_status=400,
                    retryable=False,
                    placement_id="plc_test_1",
                ),
                400,
                "0",
            ),
            (
                PlacementNotAdmittedError(
                    "secret detail",
                    http_status=503,
                    retryable=True,
                    placement_id="plc_test_1",
                ),
                503,
                "1",
            ),
        ]
        for exc, status, retryable in not_admitted_cases:
            with self.subTest(exc=exc):
                runner, upstream_port, _ = await start_echo_server()
                self.addAsyncCleanup(runner.cleanup)
                service = ScriptedAdoptService(
                    upstreams={
                        (0, "vl"): f"http://127.0.0.1:{upstream_port}"
                    },
                    adopt_error=exc,
                )
                await self.start_ingress(service, make_specs(gpus=(0,)))
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        f"{self._base}/layout-parsing",
                        data=b"{}",
                        headers=placement_headers(0, "vl"),
                    ) as response:
                        self.assertEqual(response.status, status)
                        self.assertEqual(
                            response.headers.get(
                                "X-Aster-Not-Admitted-Retryable"
                            ),
                            retryable,
                        )
                        payload = await response.json()
                        self.assertEqual(
                            payload,
                            {
                                "error": "not_admitted",
                                "executed": False,
                                "placement_id": "plc_test_1",
                            },
                        )
                        self.assertNotIn("secret detail", json.dumps(payload))
                self.assertEqual(service.release_calls, [])

        normal_cases = [
            (PlacementConflictError("secret detail"), 409, "placement_conflict"),
            (
                PlacementUnavailableError(
                    "card_cleanup_busy", code="card_cleanup_busy"
                ),
                503,
                "card_cleanup_busy",
            ),
            (
                PlacementUnavailableError(
                    "adopt_invalid_response", code="adopt_invalid_response"
                ),
                503,
                "adopt_invalid_response",
            ),
            (PlacementTimeoutError("secret detail"), 504, "placement_timeout"),
        ]
        for exc, status, code in normal_cases:
            with self.subTest(exc=exc):
                runner, upstream_port, _ = await start_echo_server()
                self.addAsyncCleanup(runner.cleanup)
                service = ScriptedAdoptService(
                    upstreams={
                        (0, "vl"): f"http://127.0.0.1:{upstream_port}"
                    },
                    adopt_error=exc,
                )
                await self.start_ingress(service, make_specs(gpus=(0,)))
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        f"{self._base}/layout-parsing",
                        data=b"{}",
                        headers=placement_headers(0, "vl"),
                    ) as response:
                        self.assertEqual(response.status, status)
                        payload = await response.json()
                        self.assertEqual(payload, {"error": code})
                        self.assertNotIn("secret detail", json.dumps(payload))
                        self.assertNotEqual(payload.get("error"), "not_admitted")
                        self.assertNotIn("executed", payload)
                self.assertEqual(service.release_calls, [])

    async def test_placement_upstream_error_returns_502_and_releases(self):
        async def broken_handler(request):
            return web.Response(status=500, text="secret upstream body")

        runner, upstream_port, _ = await start_echo_server(broken_handler)
        self.addAsyncCleanup(runner.cleanup)
        service = ScriptedAdoptService(
            upstreams={(0, "vl"): f"http://127.0.0.1:{upstream_port}"}
        )
        await self.start_ingress(service, make_specs(gpus=(0,)))
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{self._base}/layout-parsing",
                data=b"{}",
                headers=placement_headers(0, "vl"),
            ) as response:
                # 上游真实返回 500：状态码/响应体透传（非代理错误），占用释放。
                self.assertEqual(response.status, 500)
                self.assertEqual(await response.text(), "secret upstream body")
        self.assertEqual(len(service.release_calls), 1)

    async def test_placement_no_redirect_follow(self):
        async def redirect_handler(request):
            return web.Response(
                status=302, headers={"Location": "http://127.0.0.1:1/else"}
            )

        runner, upstream_port, _ = await start_echo_server(redirect_handler)
        self.addAsyncCleanup(runner.cleanup)
        service = ScriptedAdoptService(
            upstreams={(0, "vl"): f"http://127.0.0.1:{upstream_port}"}
        )
        await self.start_ingress(service, make_specs(gpus=(0,)))
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{self._base}/layout-parsing",
                data=b"{}",
                headers=placement_headers(0, "vl"),
                allow_redirects=False,
            ) as response:
                self.assertEqual(response.status, 302)
                self.assertEqual(
                    response.headers.get("Location"),
                    "http://127.0.0.1:1/else",
                )
        self.assertEqual(len(service.release_calls), 1)

    async def test_placement_streams_response_chunks(self):
        release_event = asyncio.Event()

        async def stream_handler(request):
            response = web.StreamResponse(status=200)
            await response.prepare(request)
            for chunk in (b"chunk-1", b"chunk-2", b"chunk-3"):
                await response.write(chunk)
                await asyncio.sleep(0.01)
            await response.write_eof()
            return response

        runner, upstream_port, _ = await start_echo_server(stream_handler)
        self.addAsyncCleanup(runner.cleanup)
        service = ScriptedAdoptService(
            upstreams={(0, "vl"): f"http://127.0.0.1:{upstream_port}"}
        )
        await self.start_ingress(service, make_specs(gpus=(0,)))
        chunks = []
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{self._base}/layout-parsing",
                data=b"{}",
                headers=placement_headers(0, "vl"),
            ) as response:
                self.assertEqual(response.status, 200)
                async for chunk in response.content.iter_any():
                    chunks.append(chunk)
        self.assertEqual(b"".join(chunks), b"chunk-1chunk-2chunk-3")
        for _ in range(100):
            if service.release_calls:
                break
            await asyncio.sleep(0.005)
        self.assertEqual(len(service.release_calls), 1)

    async def test_placement_upstream_connection_failure_returns_502_and_releases(self):
        dead_port = free_port()
        service = ScriptedAdoptService(
            upstreams={(0, "vl"): f"http://127.0.0.1:{dead_port}"}
        )
        await self.start_ingress(service, make_specs(gpus=(0,)))
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{self._base}/layout-parsing",
                data=b"{}",
                headers=placement_headers(0, "vl"),
            ) as response:
                self.assertEqual(response.status, 502)
                self.assertEqual(
                    await response.json(), {"error": "upstream_error"}
                )
        self.assertEqual(len(service.release_calls), 1)

    async def test_placement_cancel_disconnect_releases_reservation(self):
        upstream_started = asyncio.Event()
        allow_finish = asyncio.Event()

        async def slow_handler(request):
            response = web.StreamResponse(status=200)
            await response.prepare(request)
            upstream_started.set()
            await allow_finish.wait()
            await response.write(b"done")
            await response.write_eof()
            return response

        runner, upstream_port, _ = await start_echo_server(slow_handler)
        self.addAsyncCleanup(runner.cleanup)
        service = ScriptedAdoptService(
            upstreams={(0, "vl"): f"http://127.0.0.1:{upstream_port}"}
        )
        service.adopt_delay = 0.0
        await self.start_ingress(service, make_specs(gpus=(0,)))

        client = aiohttp.ClientSession()
        request_task = asyncio.create_task(
            client.post(
                f"{self._base}/layout-parsing",
                data=b"{}",
                headers=placement_headers(0, "vl"),
            )
        )
        await asyncio.wait_for(upstream_started.wait(), 2)
        # 取消客户端请求/断开连接后，入口 finally 必须释放占用。
        request_task.cancel()
        try:
            await request_task
        except (asyncio.CancelledError, Exception):
            pass
        await client.close()
        allow_finish.set()
        for _ in range(200):
            if service.release_calls:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(len(service.release_calls), 1)


class DirectCompatibilityTest(IngressTestBase):
    async def _direct_harness(self):
        controller_calls = []
        app = web.Application()

        async def controller_handler(request: web.Request):
            body = await request.json()
            controller_calls.append(
                (
                    request.path,
                    body,
                    request.headers.get("X-Controller-Token"),
                )
            )
            return web.json_response({"ok": True})

        app.router.add_post("/ensure", controller_handler)
        app.router.add_post("/touch", controller_handler)
        controller_runner, controller_port = await start_site(app)
        self.addAsyncCleanup(controller_runner.cleanup)

        front_runner, front_port, front_received = await start_echo_server()
        self.addAsyncCleanup(front_runner.cleanup)
        specs = make_specs(
            gpus=(0,),
            front_ports={"vl": front_port, "v6": front_port},
        )
        service = ScriptedAdoptService()
        service.adopt_placement = mock.AsyncMock(
            side_effect=AssertionError("direct path must not call adopt")
        )
        await self.start_ingress(
            service,
            specs,
            controller_url=f"http://127.0.0.1:{controller_port}",
            controller_token=TOKEN,
            ensure_wait_s=5,
        )
        return controller_calls, front_received, service

    async def test_direct_request_uses_ensure_touch_and_front_proxy(self):
        controller_calls, front_received, service = await self._direct_harness()
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{self._base}/layout-parsing",
                data=b"direct-body",
                headers={
                    "Content-Type": "application/json",
                    "X-PA-Internal-Request-Id": "forged-client-id",
                },
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.text(), "upstream:direct-body")

        self.assertFalse(service.adopt_placement.called)
        self.assertEqual(len(front_received), 1)
        self.assertEqual(front_received[0]["path"], "/layout-parsing")
        self.assertEqual(
            front_received[0]["headers"].get(
                "X-PA-Internal-Request-Id"
            ),
            controller_calls[0][1]["request_id"],
        )
        self.assertNotEqual(
            front_received[0]["headers"].get(
                "X-PA-Internal-Request-Id"
            ),
            "forged-client-id",
        )
        paths = [item[0] for item in controller_calls]
        self.assertEqual(paths, ["/ensure", "/touch", "/touch"])
        ensure_body = controller_calls[0][1]
        touch_bodies = [item[1] for item in controller_calls[1:]]
        self.assertEqual(ensure_body["engine"], "vl")
        self.assertEqual(ensure_body["wait_s"], 5)
        self.assertGreater(len(ensure_body["request_id"]), 0)
        self.assertEqual(touch_bodies[0]["phase"], "start")
        self.assertEqual(touch_bodies[1]["phase"], "end")
        for _, _, token in controller_calls:
            self.assertEqual(token, TOKEN)
        for item in controller_calls:
            self.assertEqual(item[1]["request_id"], ensure_body["request_id"])

    async def test_direct_controller_error_maps_and_no_adopt(self):
        async def fail_handler(request):
            return web.json_response({"error": "lease_wait_timeout"}, status=504)

        app = web.Application()
        app.router.add_post("/ensure", fail_handler)
        app.router.add_post("/touch", fail_handler)
        runner, port = await start_site(app)
        self.addAsyncCleanup(runner.cleanup)
        specs = make_specs(gpus=(0,))
        service = ScriptedAdoptService()
        service.adopt_placement = mock.AsyncMock(
            side_effect=AssertionError("direct path must not call adopt")
        )
        await self.start_ingress(
            service,
            specs,
            controller_url=f"http://127.0.0.1:{port}",
            controller_token=TOKEN,
        )
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{self._base}/ocr", data=b"{}"
            ) as response:
                self.assertEqual(response.status, 504)
                self.assertEqual(
                    await response.json(),
                    {"error": "engine_load_timeout"},
                )
        self.assertFalse(service.adopt_placement.called)

    async def test_direct_missing_controller_token_fails_closed(self):
        specs = make_specs(gpus=(0,))
        service = ScriptedAdoptService()
        settings = make_ingress_settings(
            listen=f"127.0.0.1:{free_port()}",
            controller_token_file="/nonexistent/secret.token",
        )
        await self.start_ingress(service, specs, settings=settings)
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{self._base}/layout-parsing", data=b"{}"
            ) as response:
                self.assertEqual(response.status, 503)
                self.assertEqual(
                    await response.json(),
                    {"error": "controller_unavailable"},
                )


class HealthAndSecurityTest(IngressTestBase):
    async def test_health_fields_and_no_secret_leak(self):
        h = ServiceHarness(gpus=(0,))
        service = await h.start()
        specs = make_specs(gpus=(0,))
        listen = f"127.0.0.1:{free_port()}"
        await self.start_ingress(
            service,
            specs,
            settings=make_ingress_settings(listen=listen),
        )
        async with aiohttp.ClientSession() as client:
            async with client.get(f"{self._base}/health") as response:
                self.assertEqual(response.status, 200)
                payload = await response.json()
        self.assertIs(payload["ok"], True)
        self.assertIsInstance(payload["gateway"], str)
        self.assertTrue(payload["gateway"])
        self.assertEqual(payload["domain"], "PADDLEOCR")
        self.assertEqual(payload["lifecycle_owner"], "paddleocr-controller")
        self.assertIs(payload["lease_management"], False)
        self.assertIs(payload["container_management"], False)
        self.assertIsInstance(payload["controller"], dict)
        self.assertIs(payload["controller"]["ok"], True)
        self.assertIn(
            payload["controller"]["state"],
            ("idle", "loading", "ready", "degraded", "disabled"),
        )
        self.assertEqual(payload["engines_state"], "known")
        self.assertIsInstance(payload["engines"], dict)
        for engine in ("vl", "v6"):
            node = payload["engines"][engine]
            self.assertEqual(set(node), {"ready", "state"})
            self.assertIs(type(node["ready"]), bool)
            self.assertIsInstance(node["state"], str)
        for key in ("serving", "waiting"):
            self.assertIs(type(payload[key]), int)
            self.assertGreaterEqual(payload[key], 0)
        self.assertIsInstance(payload["oldest_wait_s"], (int, float))
        self.assertGreaterEqual(payload["oldest_wait_s"], 0)
        text = json.dumps(payload)
        for forbidden in ("token", "lease_id", "last_error", "secret"):
            self.assertNotIn(forbidden, text)

    async def test_health_after_loading_reports_ready(self):
        h = ServiceHarness(gpus=(0,))
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        await self.start_ingress(
            service,
            make_specs(gpus=(0,)),
            settings=make_ingress_settings(listen=f"127.0.0.1:{free_port()}"),
        )
        async with aiohttp.ClientSession() as client:
            async with client.get(f"{self._base}/health") as response:
                payload = await response.json()
        self.assertIs(payload["engines"]["vl"]["ready"], True)
        self.assertEqual(payload["engines"]["vl"]["state"], "ready")
        self.assertIs(payload["engines"]["v6"]["ready"], False)
        self.assertEqual(payload["serving"], 1)

    async def test_health_exception_fallback_has_engine_structure_and_405(self):
        class FlakyService(ScriptedAdoptService):
            def pa_health_snapshot(self):
                raise RuntimeError("boom")

        await self.start_ingress(
            FlakyService(),
            make_specs(gpus=(0,)),
            settings=make_ingress_settings(
                listen=f"127.0.0.1:{free_port()}"
            ),
        )
        async with aiohttp.ClientSession() as client:
            async with client.get(f"{self._base}/health") as response:
                self.assertEqual(response.status, 503)
                payload = await response.json()
            self.assertIs(payload["ok"], False)
            self.assertEqual(payload["engines_state"], "unknown")
            self.assertEqual(
                set(payload["engines"]), {"vl", "v6"}
            )
            for engine in ("vl", "v6"):
                self.assertIs(payload["engines"][engine]["ready"], False)
                self.assertIsInstance(
                    payload["engines"][engine]["state"], str
                )
            async with client.post(f"{self._base}/health") as response:
                self.assertEqual(response.status, 405)
                self.assertEqual(
                    await response.json(),
                    {"error": "method_not_allowed"},
                )

    async def test_placement_non_loopback_upstream_rejected_and_released(self):
        service = ScriptedAdoptService(
            upstreams={(0, "vl"): "http://example.com:80"}
        )
        await self.start_ingress(service, make_specs(gpus=(0,)))
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{self._base}/layout-parsing",
                data=b"{}",
                headers=placement_headers(0, "vl"),
            ) as response:
                self.assertEqual(response.status, 502)
                self.assertEqual(
                    await response.json(), {"error": "invalid_upstream"}
                )
        self.assertEqual(len(service.release_calls), 1)

    async def test_host_path_and_route_security(self):
        service = ScriptedAdoptService()
        await self.start_ingress(service, make_specs(gpus=(0,)))
        async with aiohttp.ClientSession() as client:
            # 非法 Host fail-closed。
            for host in ("bad host", "evil@host", "host:99999/f", "a,b"):
                with self.subTest(host=host):
                    async with client.get(
                        f"{self._base}/health",
                        headers={"Host": host},
                    ) as response:
                        self.assertEqual(response.status, 400)
                        self.assertEqual(
                            await response.json(), {"error": "bad_request"}
                        )
            # 未知路径 404 稳定 JSON。
            async with client.get(f"{self._base}/unknown") as response:
                self.assertEqual(response.status, 404)
                self.assertEqual(await response.json(), {"error": "not_found"})
            # 已知路径错误方法 405。
            async with client.get(f"{self._base}/ocr") as response:
                self.assertEqual(response.status, 405)
                self.assertEqual(
                    await response.json(),
                    {"error": "method_not_allowed"},
                )
            # 越界路径 fail-closed（原始 request target 由 aiohttp 规范化前校验）。
            async with client.post(
                f"{self._base}/layout-parsing/../health", data=b"{}"
            ) as response:
                self.assertIn(response.status, (400, 404, 405))

    def test_helpers_validate_paths_and_hosts(self):
        for bad in (
            "",
            "layout-parsing",
            "//evil/path",
            "/layout-parsing/../x",
            "/layout-parsing/%2e%2e/x",
            "/a\\b",
            "/a b",
            "/path#frag",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_ingress_path(bad)
        validate_ingress_path("/layout-parsing")
        validate_ingress_path("/ocr?x=1")

        for host in (
            "127.0.0.1:5562",
            "0.0.0.0:5562",
            "localhost",
            "example.com:80",
            "[::1]:5562",
        ):
            with self.subTest(host=host):
                validate_host_header({"Host": host})
        for host in (
            "",
            "bad host",
            "user@host",
            "host/path",
            "host:0",
            "host:70000",
            "[bad]:5562",
            ":5562",
            " 127.0.0.1:5562",
            "127.0.0.1:5562 ",
            "\t127.0.0.1:5562",
        ):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    validate_host_header({"Host": host})

    def test_parse_placement_headers_unit(self):
        specs = make_specs(gpus=(0,))
        valid = placement_headers(0, "vl")
        parsed = parse_placement_headers(
            valid, engine="vl", card_specs=specs
        )
        self.assertEqual(parsed["gpus"], [0])
        self.assertEqual(parsed["mem_budget_mb"], 0)
        spaced = dict(valid)
        spaced["X-Aster-Request-Id"] = "req id 1"
        self.assertEqual(
            parse_placement_headers(
                spaced, engine="vl", card_specs=specs
            )["request_id"],
            "req id 1",
        )
        duplicate = dict(valid)
        duplicate["X-Aster-Placement-Id"] = ["plc_a", "plc_b"]
        with self.assertRaises(ValueError):
            parse_placement_headers(
                duplicate, engine="vl", card_specs=specs
            )
        duplicate = dict(valid)
        duplicate["X-Aster-Request-Id"] = ["req-1", "req-2"]
        with self.assertRaises(ValueError):
            parse_placement_headers(
                duplicate, engine="vl", card_specs=specs
            )
        for bad_rid in ("", "a" * 257, "bad\x7f"):
            broken = dict(valid)
            broken["X-Aster-Request-Id"] = bad_rid
            with self.assertRaises(ValueError):
                parse_placement_headers(
                    broken, engine="vl", card_specs=specs
                )
        # mem 头缺省/空值按 0 处理。
        no_mem = dict(valid)
        no_mem.pop("X-Aster-Mem-Budget-Mb")
        self.assertEqual(
            parse_placement_headers(
                no_mem, engine="vl", card_specs=specs
            )["mem_budget_mb"],
            0,
        )
        empty_mem = dict(valid)
        empty_mem["X-Aster-Mem-Budget-Mb"] = ""
        self.assertEqual(
            parse_placement_headers(
                empty_mem, engine="vl", card_specs=specs
            )["mem_budget_mb"],
            0,
        )
        self.assertIsNone(
            parse_placement_headers(
                {"X-Custom": "1"}, engine="vl", card_specs=specs
            )
        )
        with self.assertRaises(ValueError):
            parse_placement_headers(
                {"X-Aster-Placement-Id": "plc_x"},
                engine="vl",
                card_specs=specs,
            )
        invalid_gpu = placement_headers(1, "vl")
        with self.assertRaises(ValueError):
            parse_placement_headers(
                invalid_gpu, engine="vl", card_specs=specs
            )

    def test_ingress_listen_parsing(self):
        self.assertEqual(
            parse_ingress_listen("0.0.0.0:5562"), ("0.0.0.0", 5562)
        )
        self.assertEqual(
            parse_ingress_listen("127.0.0.1:5562"), ("127.0.0.1", 5562)
        )
        self.assertEqual(
            parse_ingress_listen("[::]:5562"), ("::", 5562)
        )
        for bad in (
            "",
            "5562",
            "0.0.0.0:0",
            "0.0.0.0:70000",
            "bad host:5562",
            "http://127.0.0.1:5562",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_ingress_listen(bad)


class RealServiceIngressIntegrationTest(IngressTestBase):
    async def test_placement_through_real_service_then_idle_reclaim(self):
        from controller.center_config import AllowedConfig
        from controller.multicard import MultiCardService
        from controller.tests.test_multicard_service import (
            FakeAgent,
            FakeBackend,
            FakeCenterConfig,
            FakeCleaner,
            FakeLeaseClient,
        )
        from controller.tests.test_pa_multicard_lifecycle import (
            AdoptLeaseClient,
        )

        runner, upstream_port, received = await start_echo_server()
        self.addAsyncCleanup(runner.cleanup)
        specs = make_specs(
            gpus=(0,),
            upstream_ports={0: {"vl": upstream_port}},
        )
        clock = FakeClock()
        settings = make_ingress_settings(
            listen=f"127.0.0.1:{free_port()}",
            idle_grace_s=15,
            placement_wait_s=5,
        )
        lease = AdoptLeaseClient(clock, settings.lease_ttl_s)

        async def healthy_get(url):
            return 200

        service = MultiCardService(
            settings,
            specs,
            lease,
            FakeAgent(),
            FakeBackend(),
            FakeCenterConfig(
                AllowedConfig(
                    server_id="server-70",
                    epoch=1,
                    revision=1,
                    vl_gpus=(0,),
                    v6_gpus=(0,),
                )
            ),
            clock=clock,
            sleep=asyncio.sleep,
            http_get=healthy_get,
            card_cleaner=FakeCleaner(),
        )
        self.addAsyncCleanup(service.aclose)
        await service.startup()
        await self.start_ingress(service, specs, settings=settings)

        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{self._base}/layout-parsing",
                data=b"real-service-body",
                headers=placement_headers(0, "vl"),
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(
                    await response.text(),
                    "upstream:real-service-body",
                )
        self.assertEqual(len(lease.adopt_calls), 1)
        self.assertEqual(lease.acquire_calls, [])
        self.assertEqual(len(received), 1)
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertEqual(card["vl"]["active"], 0)
        self.assertEqual(card["vl"]["placement_active"], 0)
        self.assertEqual(card["lease_state"], "held")

        clock.advance(16)
        await service.tick()
        self.assertEqual(len(lease.release_calls), 1)
        snap = service.snapshot()
        self.assertIsNone(snap["cards"][0]["lease_id"])
        self.assertEqual(snap["cards"][0]["lease_state"], "idle")
        self.assertEqual(snap["cards"][0]["vl"]["state"], "stopped")

    async def test_real_service_adopt_center_status_and_timeout_mapping_via_ingress(
        self,
    ):
        from controller.center_config import AllowedConfig
        from controller.lease import LeaseError
        from controller.multicard import MultiCardService
        from controller.tests.test_multicard_service import (
            FakeAgent,
            FakeBackend,
            FakeCenterConfig,
            FakeCleaner,
        )
        from controller.tests.test_pa_multicard_lifecycle import (
            AdoptLeaseClient,
        )

        async def build_harness():
            runner, upstream_port, _ = await start_echo_server()
            self.addAsyncCleanup(runner.cleanup)
            specs = make_specs(
                gpus=(0,), upstream_ports={0: {"vl": upstream_port}}
            )
            clock = FakeClock()
            settings = make_ingress_settings(
                listen=f"127.0.0.1:{free_port()}",
                idle_grace_s=15,
                placement_wait_s=5,
            )
            lease = AdoptLeaseClient(clock, settings.lease_ttl_s)

            async def healthy_get(url):
                return 200

            service = MultiCardService(
                settings,
                specs,
                lease,
                FakeAgent(),
                FakeBackend(),
                FakeCenterConfig(
                    AllowedConfig(
                        server_id="server-70",
                        epoch=1,
                        revision=1,
                        vl_gpus=(0,),
                        v6_gpus=(0,),
                    )
                ),
                clock=clock,
                sleep=asyncio.sleep,
                http_get=healthy_get,
                card_cleaner=FakeCleaner(),
            )
            self.addAsyncCleanup(service.aclose)
            await service.startup()
            await self.start_ingress(service, specs, settings=settings)
            return service, lease

        cases = [
            (LeaseError("gone", status=409), 400, "not_admitted"),
            (LeaseError("bad", status=404), 400, "not_admitted"),
            (LeaseError("bad", status=410), 400, "not_admitted"),
            (LeaseError("bad", status=400), 400, "not_admitted"),
            (LeaseError("limit", status=429), 429, "not_admitted"),
            (LeaseError("down", status=503), 503, "not_admitted"),
            (LeaseError("unknown", status=500), 503, "not_admitted"),
            (
                LeaseError("timeout", status=None, detail="timeout"),
                503,
                "adopt_unavailable",
            ),
        ]
        for exc, status, error_code in cases:
            with self.subTest(exc=exc):
                service, lease = await build_harness()
                lease.adopt_error = exc
                async with aiohttp.ClientSession() as client:
                    async with client.post(
                        f"{self._base}/layout-parsing",
                        data=b"{}",
                        headers=placement_headers(0, "vl"),
                    ) as response:
                        self.assertEqual(response.status, status)
                        payload = await response.json()
                        if error_code == "not_admitted":
                            self.assertEqual(
                                payload,
                                {
                                    "error": "not_admitted",
                                    "executed": False,
                                    "placement_id": "plc_test_1",
                                },
                            )
                            self.assertIn(
                                response.headers.get(
                                    "X-Aster-Not-Admitted-Retryable"
                                ),
                                ("0", "1"),
                            )
                        else:
                            self.assertEqual(
                                payload, {"error": "adopt_unavailable"}
                            )
                            self.assertNotIn("executed", payload)
                self.assertEqual(lease.acquire_calls, [])
                self.assertEqual(lease.release_calls, [])
                await self._ingress.aclose()
                await service.aclose()


if __name__ == "__main__":
    unittest.main()
