#!/usr/bin/env python3
"""Linux entrypoint for max-mcp-server.

The package is read-only and uses MAX_STATE_DIR/MAX_PROFILE from the environment.
"""

from max_mcp_server.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
