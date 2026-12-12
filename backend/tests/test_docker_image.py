"""Docker 镜像内容校验（Task 2 打包修复）。

生产容器回归发现 `/app/.env.example` 缺失会导致
``test_env_example_defaults_to_false`` 失败。镜像必须只复制示例文件，
绝不把真实 `.env`（含密码）打进镜像。

静态检查只在源码仓库执行；运行时检查只在容器 `/app` 内执行。
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "docker" / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
CONTAINER_APP = Path("/app")


@unittest.skipUnless(
    DOCKERFILE.is_file() and DOCKERIGNORE.is_file(),
    "镜像内没有源码 Dockerfile，跳过静态检查",
)
class DockerfileSourceTest(unittest.TestCase):
    def setUp(self):
        self.dockerfile = DOCKERFILE.read_text(encoding="utf-8")
        self.dockerignore = DOCKERIGNORE.read_text(encoding="utf-8")

    def test_image_copies_env_example(self):
        self.assertRegex(
            self.dockerfile,
            r"(?m)^\s*COPY\s+\.env\.example\s+\.env\.example\s*$",
            "Dockerfile 必须 COPY .env.example .env.example",
        )

    def test_image_does_not_copy_real_env(self):
        for line in self.dockerfile.splitlines():
            stripped = line.strip()
            if not stripped.upper().startswith("COPY "):
                continue
            sources = stripped.split()[1:-1]
            for source in sources:
                self.assertNotIn(
                    source, (".env", "./.env"),
                    "真实 .env 含密码，不得 COPY 进镜像",
                )

    def test_dockerignore_does_not_exclude_env_example(self):
        patterns = {
            line.strip() for line in self.dockerignore.splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        self.assertNotIn(".env.example", patterns)
        self.assertNotIn(".env", patterns, ".env 应通过 COPY 约束而不是忽略规则")

    def test_copy_is_before_cmd(self):
        copy_index = re.search(
            r"(?m)^\s*COPY\s+\.env\.example\s+\.env\.example\s*$",
            self.dockerfile,
        ).start()
        cmd_index = re.search(r"(?m)^\s*CMD\s+", self.dockerfile).start()
        self.assertLess(copy_index, cmd_index)


@unittest.skipUnless(
    (CONTAINER_APP / "backend").is_dir(),
    "仅在容器 /app 内执行镜像内容检查",
)
class ContainerImageEnvExampleTest(unittest.TestCase):
    def test_image_contains_env_example(self):
        self.assertTrue(
            (CONTAINER_APP / ".env.example").is_file(),
            "镜像缺少 /app/.env.example，容器测试将无法读取默认配置",
        )


if __name__ == "__main__":
    unittest.main()
