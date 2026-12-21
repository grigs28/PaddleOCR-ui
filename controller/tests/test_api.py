"""回环 HTTP API 契约测试（Task 4）。

固定要求：

- ``GET /health`` 无鉴权、只读，返回 controller/state/lease/engines/inflight/
  gpu/version，且绝不包含 token。
- ``GET /status`` 与所有写操作必须携带正确的 ``X-Controller-Token``；
  token 未配置、文件不合规（非普通文件、非 0600、可疑路径）时一律 401。
- ensure 成功 200；闸门/租约不可用 503；租约或加载超时 504。
- touch end 未知 ID 返回 200 no-op；release 返回 202 + operation id，重复 409。
- disabled/dry_run 状态可观察，且真实动作不能由 API 绕过。
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from controller.api import create_app, read_controller_token
from controller.config import ControllerSettings
from controller.service import (
    ActivityLimitError,
    EngineLoadTimeoutError,
    EngineNotLoadedError,
    LeaseLostError,
    LeaseWaitTimeoutError,
    OwnerMismatchError,
    ReleaseConflictError,
    ReleaseInProgressError,
    ServiceDisabledError,
    ServiceError,
    WriteUnavailableError,
)

TOKEN = "controller-test-token-0123456789"
TOKEN_HEADER = "X-Controller-Token"


def _snapshot(**overrides) -> dict:
    snapshot = {
        "state": "ready",
        "enabled": True,
        "dry_run": False,
        "takeover": True,
        "write_operations_available": True,
        "lease": {
            "lease_id": "lease-1",
            "epoch": 7,
            "domain": "PADDLEOCR",
            "server_id": "srv-71",
            "gpus": [0],
            "workers": 1,
            "expires_at": 1893456000,
        },
        "engines": {
            "vl": {
                "state": "ready",
                "loaded": True,
                "inflight": 1,
                "waiters": 0,
                "idle_deadline": None,
                "stop_pending": False,
                "last_error": None,
                "warmup_until": None,
            },
            "v6": {
                "state": "idle",
                "loaded": False,
                "inflight": 0,
                "waiters": 0,
                "idle_deadline": None,
                "stop_pending": False,
                "last_error": "stop_failed",
                "warmup_until": None,
            },
        },
        "inflight": {"total": 1, "vl": 1, "v6": 0},
        "ensure_waiters": 0,
        "operation": None,
        "recovery_until": None,
        "last_error": None,
        "gpu_free": True,
        "startup_pending": False,
        "owner_verified": True,
    }
    snapshot.update(overrides)
    return snapshot


class FakeService:
    """记录调用并可注入异常的最小 ControllerService 替身。"""

    def __init__(self) -> None:
        self.snapshot_data = _snapshot()
        self.ensure_result = _snapshot()
        self.ensure_error: Exception | None = None
        self.touch_result = {
            "engine": "vl",
            "phase": "end",
            "active_count": 0,
            "state": "ready",
        }
        self.touch_error: Exception | None = None
        self.warmup_result = _snapshot()
        self.warmup_error: Exception | None = None
        self.release_result = "operation-abc"
        self.release_error: Exception | None = None
        self.calls: list[tuple] = []

    def snapshot(self) -> dict:
        self.calls.append(("snapshot",))
        return self.snapshot_data

    def health_snapshot(self) -> dict:
        self.calls.append(("health_snapshot",))
        data = self.snapshot_data
        engines = {
            engine: {
                key: value
                for key, value in summary.items()
                if key
                in (
                    "state",
                    "loaded",
                    "waiters",
                    "inflight",
                    "idle_deadline",
                    "stop_pending",
                    "warmup_until",
                )
            }
            for engine, summary in data.get("engines", {}).items()
        }
        return {
            "state": data.get("state"),
            "enabled": data.get("enabled"),
            "dry_run": data.get("dry_run"),
            "takeover": data.get("takeover"),
            "write_operations_available": data.get("write_operations_available"),
            "lease_held": data.get("lease") is not None,
            "engines": engines,
            "inflight": data.get("inflight"),
            "gpu_free": data.get("gpu_free"),
            "startup_pending": data.get("startup_pending", False),
        }

    async def ensure(self, engine: str, request_id: str, wait_s: int) -> dict:
        self.calls.append(("ensure", engine, request_id, wait_s))
        if self.ensure_error is not None:
            raise self.ensure_error
        return self.ensure_result

    def touch(self, engine: str, request_id: str, phase: str) -> dict:
        self.calls.append(("touch", engine, request_id, phase))
        if self.touch_error is not None:
            raise self.touch_error
        return self.touch_result

    async def warmup(self, engine: str) -> dict:
        self.calls.append(("warmup", engine))
        if self.warmup_error is not None:
            raise self.warmup_error
        return self.warmup_result

    def request_release(self, force: bool = False) -> str:
        self.calls.append(("release", force))
        if self.release_error is not None:
            raise self.release_error
        return self.release_result


class BombClient:
    """任何真实动作调用都视为 API 绕过闸门。"""

    def __getattr__(self, name):
        async def _fail(*args, **kwargs):
            raise AssertionError(f"真实动作被调用: {name}")

        return _fail


def _write_token_file(path: Path, token: str, mode: int = 0o600) -> None:
    path.write_text(token + "\n", encoding="utf-8")
    os.chmod(path, mode)


class ApiTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp = Path(self._tmpdir.name)
        self.token_file = self.tmp / "controller.token"
        _write_token_file(self.token_file, TOKEN)
        self.settings = ControllerSettings(
            enabled=True,
            dry_run=False,
            takeover=True,
            controller_token_file=self.token_file,
        )
        self.service = FakeService()
        self.app = create_app(self.settings, self.service, version="9.9.9")
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()

    def headers(self, token: str | None = TOKEN) -> dict[str, str]:
        if token is None:
            return {}
        return {TOKEN_HEADER: token}

    async def get_json(self, path: str, *, token: str | None = None):
        response = await self.client.get(path, headers=self.headers(token))
        return response, await response.json()

    async def post_json(self, path: str, payload, *, token: str | None = TOKEN):
        response = await self.client.post(
            path, json=payload, headers=self.headers(token)
        )
        return response, await response.json()


class HealthTest(ApiTestBase):
    async def test_health_is_read_only_and_has_required_fields(self) -> None:
        response, payload = await self.get_json("/health", token=None)

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["controller"], "paddleocr-controller")
        self.assertEqual(payload["version"], "9.9.9")
        for key in (
            "state",
            "lease_held",
            "engines",
            "inflight",
            "gpu",
            "release_scoped",
        ):
            with self.subTest(key=key):
                self.assertIn(key, payload)
        self.assertEqual(payload["state"], "ready")
        self.assertIs(payload["lease_held"], True)
        self.assertEqual(payload["gpu"]["free"], True)
        # legacy FakeService 无 release_scoped，不得误报支持 scoped release。
        self.assertIs(payload["release_scoped"], False)

    async def test_health_release_scoped_capability_reflects_service(self) -> None:
        response, payload = await self.get_json("/health", token=None)
        self.assertEqual(response.status, 200)
        self.assertIs(payload["release_scoped"], False)
        legacy_calls: list[tuple] = []

        async def release_scoped(force=False, gpus=None):
            legacy_calls.append((force, gpus))
            return {"status": "completed", "scoped": True, "gpus": [0]}

        self.service.release_scoped = release_scoped
        response, payload = await self.get_json("/health", token=None)
        self.assertEqual(response.status, 200)
        self.assertIs(payload["release_scoped"], True)
        self.assertEqual(legacy_calls, [])
        self.assertNotIn("token", payload)

    async def test_health_never_exposes_token(self) -> None:
        secret = "SUPER-SECRET-TOKEN"
        self.service.snapshot_data = _snapshot(token=secret)

        response, payload = await self.get_json("/health", token=None)

        self.assertEqual(response.status, 200)
        self.assertNotIn("token", payload)
        self.assertNotIn(secret, json.dumps(payload))

    async def test_health_redacts_lease_identity_operation_and_errors(self) -> None:
        response, payload = await self.get_json("/health", token=None)

        self.assertEqual(response.status, 200)
        serialized = json.dumps(payload)
        for forbidden in (
            "lease-1",
            "lease_id",
            "server_id",
            "srv-71",
            "gpus",
            "operation",
            "last_error",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, payload)
                self.assertNotIn(forbidden, serialized)
        self.assertEqual(payload["engines"]["vl"]["state"], "ready")
        self.assertFalse(payload["engines"]["vl"]["stop_pending"])
        self.assertTrue(payload["engines"]["v6"]["stop_pending"] is False)

    async def test_health_and_status_expose_startup_pending(self) -> None:
        for state in ("startup_incomplete", "takeover_pending"):
            with self.subTest(state=state):
                self.service.snapshot_data = _snapshot(
                    state=state, startup_pending=True
                )

                response, payload = await self.get_json("/health", token=None)
                self.assertEqual(response.status, 200)
                self.assertEqual(payload["state"], state)
                self.assertTrue(payload["startup_pending"])

                response, payload = await self.get_json(
                    "/status", token=TOKEN
                )
                self.assertEqual(response.status, 200)
                self.assertEqual(payload["state"], state)
                self.assertTrue(payload["startup_pending"])

    async def test_status_exposes_owner_verified_boolean(self) -> None:
        for value in (True, False):
            with self.subTest(value=value):
                self.service.snapshot_data = _snapshot(
                    owner_verified=value
                )
                response, payload = await self.get_json(
                    "/status", token=TOKEN
                )
                self.assertEqual(response.status, 200)
                self.assertIs(payload["owner_verified"], value)

    async def test_status_does_not_expose_owner_details(self) -> None:
        response, payload = await self.get_json("/status", token=TOKEN)
        self.assertEqual(response.status, 200)
        serialized = json.dumps(payload)
        for forbidden in (
            "takeover.ok",
            "lifecycle_owner",
            "lease_management",
            "container_management",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, serialized)

    async def test_status_exposes_authenticated_detail(self) -> None:
        response, payload = await self.get_json("/status", token=TOKEN)

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["lease"]["lease_id"], "lease-1")
        self.assertEqual(payload["lease"]["server_id"], "srv-71")
        self.assertEqual(payload["lease"]["gpus"], [0])
        self.assertIn("operation", payload)
        self.assertEqual(payload["engines"]["v6"]["last_error"], "stop_failed")

    async def test_health_does_not_require_token_configuration(self) -> None:
        self.settings.controller_token_file = None

        response, payload = await self.get_json("/health", token=None)

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["controller"], "paddleocr-controller")


class TokenAuthTest(ApiTestBase):
    async def test_status_requires_configured_and_matching_token(self) -> None:
        cases = (
            (None, 401),
            ("wrong-token", 401),
            (TOKEN + "x", 401),
            (TOKEN, 200),
        )
        for token, expected in cases:
            with self.subTest(token=token):
                response, payload = await self.get_json("/status", token=token)
                self.assertEqual(response.status, expected)
                if expected == 401:
                    self.assertEqual(payload["error"], "unauthorized")

    async def test_missing_token_configuration_fails_closed(self) -> None:
        self.settings.controller_token_file = None

        response, payload = await self.get_json("/status", token=TOKEN)

        self.assertEqual(response.status, 401)
        self.assertEqual(payload["error"], "unauthorized")

    async def test_non_0600_token_file_is_rejected(self) -> None:
        os.chmod(self.token_file, 0o644)

        response, payload = await self.get_json("/status", token=TOKEN)

        self.assertEqual(response.status, 401)
        self.assertEqual(payload["error"], "unauthorized")

    async def test_directory_token_path_is_rejected(self) -> None:
        directory = self.tmp / "token-dir"
        directory.mkdir()
        self.settings.controller_token_file = directory

        response, payload = await self.get_json("/status", token=TOKEN)

        self.assertEqual(response.status, 401)
        self.assertEqual(payload["error"], "unauthorized")

    async def test_suspicious_token_paths_are_rejected(self) -> None:
        suspicious = (
            "/",
            "/.",
            "//",
            "/tmp/../etc/passwd",
            "relative/token",
            str(self.tmp) + "/",
        )
        for value in suspicious:
            with self.subTest(value=value):
                self.assertIsNone(
                    read_controller_token(
                        SimpleNamespace(controller_token_file=value)
                    )
                )

    async def test_all_write_routes_require_token(self) -> None:
        routes = (
            ("/ensure", {"engine": "vl", "request_id": "req-1", "wait_s": 30}),
            ("/touch", {"engine": "vl", "request_id": "req-1", "phase": "end"}),
            ("/warmup", {"engine": "vl"}),
            ("/release", {"force": False}),
        )
        for path, payload in routes:
            for token in (None, "wrong-token"):
                with self.subTest(path=path, token=token):
                    self.service.calls.clear()
                    response, body = await self.post_json(
                        path, payload, token=token
                    )
                    self.assertEqual(response.status, 401)
                    self.assertEqual(body["error"], "unauthorized")
                    self.assertEqual(self.service.calls, [])

    async def test_status_returns_snapshot_without_token(self) -> None:
        secret = "SUPER-SECRET-TOKEN"
        self.service.snapshot_data = _snapshot(token=secret)

        response, payload = await self.get_json("/status", token=TOKEN)

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["state"], "ready")
        self.assertIs(payload["dry_run"], False)
        self.assertNotIn("token", payload)
        self.assertNotIn(secret, json.dumps(payload))


class EnsureTest(ApiTestBase):
    async def test_ensure_success_returns_200_and_calls_service(self) -> None:
        response, payload = await self.post_json(
            "/ensure", {"engine": "vl", "request_id": "req-1", "wait_s": 180}
        )

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["state"], "ready")
        self.assertIn(
            ("ensure", "vl", "req-1", 180), self.service.calls
        )

    async def test_ensure_response_is_whitelisted(self) -> None:
        secret = "SUPER-SECRET-TOKEN"
        self.service.ensure_result = _snapshot(token=secret, private=secret)

        response, payload = await self.post_json(
            "/ensure", {"engine": "vl", "request_id": "req-1", "wait_s": 180}
        )

        self.assertEqual(response.status, 200)
        self.assertNotIn("token", payload)
        self.assertNotIn("private", payload)
        self.assertNotIn(secret, json.dumps(payload))

    async def test_ensure_unavailable_maps_to_503(self) -> None:
        cases = (
            ServiceDisabledError("disabled"),
            WriteUnavailableError("dry run"),
            LeaseLostError("lost"),
            ServiceError("controller error", code="controller_error"),
        )
        for error in cases:
            with self.subTest(error=type(error).__name__):
                self.service.ensure_error = error
                response, payload = await self.post_json(
                    "/ensure",
                    {"engine": "vl", "request_id": "req-1", "wait_s": 180},
                )
                self.assertEqual(response.status, 503)
                self.assertEqual(payload["error"], error.code)

    async def test_ensure_timeouts_map_to_504(self) -> None:
        cases = (
            LeaseWaitTimeoutError("lease timeout"),
            EngineLoadTimeoutError("load timeout"),
        )
        for error in cases:
            with self.subTest(error=type(error).__name__):
                self.service.ensure_error = error
                response, payload = await self.post_json(
                    "/ensure",
                    {"engine": "vl", "request_id": "req-1", "wait_s": 180},
                )
                self.assertEqual(response.status, 504)
                self.assertEqual(payload["error"], error.code)

    async def test_ensure_invalid_payload_returns_400(self) -> None:
        cases = (
            {},
            {"engine": "nope", "request_id": "req-1", "wait_s": 10},
            {"engine": "vl", "request_id": "", "wait_s": 10},
            {"engine": "vl", "request_id": "req-1", "wait_s": 0},
            {"engine": "vl", "request_id": "req-1", "wait_s": True},
            {"engine": "vl", "request_id": "req-1", "wait_s": "10"},
        )
        for payload in cases:
            with self.subTest(payload=payload):
                self.service.calls.clear()
                response, body = await self.post_json("/ensure", payload)
                self.assertEqual(response.status, 400)
                self.assertEqual(body["error"], "bad_request")
                self.assertEqual(self.service.calls, [])

    async def test_ensure_unexpected_error_is_sanitized(self) -> None:
        self.service.ensure_error = RuntimeError("boom SECRET-TOKEN stack")

        response, payload = await self.post_json(
            "/ensure", {"engine": "vl", "request_id": "req-1", "wait_s": 10}
        )

        self.assertEqual(response.status, 500)
        self.assertEqual(payload["error"], "internal_error")
        self.assertNotIn("SECRET", json.dumps(payload))

    async def test_disabled_controller_cannot_be_bypassed_by_api(self) -> None:
        settings = ControllerSettings(
            controller_token_file=self.token_file,
            enabled=False,
        )
        from controller.service import ControllerService

        service = ControllerService(
            settings,
            lease=BombClient(),
            engines=BombClient(),
            agent=BombClient(),
        )
        app = create_app(settings, service, version="9.9.9")
        server = TestServer(app)
        client = TestClient(server)
        await client.start_server()
        self.addAsyncCleanup(client.close)

        response = await client.post(
            "/ensure",
            json={"engine": "vl", "request_id": "req-1", "wait_s": 10},
            headers={TOKEN_HEADER: TOKEN},
        )
        self.assertEqual(response.status, 503)
        self.assertEqual((await response.json())["error"], "disabled")

    async def test_dry_run_controller_rejects_write_without_real_actions(self) -> None:
        settings = ControllerSettings(
            controller_token_file=self.token_file,
            enabled=True,
            dry_run=True,
            takeover=False,
        )
        from controller.service import ControllerService

        service = ControllerService(
            settings,
            lease=BombClient(),
            engines=BombClient(),
            agent=BombClient(),
        )
        app = create_app(settings, service, version="9.9.9")
        server = TestServer(app)
        client = TestClient(server)
        await client.start_server()
        self.addAsyncCleanup(client.close)

        response = await client.post(
            "/ensure",
            json={"engine": "vl", "request_id": "req-1", "wait_s": 10},
            headers={TOKEN_HEADER: TOKEN},
        )
        self.assertEqual(response.status, 503)
        self.assertEqual((await response.json())["error"], "write_unavailable")

        response = await client.get("/status", headers={TOKEN_HEADER: TOKEN})
        status = await response.json()
        self.assertIs(status["dry_run"], True)
        self.assertIs(status["enabled"], True)


class TouchTest(ApiTestBase):
    async def test_touch_end_unknown_id_is_200_noop(self) -> None:
        response, payload = await self.post_json(
            "/touch", {"engine": "vl", "request_id": "unknown", "phase": "end"}
        )

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["phase"], "end")
        self.assertEqual(payload["active_count"], 0)

    async def test_touch_response_is_whitelisted(self) -> None:
        secret = "SUPER-SECRET-TOKEN"
        self.service.touch_result = {
            "engine": "vl",
            "phase": "end",
            "active_count": 0,
            "state": "ready",
            "token": secret,
            "private": secret,
        }

        response, payload = await self.post_json(
            "/touch", {"engine": "vl", "request_id": "req-1", "phase": "end"}
        )

        self.assertEqual(response.status, 200)
        self.assertNotIn("token", payload)
        self.assertNotIn("private", payload)
        self.assertNotIn(secret, json.dumps(payload))

    async def test_touch_invalid_payload_returns_400(self) -> None:
        cases = (
            {},
            {"engine": "both", "request_id": "req-1", "phase": "start"},
            {"engine": "vl", "request_id": "req-1", "phase": "pause"},
            {"engine": "vl", "request_id": "", "phase": "start"},
        )
        for payload in cases:
            with self.subTest(payload=payload):
                self.service.calls.clear()
                response, body = await self.post_json("/touch", payload)
                self.assertEqual(response.status, 400)
                self.assertEqual(body["error"], "bad_request")
                self.assertEqual(self.service.calls, [])

    async def test_touch_activity_limit_maps_to_429(self) -> None:
        self.service.touch_error = ActivityLimitError("too many")

        response, payload = await self.post_json(
            "/touch", {"engine": "vl", "request_id": "req-1", "phase": "start"}
        )

        self.assertEqual(response.status, 429)
        self.assertEqual(payload["error"], "activity_limit")

    async def test_touch_write_unavailable_maps_to_503(self) -> None:
        self.service.touch_error = WriteUnavailableError("dry run")

        response, payload = await self.post_json(
            "/touch", {"engine": "vl", "request_id": "req-1", "phase": "start"}
        )

        self.assertEqual(response.status, 503)
        self.assertEqual(payload["error"], "write_unavailable")

    async def test_touch_stopped_engine_maps_to_409(self) -> None:
        self.service.touch_error = EngineNotLoadedError("engine stopped")

        response, payload = await self.post_json(
            "/touch", {"engine": "vl", "request_id": "req-1", "phase": "heartbeat"}
        )

        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"], "engine_not_loaded")

    async def test_ensure_owner_mismatch_maps_to_503(self) -> None:
        self.service.ensure_error = OwnerMismatchError("owner mismatch")

        response, payload = await self.post_json(
            "/ensure", {"engine": "vl", "request_id": "req-1", "wait_s": 30}
        )

        self.assertEqual(response.status, 503)
        self.assertEqual(payload["error"], "owner_mismatch")


class WarmupTest(ApiTestBase):
    async def test_warmup_success_returns_200(self) -> None:
        response, payload = await self.post_json("/warmup", {"engine": "v6"})

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["state"], "ready")
        self.assertIn(("warmup", "v6"), self.service.calls)

    async def test_warmup_timeout_maps_to_504(self) -> None:
        self.service.warmup_error = EngineLoadTimeoutError("load timeout")

        response, payload = await self.post_json("/warmup", {"engine": "vl"})

        self.assertEqual(response.status, 504)
        self.assertEqual(payload["error"], "engine_load_timeout")

    async def test_warmup_invalid_engine_returns_400(self) -> None:
        response, payload = await self.post_json("/warmup", {"engine": "both"})

        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"], "bad_request")


class ReleaseTest(ApiTestBase):
    async def test_release_returns_202_and_operation_id(self) -> None:
        response, payload = await self.post_json("/release", {})

        self.assertEqual(response.status, 202)
        self.assertEqual(payload["operation_id"], "operation-abc")
        self.assertEqual(payload["status"], "accepted")
        self.assertIn(("release", False), self.service.calls)

    async def test_release_forwards_force(self) -> None:
        response, payload = await self.post_json("/release", {"force": True})

        self.assertEqual(response.status, 202)
        self.assertIn(("release", True), self.service.calls)

    async def test_duplicate_release_maps_to_409(self) -> None:
        self.service.release_error = ReleaseConflictError("already running")

        response, payload = await self.post_json("/release", {})

        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"], "release_conflict")

    async def test_release_in_progress_maps_to_409(self) -> None:
        self.service.release_error = ReleaseInProgressError("in progress")

        response, payload = await self.post_json("/release", {})

        self.assertEqual(response.status, 409)
        self.assertEqual(payload["error"], "release_in_progress")

    async def test_release_disabled_maps_to_503(self) -> None:
        self.service.release_error = ServiceDisabledError("disabled")

        response, payload = await self.post_json("/release", {})

        self.assertEqual(response.status, 503)
        self.assertEqual(payload["error"], "disabled")

    async def test_release_invalid_force_returns_400(self) -> None:
        response, payload = await self.post_json("/release", {"force": "yes"})

        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"], "bad_request")

    async def test_release_malformed_json_returns_400(self) -> None:
        response = await self.client.post(
            "/release",
            data="{not-json",
            headers={
                TOKEN_HEADER: TOKEN,
                "Content-Type": "application/json",
            },
        )

        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "bad_request")


class TokenFileTest(unittest.TestCase):
    """token 文件读取的静态边界。"""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp = Path(self._tmpdir.name)

    def test_valid_0600_file_is_read_and_trimmed(self) -> None:
        path = self.tmp / "token"
        _write_token_file(path, TOKEN)

        token = read_controller_token(
            SimpleNamespace(controller_token_file=path)
        )

        self.assertEqual(token, TOKEN)

    def test_non_regular_and_permissive_files_are_rejected(self) -> None:
        directory = self.tmp / "dir"
        directory.mkdir()
        forbidden = self.tmp / "token-0644"
        _write_token_file(forbidden, TOKEN, mode=0o644)
        group_readable = self.tmp / "token-0640"
        _write_token_file(group_readable, TOKEN, mode=0o640)

        for path in (directory, forbidden, group_readable):
            with self.subTest(path=path):
                self.assertIsNone(
                    read_controller_token(
                        SimpleNamespace(controller_token_file=path)
                    )
                )

    def test_empty_token_file_is_rejected(self) -> None:
        path = self.tmp / "empty"
        path.write_text("\n", encoding="utf-8")
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)

        self.assertIsNone(
            read_controller_token(SimpleNamespace(controller_token_file=path))
        )

    def test_symlink_token_file_is_rejected(self) -> None:
        target = self.tmp / "real-token"
        _write_token_file(target, TOKEN)
        link = self.tmp / "controller.token"
        os.symlink(target, link)

        self.assertIsNone(
            read_controller_token(SimpleNamespace(controller_token_file=link))
        )

    def test_unset_path_is_rejected(self) -> None:
        for value in (None, "", "   "):
            with self.subTest(value=value):
                self.assertIsNone(
                    read_controller_token(
                        SimpleNamespace(controller_token_file=value)
                    )
                )


if __name__ == "__main__":
    unittest.main()
