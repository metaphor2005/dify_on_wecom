"""容器内健康检查：python -m dify_on_wecom.healthcheck"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request


def main() -> int:
    port = os.environ.get("HEALTH_PORT", "8080")
    url = f"http://127.0.0.1:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return 0 if response.status == 200 else 1
    except urllib.error.HTTPError as exc:
        # /health 返回 503 时把状态体带上，方便看是哪种降级
        body = exc.read().decode("utf-8", "replace")[:500]
        print(f"healthcheck failed: HTTP {exc.code} {body}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"healthcheck failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
