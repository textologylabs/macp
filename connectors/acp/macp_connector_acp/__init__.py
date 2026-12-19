"""Generic ACP connector for the MACP v3 process protocol."""

__version__ = "0.1.0"

from .programs import CONNECTOR_ID, builtin_connectors  # noqa: E402

__all__ = ["CONNECTOR_ID", "__version__", "builtin_connectors"]
