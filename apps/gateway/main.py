"""Cloud Runの公開Gateway起動点。secretを含み得る依存ライブラリの出力を遮断する。"""
import os
import sys


def main() -> int:
    with open(os.devnull, "wb") as output:
        os.dup2(output.fileno(), 1)
        os.dup2(output.fileno(), 2)
    if len(sys.argv) != 1:
        return 2
    try:
        import json
        from pathlib import Path

        config_path = Path(os.environ["GA4_BRIDGE_CONFIG"])
        configuration = json.loads(config_path.read_text(encoding="utf-8"))

        import uvicorn

        from product_app import create_app
        from settings import GatewaySettings

        app = create_app(GatewaySettings.from_dict(configuration))
        uvicorn.run(app, host="0.0.0.0", port=8080, access_log=False, log_config=None, proxy_headers=False)
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
