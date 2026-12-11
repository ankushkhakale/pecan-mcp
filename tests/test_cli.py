"""Configuration boundary tests; no PEcAn requests or workflow submissions."""

from types import SimpleNamespace

import pytest

from pecan_mcp import cli


@pytest.fixture
def server(monkeypatch):
    for name in ("PECAN_MCP_TRANSPORT", "PECAN_MCP_HOST", "PECAN_MCP_PORT"):
        monkeypatch.delenv(name, raising=False)
    instance = SimpleNamespace(
        settings=SimpleNamespace(host=None, port=None),
        run_streamable_http_async=lambda: None,
        calls=[],
    )
    instance.run = lambda **kwargs: instance.calls.append(kwargs)
    monkeypatch.setattr(cli, "create_server", lambda: instance)
    monkeypatch.setattr(cli, "_configure_logging", lambda: None)
    return instance




def test_explicit_flags_override_even_invalid_environment(server, monkeypatch):
    monkeypatch.setenv("PECAN_MCP_TRANSPORT", "invalid")
    monkeypatch.setenv("PECAN_MCP_HOST", "not a host")
    monkeypatch.setenv("PECAN_MCP_PORT", "invalid")
    cli.main(["--transport", "stdio", "--host", "::1", "--port", "8766"])
    assert server.calls == [{"transport": "stdio"}]
    assert (server.settings.host, server.settings.port) == ("::1", 8766)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PECAN_MCP_TRANSPORT", "sse"),
        ("PECAN_MCP_TRANSPORT", ""),
        ("PECAN_MCP_HOST", ""),
        ("PECAN_MCP_HOST", "http://localhost"),
        ("PECAN_MCP_HOST", "localhost\n"),
        ("PECAN_MCP_PORT", "0"),
        ("PECAN_MCP_PORT", "65536"),
        ("PECAN_MCP_PORT", "3.5"),
        ("PECAN_MCP_PORT", ""),
    ],
)
def test_invalid_environment_fails_before_run(server, monkeypatch, capsys, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as exc:
        cli.main([])
    assert exc.value.code == 2
    assert server.calls == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error:" in captured.err


@pytest.mark.parametrize("args", [["--port", "-1"], ["--host", "bad/path"], ["--transport", "sse"]])
def test_invalid_flags_fail_cleanly(server, capsys, args):
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2
    assert server.calls == []
    assert capsys.readouterr().out == ""


def test_http_requires_sdk_transport_capability(server, capsys):
    del server.run_streamable_http_async
    with pytest.raises(SystemExit) as exc:
        cli.main(["--transport", "streamable-http"])
    assert exc.value.code == 2
    assert server.calls == []
    assert "1.8.0" in capsys.readouterr().err


def test_runtime_errors_do_not_disclose_upstream_secrets(server, caplog):
    def fail(**kwargs):
        raise RuntimeError("https://user:secret@upstream.invalid/private?token=secret")

    server.run = fail
    with pytest.raises(SystemExit) as exc:
        cli.main([])
    assert exc.value.code == 1
    assert "secret" not in caplog.text
    assert "upstream.invalid" not in caplog.text


def test_http_logging_filter_excludes_child_loggers():
    import logging

    filtering = cli._ExcludeHTTPLogs()
    for name in ("httpx", "httpx.client", "httpcore", "httpcore.connection"):
        record = logging.LogRecord(name, logging.ERROR, __file__, 1, "secret", (), None)
        assert not filtering.filter(record)
    record = logging.LogRecord("pecan_mcp", logging.INFO, __file__, 1, "safe", (), None)
    assert filtering.filter(record)
