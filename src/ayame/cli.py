"""Command line interface."""

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import NoReturn

DEFAULT_CONFIG = "/config/config.yaml"
# Read from the directory of the config file.
FEEDS_FILE = "feeds.yaml"


def feeds_path(config_path: str) -> Path:
    return Path(config_path).with_name(FEEDS_FILE)


def exit_now(code: int) -> NoReturn:
    """End the process without waiting for its threads.

    A parser that was given up (limits.parse_in_thread) may still be running in
    its thread, for ever if it is stuck. Python waits for every thread before it
    exits, so a normal exit would never end and the container never restart.
    asyncio has already waited for them by now, for up to 300 seconds.
    """
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn
    from uvicorn.config import STARTUP_FAILURE

    from ayame.app import create_app
    from ayame.config import load_auth, load_config
    from ayame.logutil import setup_logging

    config = load_config(args.config, feeds_path(args.config))
    auth = load_auth(os.environ)
    setup_logging(config.log.level)
    scheduler_failed = False

    def stop() -> None:
        # Not a signal: uvicorn raises a signal it caught again after shutting
        # down, and the process would end with that instead of exit code 1.
        nonlocal scheduler_failed
        scheduler_failed = True
        server.should_exit = True

    app = create_app(config, auth, on_scheduler_failure=stop)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=config.server.host,
            port=config.server.port,
            # X-Forwarded-For is used for the client address in "fever auth failed",
            # but only when the request comes from one of these proxies.
            proxy_headers=bool(config.server.trusted_proxies()),
            forwarded_allow_ips=config.server.trusted_proxies(),
            log_config=None,
            access_log=False,
        )
    )
    # The rest is what uvicorn.run() does, which gives no access to its server.
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if scheduler_failed:
        # Without a scheduler nothing is crawled: fail, so the container restarts.
        exit_now(1)
    return 0 if server.started else STARTUP_FAILURE


def cmd_import_opml(args: argparse.Namespace) -> int:
    from ayame.opml import OpmlError, dedupe, parse_opml, to_yaml_fragment

    try:
        feeds = parse_opml(Path(args.file).read_bytes())
    except (OSError, OpmlError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    kept, dropped = dedupe(feeds)
    for feed in dropped:
        print(f"warning: duplicate feed skipped: {feed.url}", file=sys.stderr)
    sys.stdout.write(to_yaml_fragment(kept, titles=not args.no_titles))
    return 0


def cmd_export_opml(args: argparse.Namespace) -> int:
    from ayame.config import load_config
    from ayame.db import connect
    from ayame.opml import export_opml

    config = load_config(args.config, feeds_path(args.config))
    conn = connect(config.database.path, config.database.busy_timeout_ms)
    try:
        sys.stdout.write(export_opml(conn))
    finally:
        conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ayame",
        description="A headless, self-hosted RSS reader that provides only the Fever API",
    )
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        help=f"config file (default: {DEFAULT_CONFIG}). {FEEDS_FILE} is read"
        " from the same directory",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "serve", help="run the Fever API server and the crawler"
    ).set_defaults(func=cmd_serve)
    p = sub.add_parser(
        "import-opml", help=f"convert an OPML file into YAML for {FEEDS_FILE}"
    )
    p.add_argument("file")
    p.add_argument(
        "--no-titles",
        action="store_true",
        help="drop the titles in the OPML and write each feed as its URL."
        " Feeds then get their own titles, so names you gave them in your"
        " previous reader are lost",
    )
    p.set_defaults(func=cmd_import_opml)
    sub.add_parser(
        "export-opml", help="print all subscribed feeds as OPML"
    ).set_defaults(func=cmd_export_opml)
    return parser


def main(argv: list[str] | None = None) -> int:
    from ayame.config import ConfigError

    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
