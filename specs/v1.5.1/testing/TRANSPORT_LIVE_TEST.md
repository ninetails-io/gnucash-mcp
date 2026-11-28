# Live test: the networked transports (PR #206)

What the automated tests cover, and the few checks that still want a
person at the keyboard. Branch: `feat/http-transport` on
JamesRao98's fork, merging into `develop` as PR #206.

## What the suite already proves

`tests/test_transport.py` (the selector) and
`tests/test_transport_live.py` (the wire) run on every push:

| Check | Where |
|---|---|
| stdio is the default; the other variables never touch it | `test_transport.py::TestStdioDefault` |
| sse and streamable-http serve a tool call to the SDK's own client | `test_transport_live.py::TestSse`, `::TestStreamableHttp` |
| `localhost` and `127.0.0.1` both reach a loopback bind (the regression in the branch's second commit) | `::test_localhost_is_served_too`, `::test_loopback_names_pass_the_gate` |
| A forged `Host` header is refused with 421 | `::test_forged_host_header_is_refused` |
| `GNUCASH_MCP_ALLOWED_HOSTS` replaces the list and the wire enforces it | `::TestConfiguredAllowList` |
| A non-loopback bind derives its list from the bind address | `test_transport.py::TestAllowedHosts` |
| A wildcard bind with no list, a bad port, two books: refused at startup with the reason | `test_transport.py::TestAllowedHosts`, `::TestPort`, `::TestOneBookPerNetworkedProcess` |
| A networked start prints where it listens and that nothing authenticates a caller; stdio prints nothing | `test_transport.py::TestStartupNotice` |
| stdio as a subprocess, the way a launcher runs it | `test_transport_live.py::TestStdio` |

The wire tests bind to port 0 and read back the port the OS chose.
Never pin a port in a test: the maintainer's machine has Apache on
8000, which is the documented default and fine for examples.

## The manual half

Run from a checkout of the branch. Use a test copy of a book, never
the live one, and a port other than 8000 on a machine that has Apache.

### 1. Claude Code as the HTTP client

```bash
GNUCASH_BOOK_PATH=/path/to/test-copy.gnucash GNUCASH_MCP_TRANSPORT=streamable-http GNUCASH_MCP_PORT=8765 uv run python -m gnucash_mcp
```

In another shell:

```bash
claude mcp add --transport http gnucash-http http://localhost:8765/mcp
```

```bash
claude -p "Call get_book_summary and tell me the book's currency."
```

Pass: the server's first line on stderr names the transport and
address and says "No authentication"; the answer names the test
book's currency. Repeat with
`127.0.0.1` in place of `localhost`; both must work. Remove the entry
afterwards with `claude mcp remove gnucash-http`.

### 2. The LAN address, from this machine

No second machine is needed. The gate only ever sees the `Host`
header, and the Mac can send itself the one a LAN client would send.
Bind to the machine's LAN address (`ipconfig getifaddr en0` prints
it) and connect through that address instead of loopback:

```bash
GNUCASH_BOOK_PATH=/path/to/test-copy.gnucash GNUCASH_MCP_TRANSPORT=streamable-http GNUCASH_MCP_HOST=192.168.1.20 GNUCASH_MCP_PORT=8765 uv run python -m gnucash_mcp
```

```bash
claude mcp add --transport http gnucash-lan http://192.168.1.20:8765/mcp
```

Pass: the same one-shot prompt answers. This is the exact case the
branch's second commit set out to fix. A phone's browser on the same
network opening `http://192.168.1.20:8765/mcp` is a one-tap proof the
port is reachable off the machine: any answer, even a 406, is the
server speaking.

### 3. The two startup refusals, by eye

Wildcard with no list:

```bash
GNUCASH_BOOK_PATH=/path/to/test-copy.gnucash GNUCASH_MCP_TRANSPORT=streamable-http GNUCASH_MCP_HOST=0.0.0.0 uv run python -m gnucash_mcp
```

Pass: exits at once; the message names `GNUCASH_MCP_ALLOWED_HOSTS`.

Two books:

```bash
GNUCASH_BOOK_PATH=/path/a.gnucash:/path/b.gnucash GNUCASH_MCP_TRANSPORT=sse uv run python -m gnucash_mcp
```

Pass: exits at once; the message says one book per process and names
`switch_book`.

### 4. The existing Claude Desktop entry

Nothing in the branch may change stdio. Restart Claude Desktop with
the usual `gnucash` entry (no transport variable set) and ask for the
book summary.

Pass: answers as before. This is the check only the maintainer's
machine can run.

## Record

Date, GnuCash version, Claude Code version, and pass/fail per check
go here before the PR merges.

| Check | Result | Notes |
|---|---|---|
| 1 Claude Code over streamable-http, `localhost` and `127.0.0.1` | pass, 2026-11-28 | Claude Code in the desktop app connected to `http://localhost:8765/mcp` and `get_book_summary` answered USD (29 core tools listed). A raw `initialize` returned 200 by `localhost` and by `127.0.0.1`, and 421 with a forged `Host`. The terminal `claude -p` run failed on the CLI's own login (401), before reaching the server. |
| 2 LAN address | pass, 2026-11-28 | Bound to `10.10.10.20:8765`. A raw MCP session through that address initialized (200) and `get_book_summary` answered USD. `Host: localhost:8765` and a forged `Host` were both refused with 421, and `localhost:8765` itself no longer accepted a connection. Probed from the same machine; no second device was used. |
| 3 Startup refusals | pass, 2026-11-28 | Both exit 1 with the message as written: the wildcard bind names `GNUCASH_MCP_ALLOWED_HOSTS`, two books says one book per process and names `switch_book`. |
| 4 Desktop stdio | pass, 2026-11-28 | Claude Desktop's `gnucash` entry pointed at a checkout of the branch (`uv run --directory … gnucash-mcp --debug --modules=all`, no transport variable) and returned the book summary, alongside the bundle and the MySQL entry on the released code. |

Run on macOS with the server at 1.5.0 plus this branch and Claude
Code 2.1.163. No GnuCash desktop step: the branch touches no storage.
