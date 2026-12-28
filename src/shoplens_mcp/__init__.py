"""ShopLens MCP: read-only Taobao product lookup over MCP stdio."""

__version__ = "0.1.0a0"


def main() -> None:
    from .cli import main as cli_main

    raise SystemExit(cli_main())
