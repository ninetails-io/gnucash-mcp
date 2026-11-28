"""The transport selector (GNUCASH_MCP_TRANSPORT and friends).

stdio is the default and must stay untouched by every other variable.
The networked transports get exactly the Host allow list that lets a
client reach them: the SDK's own loopback list for a loopback bind
(replacing it refused ``http://localhost:PORT``), the bind address
otherwise, and a refusal for a wildcard bind with no list, since no
request carries 0.0.0.0 in its Host header. A networked process serves
one book: switch_book and the write disarm are process-wide.
"""

import pytest

from gnucash_mcp.server import (
    _build_help_text,
    _resolve_transport,
    _transport_notice,
)


def _env(**kw):
    return {f"GNUCASH_MCP_{k}": v for k, v in kw.items()}


class TestStdioDefault:
    def test_no_variables_means_stdio(self):
        assert _resolve_transport({}, 1) == ("stdio", None, None, None)

    def test_stdio_ignores_host_port_and_book_count(self):
        env = _env(TRANSPORT="stdio", HOST="0.0.0.0", PORT="abc")
        assert _resolve_transport(env, 3) == ("stdio", None, None, None)

    def test_transport_name_is_case_and_space_insensitive(self):
        t, *_ = _resolve_transport(_env(TRANSPORT=" Streamable-HTTP "), 1)
        assert t == "streamable-http"

    def test_unknown_transport_exits_with_the_options(self):
        with pytest.raises(SystemExit, match="stdio, sse, streamable-http"):
            _resolve_transport(_env(TRANSPORT="websocket"), 1)


class TestPort:
    def test_default_port(self):
        assert _resolve_transport(_env(TRANSPORT="sse"), 1)[2] == 8000

    def test_non_integer_port_exits(self):
        with pytest.raises(SystemExit, match="integer"):
            _resolve_transport(_env(TRANSPORT="sse", PORT="abc"), 1)

    @pytest.mark.parametrize("port", ["0", "65536", "-1"])
    def test_out_of_range_port_exits(self, port):
        with pytest.raises(SystemExit, match="between 1 and 65535"):
            _resolve_transport(_env(TRANSPORT="sse", PORT=port), 1)


class TestAllowedHosts:
    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]"])
    def test_loopback_bind_keeps_the_sdk_list(self, host):
        """None means: leave mcp.settings.transport_security alone, so
        localhost, 127.0.0.1 and [::1] all keep working on any port."""
        t, h, p, allowed = _resolve_transport(_env(TRANSPORT="sse", HOST=host), 1)
        assert (h, p, allowed) == (host, 8000, None)

    def test_lan_bind_trusts_the_bind_address(self):
        env = _env(TRANSPORT="streamable-http", HOST="192.168.1.5", PORT="9000")
        *_, allowed = _resolve_transport(env, 1)
        assert allowed == ["192.168.1.5:9000", "192.168.1.5"]

    def test_ipv6_literal_is_bracketed_as_a_host_header_is(self):
        env = _env(TRANSPORT="streamable-http", HOST="fd00::1")
        *_, allowed = _resolve_transport(env, 1)
        assert allowed == ["[fd00::1]:8000", "[fd00::1]"]

    @pytest.mark.parametrize("host", ["0.0.0.0", "::", "[::]"])
    def test_wildcard_bind_without_a_list_exits_naming_the_variable(self, host):
        with pytest.raises(SystemExit, match="GNUCASH_MCP_ALLOWED_HOSTS"):
            _resolve_transport(_env(TRANSPORT="sse", HOST=host), 1)

    def test_wildcard_bind_with_a_list_is_accepted(self):
        env = _env(TRANSPORT="sse", HOST="0.0.0.0", ALLOWED_HOSTS="books.lan, books.lan:8000")
        t, h, p, allowed = _resolve_transport(env, 1)
        assert (h, allowed) == ("0.0.0.0", ["books.lan", "books.lan:8000"])

    def test_configured_list_wins_over_every_default(self):
        env = _env(TRANSPORT="sse", HOST="127.0.0.1", ALLOWED_HOSTS="proxy.example")
        assert _resolve_transport(env, 1)[3] == ["proxy.example"]

    def test_blank_entries_in_the_list_are_dropped(self):
        env = _env(TRANSPORT="sse", HOST="10.0.0.2", ALLOWED_HOSTS=" , a.lan ,, ")
        assert _resolve_transport(env, 1)[3] == ["a.lan"]


class TestOneBookPerNetworkedProcess:
    @pytest.mark.parametrize("transport", ["sse", "streamable-http"])
    def test_two_books_are_refused(self, transport):
        with pytest.raises(SystemExit, match="one book per process"):
            _resolve_transport(_env(TRANSPORT=transport), 2)

    def test_one_book_is_served(self):
        assert _resolve_transport(_env(TRANSPORT="sse"), 1)[0] == "sse"

    def test_no_file_book_is_served(self):
        """URI mode: _configured_paths() is empty by construction."""
        assert _resolve_transport(_env(TRANSPORT="sse"), 0)[0] == "sse"


class TestRunServerApplies:
    def test_stdio_leaves_settings_alone(self, monkeypatch):
        from gnucash_mcp import server
        for k in list(server.os.environ):
            if k.startswith("GNUCASH_MCP_"):
                monkeypatch.delenv(k)
        before = (server.mcp.settings.host, server.mcp.settings.port,
                  server.mcp.settings.transport_security)
        calls = []
        monkeypatch.setattr(server.mcp, "run", lambda **kw: calls.append(kw))
        server._run_server()
        assert calls == [{"transport": "stdio"}]
        assert (server.mcp.settings.host, server.mcp.settings.port,
                server.mcp.settings.transport_security) == before

    def test_loopback_http_keeps_the_sdk_allow_list(self, monkeypatch):
        from gnucash_mcp import server
        monkeypatch.setenv("GNUCASH_MCP_TRANSPORT", "streamable-http")
        monkeypatch.setenv("GNUCASH_MCP_PORT", "8765")
        monkeypatch.delenv("GNUCASH_MCP_HOST", raising=False)
        monkeypatch.delenv("GNUCASH_MCP_ALLOWED_HOSTS", raising=False)
        monkeypatch.setattr(server, "_configured_paths", lambda: ["one"])
        sdk_list = server.mcp.settings.transport_security
        monkeypatch.setattr(server.mcp.settings, "host", "127.0.0.1")
        monkeypatch.setattr(server.mcp.settings, "port", 8000)
        calls = []
        monkeypatch.setattr(server.mcp, "run", lambda **kw: calls.append(kw))
        server._run_server()
        assert calls == [{"transport": "streamable-http"}]
        assert server.mcp.settings.port == 8765
        assert server.mcp.settings.transport_security is sdk_list
        assert "localhost:*" in sdk_list.allowed_hosts

    def test_lan_http_installs_the_bind_address(self, monkeypatch):
        from gnucash_mcp import server
        monkeypatch.setenv("GNUCASH_MCP_TRANSPORT", "sse")
        monkeypatch.setenv("GNUCASH_MCP_HOST", "192.168.1.5")
        monkeypatch.delenv("GNUCASH_MCP_PORT", raising=False)
        monkeypatch.delenv("GNUCASH_MCP_ALLOWED_HOSTS", raising=False)
        monkeypatch.setattr(server, "_configured_paths", lambda: ["one"])
        monkeypatch.setattr(server.mcp.settings, "host", "127.0.0.1")
        monkeypatch.setattr(server.mcp.settings, "transport_security",
                            server.mcp.settings.transport_security)
        monkeypatch.setattr(server.mcp, "run", lambda **kw: None)
        server._run_server()
        ts = server.mcp.settings.transport_security
        assert server.mcp.settings.host == "192.168.1.5"
        assert ts.allowed_hosts == ["192.168.1.5:8000", "192.168.1.5"]
        assert "http://192.168.1.5:8000" in ts.allowed_origins


class TestStartupNotice:
    """A networked start says where it listens and that nothing
    authenticates a caller; stdio says nothing (stderr is the host's)."""

    def test_stdio_prints_nothing(self, monkeypatch, capsys):
        from gnucash_mcp import server
        for k in list(server.os.environ):
            if k.startswith("GNUCASH_MCP_"):
                monkeypatch.delenv(k)
        monkeypatch.setattr(server.mcp, "run", lambda **kw: None)
        server._run_server()
        assert capsys.readouterr().err == ""

    def test_loopback_names_this_machine(self):
        line = _transport_notice("streamable-http", "127.0.0.1", 8765)
        assert "streamable-http on 127.0.0.1:8765" in line
        assert "No authentication" in line
        assert "any program on this machine" in line

    def test_lan_bind_names_everyone_who_can_reach_it(self):
        line = _transport_notice("sse", "192.168.1.5", 8000)
        assert "sse on 192.168.1.5:8000" in line
        assert "anyone who can reach this address" in line

    def test_wildcard_bind_is_not_called_local(self):
        line = _transport_notice("sse", "0.0.0.0", 8000)
        assert "anyone who can reach this address" in line

    def test_ipv6_address_is_bracketed(self):
        assert "[fd00::1]:8000" in _transport_notice("sse", "fd00::1", 8000)

    def test_a_networked_start_prints_it(self, monkeypatch, capsys):
        from gnucash_mcp import server
        monkeypatch.setenv("GNUCASH_MCP_TRANSPORT", "streamable-http")
        monkeypatch.setenv("GNUCASH_MCP_PORT", "8765")
        monkeypatch.delenv("GNUCASH_MCP_HOST", raising=False)
        monkeypatch.delenv("GNUCASH_MCP_ALLOWED_HOSTS", raising=False)
        monkeypatch.setattr(server, "_configured_paths", lambda: ["one"])
        monkeypatch.setattr(server.mcp.settings, "host", "127.0.0.1")
        monkeypatch.setattr(server.mcp.settings, "port", 8000)
        monkeypatch.setattr(server.mcp, "run", lambda **kw: None)
        server._run_server()
        err = capsys.readouterr().err
        assert "No authentication" in err and "127.0.0.1:8765" in err


class TestHelpText:
    def test_every_transport_variable_is_documented(self):
        text = _build_help_text()
        for name in ("GNUCASH_MCP_TRANSPORT", "GNUCASH_MCP_HOST",
                     "GNUCASH_MCP_PORT", "GNUCASH_MCP_ALLOWED_HOSTS"):
            assert name in text
