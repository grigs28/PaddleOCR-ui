"""共享安全 secret 文件读取测试（Task 4 fix round 1）。

固定要求：stdlib-only、O_NOFOLLOW、普通文件、权限精确 0600、大小上限；
拒绝 ``/``、``/.``、``//``、``..``、相对路径、目录、symlink 和非 0600 文件。
控制面、中心、Agent、watchdog 统一使用同一实现。
"""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from controller.secure_files import read_secure_secret, validate_secret_path

TOKEN = "shared-secret-token-0123456789"


def _write(path: Path, text: str = TOKEN, mode: int = 0o600) -> None:
    path.write_text(text + "\n", encoding="utf-8")
    os.chmod(path, mode)


class SecureSecretReadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_valid_0600_file_is_trimmed(self) -> None:
        path = self.tmp / "token"
        _write(path)

        self.assertEqual(read_secure_secret(path), TOKEN)

    def test_non_0600_modes_are_rejected(self) -> None:
        for mode in (0o644, 0o640, 0o600 | stat.S_ISUID, 0o400):
            path = self.tmp / f"token-{mode:o}"
            _write(path, mode=mode)
            with self.subTest(mode=oct(mode)):
                self.assertIsNone(read_secure_secret(path))

    def test_directory_fifo_and_symlink_are_rejected(self) -> None:
        directory = self.tmp / "dir"
        directory.mkdir()
        target = self.tmp / "target"
        _write(target)
        link = self.tmp / "link"
        os.symlink(target, link)
        fifo = self.tmp / "fifo"
        os.mkfifo(fifo)

        for path in (directory, link, fifo):
            with self.subTest(path=path.name):
                self.assertIsNone(read_secure_secret(path))

    def test_empty_and_oversized_files_are_rejected(self) -> None:
        empty = self.tmp / "empty"
        _write(empty, text="")
        oversized = self.tmp / "oversized"
        _write(oversized, text="x" * 4097)

        self.assertIsNone(read_secure_secret(empty))
        self.assertIsNone(read_secure_secret(oversized, max_bytes=4096))

    def test_suspicious_paths_are_rejected(self) -> None:
        for value in (
            "/",
            "/.",
            "//",
            "/tmp/../etc/passwd",
            "relative/token",
            str(self.tmp) + "/",
            "",
            "   ",
            None,
        ):
            with self.subTest(value=value):
                self.assertIsNone(validate_secret_path(value))
                self.assertIsNone(read_secure_secret(value))

    def test_controller_settings_wrapper_uses_shared_reader(self) -> None:
        from controller.api import read_controller_token

        path = self.tmp / "controller.token"
        _write(path)

        self.assertEqual(
            read_controller_token(
                SimpleNamespace(controller_token_file=path)
            ),
            TOKEN,
        )
        self.assertIsNone(
            read_controller_token(
                SimpleNamespace(controller_token_file="/tmp/../etc/passwd")
            )
        )


if __name__ == "__main__":
    unittest.main()
