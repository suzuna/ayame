import subprocess
import sys

import pytest
import uvicorn
from uvicorn.config import STARTUP_FAILURE

import ayame.app
import ayame.cli
from ayame.cli import feeds_path, main
from ayame.config import load_config
from ayame.db import connect
from ayame.sync import sync_config

FEEDS = "directories:\n  Tech:\n    - url: https://a.example/feed\n      title: A\n"


def write_config(tmp_path, settings: str = "", feeds: str | None = "") -> str:
    path = tmp_path / "config.yaml"
    path.write_text(
        f"database:\n  path: {tmp_path / 'ayame.db'}\n{settings}", encoding="utf-8"
    )
    if feeds is not None:
        (tmp_path / "feeds.yaml").write_text(feeds, encoding="utf-8")
    return str(path)


@pytest.fixture
def serve(monkeypatch):
    """Run `serve` without a real server. Returns the uvicorn servers that were run."""
    monkeypatch.setenv("AYAME_EMAIL", "me@example.com")
    monkeypatch.setenv("AYAME_PASSWORD", "secret")
    # The real one replaces the handlers of the root logger, pytest's included.
    monkeypatch.setattr("ayame.logutil.setup_logging", lambda level: None)
    servers: list[uvicorn.Server] = []

    def run(self, sockets=None):
        servers.append(self)
        self.started = True
        self.config.app.state.conn.close()

    monkeypatch.setattr(uvicorn.Server, "run", run)
    return servers


def test_serve(tmp_path, serve):
    config = write_config(
        tmp_path,
        "server:\n  host: 127.0.0.1\n  port: 8123\n  forwarded_allow_ips: 10.0.0.1\n",
    )
    assert main(["--config", config, "serve"]) == 0
    [server] = serve
    assert (server.config.host, server.config.port) == ("127.0.0.1", 8123)
    assert server.config.proxy_headers is True
    assert server.config.forwarded_allow_ips == ["10.0.0.1"]
    assert server.config.access_log is False


def test_serve_trusts_no_proxy_when_none_is_configured(tmp_path, serve):
    config = write_config(tmp_path, 'server:\n  forwarded_allow_ips: ""\n')
    assert main(["--config", config, "serve"]) == 0
    assert serve[0].config.proxy_headers is False


def test_serve_exits_with_1_when_the_scheduler_stops(tmp_path, serve, monkeypatch):
    create_app = ayame.app.create_app
    callbacks = []

    def spy(config, auth, on_scheduler_failure):
        callbacks.append(on_scheduler_failure)
        return create_app(config, auth, on_scheduler_failure=on_scheduler_failure)

    def run(self, sockets=None):
        self.started = True
        self.config.app.state.conn.close()
        assert self.should_exit is False
        callbacks[0]()  # what the app does when the scheduler stops
        # uvicorn shuts down when it sees this, as it does for SIGTERM.
        assert self.should_exit is True

    def exit_now(code):
        raise SystemExit(code)

    monkeypatch.setattr(ayame.app, "create_app", spy)
    monkeypatch.setattr(uvicorn.Server, "run", run)
    # Not by returning: Python would wait for a parser thread that never ends.
    monkeypatch.setattr(ayame.cli, "exit_now", exit_now)
    with pytest.raises(SystemExit) as exit_:
        main(["--config", write_config(tmp_path), "serve"])
    assert exit_.value.code == 1


def test_exit_now_does_not_wait_for_threads(tmp_path):
    script = tmp_path / "stuck.py"
    script.write_text(
        "import threading\n"
        "from ayame.cli import exit_now\n"
        "threading.Thread(target=threading.Event().wait).start()\n"
        "print('bye')\n"
        "exit_now(1)\n"
    )
    done = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=30
    )
    assert (done.returncode, done.stdout) == (1, "bye\n")


def test_serve_reports_a_server_that_did_not_start(tmp_path, serve, monkeypatch):
    def run(self, sockets=None):  # e.g. the port is taken
        self.config.app.state.conn.close()

    monkeypatch.setattr(uvicorn.Server, "run", run)
    assert main(["--config", write_config(tmp_path), "serve"]) == STARTUP_FAILURE


def test_export_opml(tmp_path, capsys):
    config_path = write_config(tmp_path, feeds=FEEDS)
    config = load_config(config_path, feeds_path(config_path))
    conn = connect(config.database.path, config.database.busy_timeout_ms)
    sync_config(conn, config)
    conn.close()

    assert main(["--config", config_path, "export-opml"]) == 0
    out = capsys.readouterr().out
    assert out.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert '<outline text="Tech" title="Tech">' in out
    assert 'xmlUrl="https://a.example/feed"' in out


@pytest.mark.parametrize("command", ["serve", "export-opml"])
@pytest.mark.parametrize(
    "settings, feeds, message",
    [
        ("crawl:\n  concurrency: 0\n", "", "crawl.concurrency must be greater than 0"),
        ("crawl:\n  schedule: '0 0 30 2 *'\n", "", "crawl.schedule never runs"),
        ("typo: 1\n", "", "unknown keys"),
        ("", None, "cannot read feeds file"),
    ],
)
def test_config_error_exits_with_2(
    tmp_path, serve, capsys, command, settings, feeds, message
):
    config = write_config(tmp_path, settings, feeds)
    assert main(["--config", config, command]) == 2
    err = capsys.readouterr().err
    assert err.startswith("config error: ") and message in err
    assert serve == []


def test_serve_without_credentials_exits_with_2(tmp_path, serve, monkeypatch, capsys):
    monkeypatch.delenv("AYAME_PASSWORD")
    assert main(["--config", write_config(tmp_path), "serve"]) == 2
    assert "AYAME_PASSWORD" in capsys.readouterr().err
    assert serve == []
