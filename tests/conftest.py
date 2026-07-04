import os
import sys
import types
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("__REEL_WATCHER_RESTARTED", "1")


if "ctranslate2" not in sys.modules:
    ctranslate2 = types.ModuleType("ctranslate2")
    ctranslate2.get_cuda_device_count = lambda: 0
    sys.modules["ctranslate2"] = ctranslate2


if "requests" not in sys.modules:
    requests = types.ModuleType("requests")
    sys.modules["requests"] = requests


if "mcp.server.fastmcp" not in sys.modules:
    mcp_module = types.ModuleType("mcp")
    server_module = types.ModuleType("mcp.server")
    fastmcp_module = types.ModuleType("mcp.server.fastmcp")

    class FastMCP:
        def __init__(self, _name):
            self._tool_manager = types.SimpleNamespace(_tools={})

        def tool(self):
            def decorator(func):
                self._tool_manager._tools[func.__name__] = func
                return func

            return decorator

        def run(self):
            return None

    fastmcp_module.FastMCP = FastMCP
    sys.modules["mcp"] = mcp_module
    sys.modules["mcp.server"] = server_module
    sys.modules["mcp.server.fastmcp"] = fastmcp_module
