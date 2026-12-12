"""Agent 客户端契约测试（Task 2）。

固定要求：
- ``docker.start/stop`` body 字段 ``name``，``svc.status`` 也使用 ``name``。
- Agent 错误读取 ``ok/error``，HTTP 错误与非 JSON 响应不得伪装成功。
- ``gpu.list`` 非空 ``used_mb`` 可解析；空数组/无效诊断抛
  ``GpuStatusUnavailable``，绝不能返回 0。
- 只读 op 允许在 DRY_RUN 下使用，所有未知/写 op 经统一动作闸门。
"""

import json
import os
import unittest
from unittest import mock

import httpx

from controller.actions import ActionDenied, ActionGate
from controller.agent import (
    READ_ONLY_OPS,
    AgentClient,
    AgentError,
    AgentPayloadTooLarge,
    AgentProtocolError,
    GpuStatusUnavailable,
)
from controller.config import ControllerSettings


def make_settings(**overrides) -> ControllerSettings:
    values = {"enabled": True, "dry_run": False, "takeover": True}
    values.update(overrides)
    with mock.patch.dict(os.environ, {}, clear=True):
        return ControllerSettings(**values)


def recording_handler(response_factory):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        op = body.pop("op")
        calls.append((op, body))
        return response_factory(op, body)

    return calls, handler


class AgentExecContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_docker_start_and_stop_use_name_parameter(self):
        calls, handler = recording_handler(
            lambda op, body: httpx.Response(200, json={"ok": True})
        )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                make_settings(), "http://71:5578", client=http
            )
            await client.docker_action("start", "paddle-vl18")
            await client.docker_action("stop", "paddle-vlm-server")

        self.assertEqual(
            calls,
            [
                ("docker.start", {"name": "paddle-vl18"}),
                ("docker.stop", {"name": "paddle-vlm-server"}),
            ],
        )

    async def test_svc_status_uses_name_parameter(self):
        calls, handler = recording_handler(
            lambda op, body: httpx.Response(
                200, json={"ok": True, "vl18": "running"}
            )
        )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                make_settings(), "http://71:5578", client=http
            )
            data = await client.exec("svc.status", name="vl18")

        self.assertEqual(calls, [("svc.status", {"name": "vl18"})])
        self.assertEqual(data, {"vl18": "running"})

    async def test_top_level_success_fields_are_parsed_without_data(self):
        calls, handler = recording_handler(
            lambda op, body: httpx.Response(
                200, json={"ok": True, "accepted": True, "name": body.get("name")}
            )
        )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                make_settings(), "http://71:5578", client=http
            )
            data = await client.docker_action("start", "paddle-vl18")

        self.assertEqual(calls, [("docker.start", {"name": "paddle-vl18"})])
        self.assertEqual(
            data, {"accepted": True, "name": "paddle-vl18"}
        )

    async def test_non_object_data_is_protocol_error_for_docker_ps(self):
        for data in ([{"name": "vl", "state": "running"}], "running", 1):
            with self.subTest(data=data):
                calls, handler = recording_handler(
                    lambda op, body, value=data: httpx.Response(
                        200, json={"ok": True, "data": value}
                    )
                )
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                ) as http:
                    client = AgentClient(
                        make_settings(), "http://71:5578", client=http
                    )
                    with self.assertRaises(AgentProtocolError):
                        await client.container_states()
                self.assertEqual(calls, [("docker.ps", {})])

    async def test_top_level_gpu_and_docker_ps_fields_are_parsed(self):
        def handler(request: httpx.Request) -> httpx.Response:
            op = json.loads(request.content)["op"]
            if op == "gpu.list":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "gpus": [{"index": 0, "used_mb": 321}],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "containers": {
                        "paddle-vl18": "running",
                        "paddleocr-gpu": "exited",
                    },
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                make_settings(), "http://71:5578", client=http
            )
            self.assertEqual(await client.gpu_used_mb(), 321)
            self.assertEqual(
                await client.container_states(),
                {"paddle-vl18": "running", "paddleocr-gpu": "exited"},
            )

    async def test_agent_ok_false_reads_error(self):
        calls, handler = recording_handler(
            lambda op, body: httpx.Response(
                200, json={"ok": False, "error": "service not in manifest"}
            )
        )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                make_settings(), "http://71:5578", client=http
            )
            with self.assertRaises(AgentError) as raised:
                await client.exec("svc.status", name="vl18")

        self.assertIn("service not in manifest", str(raised.exception))
        self.assertEqual(raised.exception.error, "service not in manifest")
        self.assertIsNone(raised.exception.status)
        self.assertEqual(len(calls), 1)

    async def test_http_error_status_reads_error(self):
        calls, handler = recording_handler(
            lambda op, body: httpx.Response(
                503, json={"ok": False, "error": "agent unavailable"}
            )
        )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                make_settings(), "http://71:5578", client=http
            )
            with self.assertRaises(AgentError) as raised:
                await client.docker_action("start", "paddle-vl18")

        self.assertEqual(raised.exception.status, 503)
        self.assertEqual(raised.exception.error, "agent unavailable")

    async def test_non_json_or_missing_ok_is_rejected(self):
        responses = [
            httpx.Response(200, text="not json"),
            httpx.Response(200, json={"data": {}}),
            httpx.Response(200, json={"ok": "true", "data": {}}),
        ]
        for response in responses:
            with self.subTest(response=response.content):
                seen = []

                def handler(request: httpx.Request) -> httpx.Response:
                    seen.append(request)
                    return response

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                ) as http:
                    client = AgentClient(
                        make_settings(), "http://71:5578", client=http
                    )
                    with self.assertRaises(AgentProtocolError):
                        await client.exec("svc.status", name="vl18")

    async def test_body_larger_than_64_kib_is_rejected_before_http(self):
        calls, handler = recording_handler(
            lambda op, body: httpx.Response(200, json={"ok": True, "data": {}})
        )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                make_settings(), "http://71:5578", client=http
            )
            with self.assertRaises(AgentPayloadTooLarge):
                await client.exec("svc.status", name="x" * (70 * 1024))

        self.assertEqual(calls, [])


class GpuListTest(unittest.IsolatedAsyncioTestCase):
    async def _client(self, payload, gpu=0):
        calls, handler = recording_handler(lambda op, body: httpx.Response(
            200, json=payload
        ))
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = AgentClient(
            make_settings(gpu=gpu), "http://71:5578", client=http
        )
        return client, http, calls

    async def test_used_mb_is_parsed_for_configured_gpu(self):
        payload = {
            "ok": True,
            "data": {
                "gpus": [
                    {"index": 0, "used_mb": 1234},
                    {"index": 1, "used_mb": 4096},
                ]
            },
        }
        for gpu, expected in ((0, 1234), (1, 4096)):
            with self.subTest(gpu=gpu):
                client, http, calls = await self._client(payload, gpu=gpu)
                try:
                    self.assertEqual(await client.gpu_used_mb(), expected)
                finally:
                    await http.aclose()
                self.assertEqual(calls, [("gpu.list", {})])

    async def test_empty_gpu_array_is_unavailable_never_zero(self):
        payload = {"ok": True, "data": {"gpus": []}}
        client, http, _calls = await self._client(payload)
        try:
            with self.assertRaises(GpuStatusUnavailable):
                await client.gpu_used_mb()
        finally:
            await http.aclose()

    async def test_missing_or_invalid_used_mb_is_unavailable(self):
        payloads = [
            {"ok": True, "data": {"gpus": [{"index": 0}]}},
            {"ok": True, "data": {"gpus": [{"index": 0, "used_mb": -1}]}},
            {"ok": True, "data": {"gpus": [{"index": 0, "used_mb": "12"}]}},
            {"ok": True, "data": {"gpus": {}}},
            {"ok": True, "data": {}},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                client, http, _calls = await self._client(payload)
                try:
                    with self.assertRaises(GpuStatusUnavailable):
                        await client.gpu_used_mb()
                finally:
                    await http.aclose()

    async def test_configured_gpu_index_must_match_exactly(self):
        """配置 index 未精确命中时禁止用单条/其他卡兜底。"""

        payloads = [
            # 只有其他卡，即便只有一条也不能当作配置 GPU。
            {"ok": True, "data": {"gpus": [{"index": 1, "used_mb": 4096}]}},
            # index 缺失。
            {"ok": True, "data": {"gpus": [{"used_mb": 1234}]}},
            # index=None。
            {"ok": True, "data": {"gpus": [{"index": None, "used_mb": 1234}]}},
            # 配置 index 的记录 used_mb 非法，其他卡有效也不能兜底。
            {
                "ok": True,
                "data": {
                    "gpus": [
                        {"index": 0, "used_mb": "bad"},
                        {"index": 1, "used_mb": 4096},
                    ]
                },
            },
            # bool 不是有效 index。
            {"ok": True, "data": {"gpus": [{"index": True, "used_mb": 1234}]}},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                client, http, _calls = await self._client(payload, gpu=0)
                try:
                    with self.assertRaises(GpuStatusUnavailable):
                        await client.gpu_used_mb()
                finally:
                    await http.aclose()

    async def test_exact_index_match_wins_over_other_cards(self):
        payload = {
            "ok": True,
            "data": {
                "gpus": [
                    {"index": 0, "used_mb": 1234},
                    {"index": 1, "used_mb": 4096},
                ]
            },
        }
        client, http, _calls = await self._client(payload, gpu=1)
        try:
            self.assertEqual(await client.gpu_used_mb(), 4096)
        finally:
            await http.aclose()

    async def test_agent_error_for_gpu_list_is_unavailable(self):
        payload = {"ok": False, "error": "nvidia-smi failed"}
        client, http, _calls = await self._client(payload)
        try:
            with self.assertRaises(GpuStatusUnavailable) as raised:
                await client.gpu_used_mb()
        finally:
            await http.aclose()

        self.assertIn("nvidia-smi failed", str(raised.exception))


class ContainerStatesTest(unittest.IsolatedAsyncioTestCase):
    async def _states(self, data):
        calls, handler = recording_handler(
            lambda op, body: httpx.Response(200, json={"ok": True, "data": data})
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                make_settings(), "http://71:5578", client=http
            )
            states = await client.container_states()
        return states, calls

    async def test_parse_container_list_entries(self):
        states, calls = await self._states(
            {
                "containers": [
                    {"name": "paddle-vl18", "state": "running"},
                    {"name": "paddle-vlm-server", "state": "exited"},
                ]
            }
        )
        self.assertEqual(
            states,
            {"paddle-vl18": "running", "paddle-vlm-server": "exited"},
        )
        self.assertEqual(calls, [("docker.ps", {})])

    async def test_parse_name_to_state_mapping(self):
        states, calls = await self._states(
            {"containers": {"paddle-vl18": "running"}}
        )
        self.assertEqual(states, {"paddle-vl18": "running"})
        self.assertEqual(calls, [("docker.ps", {})])


class AgentActionGateTest(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_allowlist_is_exact(self):
        self.assertEqual(
            READ_ONLY_OPS,
            frozenset({"gpu.list", "svc.status", "svc.health", "docker.ps"}),
        )

    async def test_dry_run_allows_only_read_only_ops(self):
        calls, handler = recording_handler(
            lambda op, body: httpx.Response(
                200, json={"ok": True, "data": {"gpus": [{"index": 0, "used_mb": 5}]}}
            )
        )
        settings = make_settings(enabled=True, dry_run=True, takeover=True)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                settings, "http://71:5578", client=http
            )
            self.assertEqual(await client.gpu_used_mb(), 5)
            self.assertEqual(
                await client.exec("svc.status", name="vl18"),
                {"gpus": [{"index": 0, "used_mb": 5}]},
            )
            self.assertEqual(
                await client.exec("svc.health", name="vl18"),
                {"gpus": [{"index": 0, "used_mb": 5}]},
            )
            self.assertEqual(
                await client.exec("docker.ps"),
                {"gpus": [{"index": 0, "used_mb": 5}]},
            )
            with self.assertRaises(ActionDenied):
                await client.docker_action("start", "paddle-vl18")
            with self.assertRaises(ActionDenied):
                await client.docker_action("stop", "paddle-vl18")
            with self.assertRaises(ActionDenied):
                await client.exec("docker.rm", name="paddle-vl18")
            for op in ("health", "status", "container.list"):
                with self.subTest(op=op):
                    with self.assertRaises(ActionDenied):
                        await client.exec(op)

        self.assertEqual(
            [op for op, _body in calls],
            ["gpu.list", "svc.status", "svc.health", "docker.ps"],
        )

    async def test_explicit_allow_gate_cannot_bypass_dry_run(self):
        calls, handler = recording_handler(
            lambda op, body: httpx.Response(200, json={"ok": True, "data": {}})
        )
        settings = make_settings(enabled=True, dry_run=True, takeover=True)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                settings,
                "http://71:5578",
                client=http,
                gate=ActionGate(True),
            )
            with self.assertRaises(ActionDenied):
                await client.docker_action("start", "paddle-vl18")
            with self.assertRaises(ActionDenied):
                await client.docker_action("stop", "paddle-vl18")

        self.assertEqual(calls, [])

    async def test_explicit_deny_gate_blocks_writes(self):
        calls, handler = recording_handler(
            lambda op, body: httpx.Response(200, json={"ok": True, "data": {}})
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                make_settings(),
                "http://71:5578",
                client=http,
                gate=ActionGate(False),
            )
            with self.assertRaises(ActionDenied):
                await client.docker_action("start", "paddle-vl18")

        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
