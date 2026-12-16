"""多卡控制器基础能力测试（Task 1）。

覆盖：
- ControllerSettings 多卡新字段默认值、env 解析与非法值拒绝；
- LeaseInfo.group_id / LeaseClient.acquire(gpus, group_id) 与响应解析；
- AgentClient.gpu_used_mb 按物理卡查询；
- multicard_config.load_card_specs 合法/非法校验；
- center_config.parse_center_config 与 CenterConfigClient last-known-good。
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from controller.agent import AgentClient, GpuStatusUnavailable
from controller.center_config import (
    AllowedConfig,
    CenterConfigClient,
    parse_center_config,
)
from controller.config import ControllerSettings
from controller.lease import (
    LeaseClient,
    LeaseInfo,
    LeaseProtocolError,
)
from controller.multicard_config import (
    CardEngineSpec,
    CardSpec,
    CardSpecs,
    load_card_specs,
)


def make_settings(**overrides) -> ControllerSettings:
    values = {"enabled": True, "dry_run": False, "takeover": True}
    values.update(overrides)
    with mock.patch.dict(os.environ, {}, clear=True):
        return ControllerSettings(**values)


def make_engine_spec(port: int) -> CardEngineSpec:
    return CardEngineSpec(
        containers=(f"container-{port}",),
        health_urls=(f"http://127.0.0.1:{port}/health",),
        upstream=f"http://127.0.0.1:{port}",
    )


def make_card_specs(gpus=(0, 1)) -> CardSpecs:
    cards = {
        gpu: CardSpec(
            gpu=gpu,
            vl=make_engine_spec(17000 + gpu * 10),
            v6=make_engine_spec(18000 + gpu * 10),
        )
        for gpu in gpus
    }
    return CardSpecs(
        front={
            "vl": {"listen": "127.0.0.1:7862"},
            "v6": {"listen": "127.0.0.1:5561"},
        },
        cards=cards,
    )


def valid_cards_payload() -> dict:
    return {
        "front": {
            "vl": {"listen": "127.0.0.1:7862"},
            "v6": {"listen": "127.0.0.1:5561"},
        },
        "cards": {
            "0": {
                "vl": {
                    "containers": ["paddle-vlm-server-0", "paddle-vl18-0"],
                    "health_urls": [
                        "http://127.0.0.1:17862/health",
                        "http://127.0.0.1:18118/health",
                    ],
                    "upstream": "http://127.0.0.1:17862",
                },
                "v6": {
                    "containers": ["paddleocr-gpu-0"],
                    "health_urls": ["http://127.0.0.1:15561/health"],
                    "upstream": "http://127.0.0.1:15561",
                },
            },
            "1": {
                "vl": {
                    "containers": ["paddle-vlm-server-1"],
                    "health_urls": ["http://127.0.0.1:27862/health"],
                    "upstream": "http://127.0.0.1:27862",
                },
                "v6": {
                    "containers": ["paddleocr-gpu-1"],
                    "health_urls": ["http://127.0.0.1:25561/health"],
                    "upstream": "http://127.0.0.1:25561",
                },
            },
        },
    }


class MulticardSettingsTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_new_fields_default_to_legacy_behavior(self):
        settings = ControllerSettings.from_env()

        self.assertIs(settings.multicard, False)
        self.assertIsNone(settings.card_specs_file)
        self.assertEqual(settings.instance_capacity, 1)
        self.assertEqual(settings.config_ttl_s, 60)
        self.assertEqual(settings.container_backend, "agent")

    def test_new_fields_are_parsed_from_prefixed_env(self):
        env = {
            "PADDLEOCR_CTRL_MULTICARD": "1",
            "PADDLEOCR_CTRL_CARD_SPECS_FILE": "/etc/paddleocr/cards.json",
            "PADDLEOCR_CTRL_INSTANCE_CAPACITY": "3",
            "PADDLEOCR_CTRL_CONFIG_TTL_S": "30",
            "PADDLEOCR_CTRL_CONTAINER_BACKEND": "docker",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            settings = ControllerSettings.from_env()

        self.assertIs(settings.multicard, True)
        self.assertEqual(
            settings.card_specs_file, Path("/etc/paddleocr/cards.json")
        )
        self.assertEqual(settings.instance_capacity, 3)
        self.assertEqual(settings.config_ttl_s, 30)
        self.assertEqual(settings.container_backend, "docker")

    def test_blank_card_specs_file_is_unset(self):
        for value in ("", "   ", "\t", ".", "./"):
            with self.subTest(value=repr(value)):
                with mock.patch.dict(
                    os.environ,
                    {"PADDLEOCR_CTRL_CARD_SPECS_FILE": value},
                    clear=True,
                ):
                    settings = ControllerSettings.from_env()
                self.assertIsNone(settings.card_specs_file)

    def test_invalid_new_field_values_are_rejected(self):
        invalid = {
            "PADDLEOCR_CTRL_INSTANCE_CAPACITY": ("0", "-1"),
            "PADDLEOCR_CTRL_CONFIG_TTL_S": ("0", "-5"),
            "PADDLEOCR_CTRL_CONTAINER_BACKEND": ("podman", "k8s", ""),
        }
        for key, values in invalid.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    with mock.patch.dict(
                        os.environ, {key: value}, clear=True
                    ):
                        with self.assertRaises(ValueError):
                            ControllerSettings.from_env()


LEASE_PAYLOAD = {
    "lease_id": "lease-abc",
    "epoch": 7,
    "server_id": "server-70",
    "gpus": [0],
    "workers": 1,
    "expires_at": 1765500000,
}


class LeaseGroupAcquireTest(unittest.IsolatedAsyncioTestCase):
    async def test_acquire_with_gpus_and_group_id_sends_and_parses_group_id(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            payload = dict(LEASE_PAYLOAD)
            payload["gpus"] = [1]
            payload["group_id"] = "paddleocr-gpu-1"
            return httpx.Response(200, json=payload)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.acquire(
                60, gpus=[1], group_id="paddleocr-gpu-1"
            )

        self.assertEqual(len(seen), 1)
        self.assertEqual(
            json.loads(seen[0].content),
            {
                "domain": "PADDLEOCR",
                "gpus": [1],
                "workers": 1,
                "ttl_s": 3600,
                "wait_s": 60,
                "group_id": "paddleocr-gpu-1",
            },
        )
        self.assertEqual(lease.gpus, [1])
        self.assertEqual(lease.group_id, "paddleocr-gpu-1")

    async def test_acquire_without_group_id_keeps_legacy_body_and_default_group(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=LEASE_PAYLOAD)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.acquire(600)

        self.assertEqual(
            json.loads(seen[0].content),
            {
                "domain": "PADDLEOCR",
                "gpus": [0],
                "workers": 1,
                "ttl_s": 3600,
                "wait_s": 600,
            },
        )
        self.assertEqual(lease.group_id, "default")
        self.assertEqual(LeaseInfo(
            lease_id="x", epoch=1, server_id="s", gpus=[0],
            workers=1, expires_at=1,
        ).group_id, "default")

    async def test_acquire_rejects_invalid_group_id_and_gpus(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=LEASE_PAYLOAD)
            )
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            for kwargs in (
                {"group_id": ""},
                {"group_id": "   "},
                {"group_id": 1},
                {"gpus": []},
                {"gpus": [-1]},
                {"gpus": "0"},
                {"gpus": [True]},
            ):
                with self.subTest(kwargs=kwargs):
                    with self.assertRaises(ValueError):
                        await client.acquire(60, **kwargs)

    async def test_acquire_invalid_response_group_id_is_protocol_error(self):
        for bad in (None, "", "   ", 123):
            with self.subTest(bad=bad):
                payload = dict(LEASE_PAYLOAD, group_id=bad)

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda request, p=payload: httpx.Response(200, json=p)
                    )
                ) as http:
                    client = LeaseClient(
                        make_settings(), "https://center.example", client=http
                    )
                    with self.assertRaises(LeaseProtocolError):
                        await client.acquire(60)

    async def test_renew_preserves_group_id_when_response_omits_it(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path.endswith("/renew")
            return httpx.Response(200, json={
                "lease_id": "lease-abc",
                "epoch": 7,
                "server_id": "server-70",
                "gpus": [1],
                "workers": 1,
                "expires_at": 1765500100,
            })

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            original = LeaseInfo(
                lease_id="lease-abc",
                epoch=7,
                server_id="server-70",
                gpus=[1],
                workers=1,
                expires_at=1765500000,
                group_id="paddleocr-gpu-1",
            )
            renewed = await client.renew(original)

        self.assertEqual(renewed.group_id, "paddleocr-gpu-1")

    async def test_release_body_does_not_include_gpus_or_group_id(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(204)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = LeaseInfo(
                lease_id="lease-abc",
                epoch=7,
                server_id="server-70",
                gpus=[1],
                workers=1,
                expires_at=1765500000,
                group_id="paddleocr-gpu-1",
            )
            await client.release(lease)

        self.assertEqual(
            json.loads(seen[0].content),
            {
                "domain": "PADDLEOCR",
                "lease_id": "lease-abc",
                "epoch": 7,
            },
        )


class AgentGpuQueryTest(unittest.IsolatedAsyncioTestCase):
    async def _query(self, gpu_index, entries=None):
        if entries is None:
            entries = [
                {"index": 0, "used_mb": 100},
                {"index": 1, "used_mb": 2500},
            ]

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True, "gpus": entries})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = AgentClient(
                make_settings(gpu=0), "http://192.168.0.70:5578", client=http
            )
            return await client.gpu_used_mb(gpu_index)

    async def test_default_uses_settings_gpu(self):
        self.assertEqual(await self._query(None), 100)

    async def test_explicit_gpu_index_queries_that_card(self):
        self.assertEqual(await self._query(0), 100)
        self.assertEqual(await self._query(1), 2500)

    async def test_missing_requested_card_raises_unavailable(self):
        with self.assertRaises(GpuStatusUnavailable):
            await self._query(2)

    async def test_invalid_gpu_index_raises_value_error(self):
        for bad in (-1, True, "1"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    await self._query(bad)


class LoadCardSpecsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _load(self, payload):
        path = self.tmp / "cards.json"
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, 0o600)
        return load_card_specs(path)

    def test_valid_cards_file_loads_typed_specs(self):
        specs = self._load(valid_cards_payload())

        self.assertEqual(
            specs.front["vl"]["listen"], "127.0.0.1:7862"
        )
        self.assertEqual(
            specs.front["v6"]["listen"], "127.0.0.1:5561"
        )
        self.assertEqual(set(specs.cards), {0, 1})
        card0 = specs.cards[0]
        self.assertEqual(card0.gpu, 0)
        self.assertEqual(
            card0.vl.containers,
            ("paddle-vlm-server-0", "paddle-vl18-0"),
        )
        self.assertEqual(
            card0.vl.health_urls,
            (
                "http://127.0.0.1:17862/health",
                "http://127.0.0.1:18118/health",
            ),
        )
        self.assertEqual(card0.vl.upstream, "http://127.0.0.1:17862")
        self.assertEqual(card0.v6.containers, ("paddleocr-gpu-0",))
        self.assertEqual(specs.cards[1].gpu, 1)

    def test_invalid_json_raises_value_error(self):
        with self.assertRaises(ValueError):
            self._load("{not-json")

    def test_missing_file_raises_os_error(self):
        with self.assertRaises(OSError):
            load_card_specs(self.tmp / "missing.json")

    def _assert_invalid(self, mutate):
        payload = valid_cards_payload()
        mutate(payload)
        with self.assertRaises(ValueError):
            self._load(payload)

    def test_invalid_cards_shapes_are_rejected(self):
        cases = {
            "missing_front": lambda p: p.pop("front"),
            "missing_front_vl": lambda p: p["front"].pop("vl"),
            "missing_front_v6": lambda p: p["front"].pop("v6"),
            "missing_listen": lambda p: p["front"]["vl"].pop("listen"),
            "empty_listen": lambda p: p["front"]["vl"].update(listen=""),
            "bad_listen_text": lambda p: p["front"]["vl"].update(listen="7862"),
            "bad_listen_port": lambda p: p["front"]["vl"].update(
                listen="127.0.0.1:abc"
            ),
            "non_loopback_listen": lambda p: p["front"]["vl"].update(
                listen="0.0.0.0:7862"
            ),
            "missing_cards": lambda p: p.pop("cards"),
            "empty_cards": lambda p: p.update(cards={}),
            "negative_gpu_key": lambda p: p["cards"].update({"-1": p["cards"]["0"]}),
            "non_integer_gpu_key": lambda p: p["cards"].update(
                {"gpu0": p["cards"]["0"]}
            ),
            "missing_vl": lambda p: p["cards"]["0"].pop("vl"),
            "missing_v6": lambda p: p["cards"]["0"].pop("v6"),
            "empty_containers": lambda p: p["cards"]["0"]["vl"].update(
                containers=[]
            ),
            "containers_not_list": lambda p: p["cards"]["0"]["vl"].update(
                containers="paddle-vl"
            ),
            "container_not_string": lambda p: p["cards"]["0"]["vl"].update(
                containers=[""]
            ),
            "empty_health_urls": lambda p: p["cards"]["0"]["vl"].update(
                health_urls=[]
            ),
            "https_health_url": lambda p: p["cards"]["0"]["vl"].update(
                health_urls=["https://127.0.0.1:17862/health"]
            ),
            "non_loopback_health_url": lambda p: p["cards"]["0"]["vl"].update(
                health_urls=["http://192.168.0.70:17862/health"]
            ),
            "health_url_no_host": lambda p: p["cards"]["0"]["vl"].update(
                health_urls=["http:///health"]
            ),
            "https_upstream": lambda p: p["cards"]["0"]["vl"].update(
                upstream="https://127.0.0.1:17862"
            ),
            "non_loopback_upstream": lambda p: p["cards"]["0"]["vl"].update(
                upstream="http://192.168.0.70:17862"
            ),
            "missing_upstream": lambda p: p["cards"]["0"]["vl"].pop("upstream"),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                self._assert_invalid(mutate)
        with self.subTest(case="top_level_not_object"):
            with self.assertRaises(ValueError):
                self._load("[]")

    def test_dataclass_shape_is_constructible(self):
        vl = CardEngineSpec(
            containers=("c",),
            health_urls=("http://127.0.0.1:1/health",),
            upstream="http://127.0.0.1:1",
        )
        card = CardSpec(gpu=0, vl=vl, v6=vl)
        specs = CardSpecs(
            front={"vl": {"listen": "127.0.0.1:1"},
                   "v6": {"listen": "127.0.0.1:2"}},
            cards={0: card},
        )
        self.assertEqual(specs.cards[0].vl.upstream, "http://127.0.0.1:1")


def center_payload(**domain_overrides) -> dict:
    domain = {
        "models": {
            "vl": {"gpus": [0, 1]},
            "v6": {"gpus": [1]},
        }
    }
    domain.update(domain_overrides)
    return {
        "server_id": "server-70",
        "epoch": 4,
        "revision": 12,
        "domains": {"PADDLEOCR": domain},
    }


class ParseCenterConfigTest(unittest.TestCase):
    def setUp(self):
        self.card_specs = make_card_specs((0, 1))

    def test_models_gpus_are_parsed_and_filtered(self):
        config = parse_center_config(center_payload(), self.card_specs)

        self.assertEqual(config.server_id, "server-70")
        self.assertEqual(config.epoch, 4)
        self.assertEqual(config.revision, 12)
        self.assertEqual(tuple(config.vl_gpus), (0, 1))
        self.assertEqual(tuple(config.v6_gpus), (1,))
        self.assertIsNone(config.last_error)

    def test_domain_level_gpus_apply_to_both_engines_when_no_models(self):
        payload = center_payload()
        payload["domains"]["PADDLEOCR"] = {"gpus": [1, 0, 1]}
        config = parse_center_config(payload, self.card_specs)

        self.assertEqual(tuple(config.vl_gpus), (1, 0))
        self.assertEqual(tuple(config.v6_gpus), (1, 0))
        self.assertIsNone(config.last_error)

    def test_disabled_model_yields_empty_without_error(self):
        payload = center_payload(models={
            "vl": {"gpus": [0, 1], "enabled": False},
            "v6": {"gpus": [1], "enabled": True},
        })
        config = parse_center_config(payload, self.card_specs)

        self.assertEqual(tuple(config.vl_gpus), ())
        self.assertEqual(tuple(config.v6_gpus), (1,))
        self.assertIsNone(config.last_error)

    def test_out_of_inventory_cards_are_filtered_out(self):
        payload = center_payload(models={
            "vl": {"gpus": [0, 5]},
            "v6": {"gpus": [7]},
        })
        config = parse_center_config(payload, self.card_specs)

        self.assertEqual(tuple(config.vl_gpus), (0,))
        self.assertEqual(tuple(config.v6_gpus), ())
        self.assertIsNone(config.last_error)

    def test_duplicates_are_deduplicated(self):
        payload = center_payload(models={
            "vl": {"gpus": [1, 0, 1, 0]},
            "v6": {"gpus": [1, 1]},
        })
        config = parse_center_config(payload, self.card_specs)

        self.assertEqual(tuple(config.vl_gpus), (1, 0))
        self.assertEqual(tuple(config.v6_gpus), (1,))

    def test_invalid_engine_gpus_are_ignored_with_last_error(self):
        bad_lists = (
            "0",
            0,
            None,
            [True],
            [-1],
            ["0"],
            [0, 1.5],
            [0, None],
        )
        for bad in bad_lists:
            with self.subTest(bad=bad):
                payload = center_payload(models={
                    "vl": {"gpus": bad},
                    "v6": {"gpus": [1]},
                })
                config = parse_center_config(payload, self.card_specs)

                self.assertEqual(tuple(config.vl_gpus), ())
                self.assertEqual(tuple(config.v6_gpus), (1,))
                self.assertIsNotNone(config.last_error)

    def test_missing_or_malformed_sections_do_not_raise(self):
        payloads = [
            {},
            [],
            "not-a-dict",
            {"server_id": "s", "epoch": 1, "revision": 1, "domains": {}},
            {"server_id": "s", "epoch": 1, "revision": 1,
             "domains": {"PADDLEOCR": {}}},
            {"server_id": "s", "epoch": 1, "revision": 1,
             "domains": {"PADDLEOCR": {"models": {"vl": {}, "v6": {}}}}},
            {"server_id": "s", "epoch": 1, "revision": 1,
             "domains": {"PADDLEOCR": {"models": "bad"}}},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                config = parse_center_config(payload, self.card_specs)
                self.assertIsInstance(config, AllowedConfig)
                self.assertIsNotNone(config.last_error)
                self.assertEqual(tuple(config.vl_gpus), ())
                self.assertEqual(tuple(config.v6_gpus), ())

    def test_invalid_identity_fields_record_last_error(self):
        for key, bad in (
            ("server_id", ""),
            ("server_id", 1),
            ("revision", "2"),
        ):
            with self.subTest(key=key, bad=bad):
                payload = center_payload()
                payload[key] = bad
                config = parse_center_config(payload, self.card_specs)
                self.assertIsNotNone(config.last_error)
                # 域内合法引擎仍解析，不抛异常。
                self.assertEqual(tuple(config.vl_gpus), (0, 1))

    def test_string_epoch_is_accepted(self):
        for epoch in ("9aa3b93e970c", "e" * 128):
            with self.subTest(epoch=epoch):
                payload = center_payload()
                payload["epoch"] = epoch
                config = parse_center_config(payload, self.card_specs)

                self.assertEqual(config.epoch, epoch)
                self.assertIsNone(config.last_error)
                self.assertEqual(tuple(config.vl_gpus), (0, 1))

    def test_invalid_epoch_values_record_last_error(self):
        for bad in (
            True,
            False,
            -1,
            "",
            "   ",
            "x" * 129,
            "abc\ndef",
            "abc\x00def",
            None,
            1.5,
            [],
            {},
        ):
            with self.subTest(bad=bad):
                payload = center_payload()
                payload["epoch"] = bad
                config = parse_center_config(payload, self.card_specs)

                self.assertEqual(config.epoch, 0)
                self.assertIsNotNone(config.last_error)
                self.assertIn("epoch", config.last_error)


class SlowDripStream(httpx.AsyncByteStream):
    """慢速滴流响应：每次间隔小于单次 read timeout，但总耗时远超总 deadline。"""

    def __init__(self, chunks, interval: float):
        self._chunks = chunks
        self._interval = interval
        self.closed = False

    async def __aiter__(self):
        for chunk in self._chunks:
            await asyncio.sleep(self._interval)
            yield chunk

    async def aclose(self):
        self.closed = True


class CenterConfigClientTest(unittest.IsolatedAsyncioTestCase):
    TOKEN = "center-token-value-abc"

    def setUp(self):
        self.card_specs = make_card_specs((0, 1))

    def _client(
        self, responses, *, clock=None, via_transport=False, timeout=3.0
    ):
        seen = []
        queue = list(responses)

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        transport = httpx.MockTransport(handler)
        kwargs = {"transport": transport}
        owned_http = None
        if not via_transport:
            owned_http = httpx.AsyncClient(
                transport=transport, follow_redirects=True
            )

        async def cleanup():
            if owned_http is not None:
                await owned_http.aclose()

        self.addAsyncCleanup(cleanup)
        client = CenterConfigClient(
            "https://center.example:8443",
            self.TOKEN,
            None,
            self.card_specs,
            timeout=timeout,
            client=owned_http,
            transport=None if owned_http is not None else transport,
            clock=clock or (lambda: 1234.5),
        )
        return client, seen

    def _payload_response(self, payload=None, status=200):
        return httpx.Response(
            status,
            json=center_payload() if payload is None else payload,
        )

    async def test_fetch_sends_expected_request_and_updates_config(self):
        client, seen = self._client(
            [self._payload_response()], clock=lambda: 999.0
        )
        config = await client.fetch()

        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.path, "/api/cluster/config")
        self.assertEqual(request.headers.get("X-Agent-Token"), self.TOKEN)
        self.assertEqual(config.server_id, "server-70")
        self.assertEqual(config.epoch, 4)
        self.assertEqual(config.revision, 12)
        self.assertEqual(tuple(config.vl_gpus), (0, 1))
        self.assertEqual(tuple(config.v6_gpus), (1,))
        self.assertIsNone(config.last_error)
        self.assertEqual(config.updated_at, 999.0)

    async def test_fetch_accepts_string_epoch_and_preserves_it_on_failure(self):
        payload = center_payload()
        payload["epoch"] = "9aa3b93e970c"
        client, _ = self._client([
            self._payload_response(payload),
            httpx.Response(401, json={"detail": "unauthorized"}),
        ])
        good = await client.fetch()
        failed = await client.fetch()

        self.assertEqual(good.epoch, "9aa3b93e970c")
        self.assertIsNone(good.last_error)
        self.assertEqual(failed.epoch, "9aa3b93e970c")
        self.assertEqual(failed.server_id, good.server_id)
        self.assertIsNotNone(failed.last_error)

    async def test_fetch_works_with_injected_transport(self):
        client, seen = self._client(
            [self._payload_response()], via_transport=True
        )
        config = await client.fetch()

        self.assertEqual(len(seen), 1)
        self.assertEqual(tuple(config.vl_gpus), (0, 1))
        await client.aclose()

    async def test_401_preserves_last_known_good_without_leaking_token(self):
        client, _ = self._client(
            [
                self._payload_response(),
                httpx.Response(401, json={"detail": "unauthorized"}),
            ],
            clock=lambda: 111.0,
        )
        good = await client.fetch()
        failed = await client.fetch()

        self.assertEqual(failed.server_id, good.server_id)
        self.assertEqual(failed.epoch, good.epoch)
        self.assertEqual(failed.revision, good.revision)
        self.assertEqual(failed.vl_gpus, good.vl_gpus)
        self.assertEqual(failed.v6_gpus, good.v6_gpus)
        self.assertEqual(failed.updated_at, good.updated_at)
        self.assertIsNotNone(failed.last_error)
        self.assertIn("401", failed.last_error)
        self.assertNotIn(self.TOKEN, failed.last_error)
        self.assertNotIn(self.TOKEN, repr(failed))

    async def test_transport_and_timeout_errors_preserve_last_known_good(self):
        for error in (
            httpx.ConnectError("connection refused"),
            httpx.ReadTimeout("timed out"),
        ):
            with self.subTest(error=type(error).__name__):
                client, _ = self._client(
                    [self._payload_response(), error]
                )
                good = await client.fetch()
                failed = await client.fetch()

                self.assertEqual(failed.vl_gpus, good.vl_gpus)
                self.assertEqual(failed.v6_gpus, good.v6_gpus)
                self.assertEqual(failed.updated_at, good.updated_at)
                self.assertIsNotNone(failed.last_error)
                self.assertNotIn(self.TOKEN, failed.last_error)

    async def test_redirect_is_not_followed_and_preserves_config(self):
        client, seen = self._client([
            self._payload_response(),
            httpx.Response(302, headers={"Location": "https://evil.example/"}),
        ])
        good = await client.fetch()
        failed = await client.fetch()

        self.assertEqual(len(seen), 2)
        self.assertEqual(failed.vl_gpus, good.vl_gpus)
        self.assertIsNotNone(failed.last_error)
        self.assertIn("302", failed.last_error)

    async def test_oversized_response_is_rejected_and_preserves_config(self):
        big = json.dumps(
            {"server_id": "s", "epoch": 1, "revision": 1,
             "domains": {"PADDLEOCR": {"gpus": [0]}},
             "padding": "x" * (300 * 1024)}
        )
        client, _ = self._client([
            self._payload_response(),
            httpx.Response(200, content=big.encode("utf-8")),
        ])
        good = await client.fetch()
        failed = await client.fetch()

        self.assertEqual(failed.vl_gpus, good.vl_gpus)
        self.assertEqual(failed.updated_at, good.updated_at)
        self.assertIsNotNone(failed.last_error)

    async def test_invalid_json_and_invalid_center_config_preserve_config(self):
        cases = [
            httpx.Response(200, content=b"not json"),
            httpx.Response(200, json={"server_id": "s", "epoch": 1,
                                      "revision": 2, "domains": {}}),
            httpx.Response(200, json={"server_id": "s"}),
        ]
        for response in cases:
            with self.subTest(response=response):
                client, _ = self._client(
                    [self._payload_response(), response]
                )
                good = await client.fetch()
                failed = await client.fetch()

                self.assertEqual(failed.server_id, good.server_id)
                self.assertEqual(failed.epoch, good.epoch)
                self.assertEqual(failed.vl_gpus, good.vl_gpus)
                self.assertEqual(failed.updated_at, good.updated_at)
                self.assertIsNotNone(failed.last_error)

    async def test_initial_failure_returns_empty_config_with_error(self):
        client, _ = self._client([
            httpx.Response(401, json={"detail": "unauthorized"}),
        ])
        config = await client.fetch()

        self.assertEqual(tuple(config.vl_gpus), ())
        self.assertEqual(tuple(config.v6_gpus), ())
        self.assertIsNotNone(config.last_error)
        self.assertIn("401", config.last_error)

    async def test_non_https_center_url_is_rejected(self):
        with self.assertRaises(ValueError):
            CenterConfigClient(
                "http://center.example:8443",
                self.TOKEN,
                None,
                self.card_specs,
            )

    async def test_compressed_response_is_rejected(self):
        client, _ = self._client([
            self._payload_response(),
            httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                content=gzip.compress(b"{}"),
            ),
        ])
        good = await client.fetch()
        failed = await client.fetch()

        self.assertEqual(failed.vl_gpus, good.vl_gpus)
        self.assertIsNotNone(failed.last_error)

    async def test_all_json_parse_failures_preserve_config_without_body_echo(self):
        marker = "SENSITIVE-BODY-MARKER"
        cases = {
            "recursion": b"[" * 10000 + b"]" * 10000,
            "invalid_utf8": b"\xff\xfe" + marker.encode(),
            "plain_text": marker.encode(),
        }
        for name, content in cases.items():
            with self.subTest(case=name):
                client, _ = self._client([
                    self._payload_response(),
                    httpx.Response(200, content=content),
                ])
                good = await client.fetch()
                failed = await client.fetch()

                self.assertEqual(failed.server_id, good.server_id)
                self.assertEqual(failed.epoch, good.epoch)
                self.assertEqual(failed.revision, good.revision)
                self.assertEqual(failed.vl_gpus, good.vl_gpus)
                self.assertEqual(failed.v6_gpus, good.v6_gpus)
                self.assertEqual(failed.updated_at, good.updated_at)
                self.assertIsNotNone(failed.last_error)
                self.assertIn("JSON", failed.last_error)
                self.assertNotIn(marker, failed.last_error)
                self.assertNotIn(self.TOKEN, failed.last_error)
                if name == "recursion":
                    self.assertIn("RecursionError", failed.last_error)

    async def test_total_deadline_aborts_slow_drip_and_preserves_config(self):
        stream = SlowDripStream([b" "] * 100, interval=0.03)
        client, _ = self._client(
            [
                self._payload_response(),
                httpx.Response(200, stream=stream),
            ],
            clock=lambda: 111.0,
            timeout=0.15,
        )
        good = await client.fetch()
        started = time.monotonic()
        failed = await client.fetch()
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 1.0)
        self.assertTrue(stream.closed)
        self.assertEqual(failed.server_id, good.server_id)
        self.assertEqual(failed.epoch, good.epoch)
        self.assertEqual(failed.vl_gpus, good.vl_gpus)
        self.assertEqual(failed.v6_gpus, good.v6_gpus)
        self.assertEqual(failed.updated_at, good.updated_at)
        self.assertIsNotNone(failed.last_error)
        self.assertIn("Timeout", failed.last_error)
        self.assertNotIn(self.TOKEN, failed.last_error)


if __name__ == "__main__":
    unittest.main()
