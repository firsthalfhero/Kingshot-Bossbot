"""Run the read-only status page:  .\\.venv\\Scripts\\python.exe status_server.py [--port 8765]

Open http://localhost:8765/ on this PC, or http://<this-PC's-LAN-address>:8765/ from the phone.
It only reads state.json, the logs and the policy files; it cannot tap or change anything.
"""
import argparse
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
from ksbot.config import load_config  # noqa: E402
from ksbot.status.server import serve  # noqa: E402


def lan_address() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=str(ROOT / "config.yml"))
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    config = load_config(Path(a.config))
    print(f"status page: http://localhost:{a.port}/  and  http://{lan_address()}:{a.port}/", flush=True)
    serve(config, a.host, a.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
