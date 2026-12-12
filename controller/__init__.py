"""PaddleOCR 域控制器。

独立部署包：不得 import ``backend.*``，不读取 UI 的 ``.env``，不进入现有 UI
镜像或 compose。本包只包含控制器自身的基础设施。
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
