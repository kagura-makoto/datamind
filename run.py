"""Run from the project root, or configure this file in PyCharm."""
import argparse
import os
from pathlib import Path
import uvicorn

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the DataMind website")
    parser.add_argument("--port", type=int, default=int(os.environ.get("DATAMIND_PORT", "8000")))
    parser.add_argument("--data-dir", type=Path)
    args = parser.parse_args()
    if args.data_dir:
        os.environ["DATAMIND_DATA_DIR"] = str(args.data_dir.resolve())
    host = os.environ.get("DATAMIND_BIND", "127.0.0.1")
    port = args.port
    print(f"DataMind: http://{host}:{port}")
    uvicorn.run("backend.app:app", host=host, port=port, reload=False, access_log=False)
