"""面向 CAD 的 MCP 服务器，支持 STA 调度、图纸查询与离线几何计算。"""

from .config import AppConfig, CadConfig, load_config
from .errors import CadError, ErrorCode
from .version import __version__

__all__ = ["AppConfig", "CadConfig", "CadError", "ErrorCode", "load_config", "__version__"]
