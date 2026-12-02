"""The `denoise-web` start command (REQ-001, REQ-002)."""

import argparse

import uvicorn

from denoise.app import create_app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="denoise-web", description="Serve the denoise web app."
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="address to listen on (default: %(default)s); any other than a "
        "loopback address exposes the app to the network",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="port to listen on (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    uvicorn.run(create_app(), host=args.host, port=args.port)
