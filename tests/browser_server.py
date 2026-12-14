"""Run an isolated backend on an ephemeral test port, leaving production alone."""

import sys
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from calier.app import create_app  # noqa: E402
from calier.config import load_config  # noqa: E402

if __name__ == "__main__":
    config, output, database = load_config(Path(sys.argv[1]))
    port = int(sys.argv[2])
    app = create_app(output, database, concurrency=config.concurrency,
                     max_bytes=config.max_file_mb * 1024 * 1024,
                     subfolder=config.subfolder, port=port)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
