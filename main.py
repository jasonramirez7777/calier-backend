"""Run the fixed local API with backend/config.json."""
import argparse
from pathlib import Path

import uvicorn

from calier.app import create_app
from calier.config import HOST, PORT, load_config

BASE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description="Calier automatic resource downloader")
    parser.add_argument("--config", type=Path, default=BASE / "config.json")
    args = parser.parse_args()
    try:
        config, output, database = load_config(args.config)
    except (OSError, ValueError) as exc:
        parser.error(f"Invalid backend configuration: {exc}")
    app = create_app(output, database, concurrency=config.concurrency,
                     max_bytes=config.max_file_mb * 1024 * 1024,
                     subfolder=config.subfolder)
    print(f"\nCalier backend: http://{HOST}:{PORT}", flush=True)
    print(f"Saving files to: {output}", flush=True)
    print(f"Configuration: {args.config.resolve()}\n", flush=True)
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")


if __name__ == "__main__":
    main()
