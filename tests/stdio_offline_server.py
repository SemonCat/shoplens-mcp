"""The real stdio server, with its browser confined to the synthetic offline site.

Used by test_stdio_browser.py only: it proves stdout stays protocol-clean while
the browser launches, warns and serves pages inside the server process.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import test_browser_dom as offline  # noqa: E402

from shoplens_mcp import server  # noqa: E402
from shoplens_mcp.browser import BrowserSession  # noqa: E402
from shoplens_mcp.taobao import TaobaoProvider  # noqa: E402

server._provider = TaobaoProvider(
    BrowserSession(
        offline.SETTINGS,
        state_file=Path(sys.argv[1]),
        context_hook=offline.offline_routes,
        executable=offline.EXE,
        launch_overrides={"firefox_user_prefs": offline.DEAD_PROXY},
    )
)
server.serve()
