"""包入口。`from app import create_app` 可直接用。"""

__version__ = "1.1.1"

from .factory import create_app

__all__ = ["__version__", "create_app"]
