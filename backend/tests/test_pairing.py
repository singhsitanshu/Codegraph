"""Tests for pairing local clients, run against stand-in client executables."""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from app import companion, pairing


# Mimics the `mcp get/add/remove` behavior and output of codex 0.180.0 and
# Claude Code 2.1.352. Every call's arguments, and the token variables it was
# launched with, are appended to calls.jsonl.
FAKE_CLIENT = r'''
import json, os, sys
from pathlib import Path

client, *args = sys.argv[1:]
home = Path(os.environ["HOME"])
tokens = {k: v for k, v in os.environ.items() if k.startswith("CODEGRAPH_")}
with open(home / "calls.jsonl", "a") as log:
    log.write(json.dumps({"args": args, "tokens": tokens}) + "\n")
config = home / f"{client}.json"
if args[0] != "mcp":
    (home / "session.json").write_text(
        json.dumps({"args": args, "env": dict(os.environ), "cwd": os.getcwd()}))
    sys.exit(0)
action = args[1]
if action == "list":
    servers = [{"name": "codegraph", "enabled": True},
               {"name": "docs", "enabled": True}, {"name": "off", "enabled": False}]
    if args[-2:] != ["--disable", "plugins"]:
        servers.append({"name": "plugsrv", "enabled": True})
    print(json.dumps(servers))
    sys.exit(0)
if (home / f"fail-{action}").exists():
    print("failure quoting other-secret", file=sys.stderr)
    sys.exit(3)
if action == "add":
    if client == "codex":
        server = {"url": args[args.index("--url") + 1],
                   "auth": args[args.index("--bearer-token-env-var") + 1]}
    else:
        assert args[args.index("--scope") + 1] == "user"
        server = {"url": args[7], "auth": args[args.index("--header") + 1]}
    config.write_text(json.dumps(server))
elif not config.exists():
    print("No MCP server named 'codegraph' found.", file=sys.stderr)
    sys.exit(1)
elif action == "remove":
    config.unlink()
else:
    server = json.loads(config.read_text())
    if client == "codex":
        print(json.dumps({"name": "codegraph", "transport": {
            "type": "streamable_http", "url": server["url"],
            "bearer_token_env_var": server["auth"], "http_headers": None}}))
    else:
        print(f"""codegraph:
  Scope: User config (available in all your projects)
  Status: x Failed to connect
  Issue: ECONNREFUSED: Unable to connect. Is the computer able to access the url?
  Type: http
  URL: {server["url"]}
  Headers:
    {server["auth"]}

To remove this server, run: claude mcp remove codegraph -s user""")
'''

CLIENTS = ["codex", "claude"]
FOREIGN_AUTH = {"codex": "OTHER_TOKEN", "claude": "Authorization: Bearer other-secret"}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    binaries = tmp_path / "bin"
    binaries.mkdir()
    script = tmp_path / "fake_client.py"
    script.write_text(FAKE_CLIENT)
    for client in CLIENTS:
        # A shebang cannot name an interpreter whose path contains a space.
        executable = binaries / client
        executable.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" {client} "$@"\n')
        executable.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(binaries))
    return tmp_path


def _token(home: Path, client: str) -> str:
    return (home / ".config/codegraph" / f"{client}.token").read_text()


def _files(home: Path) -> set[str]:
    return {path.name for path in (home / ".config/codegraph").iterdir() if path.is_file()}


def _calls(home: Path) -> list[dict]:
    log = home / "calls.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.mark.parametrize("client", CLIENTS)
def test_pair_authenticates_only_the_new_token(home: Path, client: str) -> None:
    assert pairing.pairing_id(client) is None

    assert pairing.main(["pair", client]) == 0

    token = _token(home, client)
    assert pairing.authenticate(token) == (client, pairing.pairing_id(client))
    assert pairing.authenticate(token + "x") is None
    assert pairing.authenticate("") is None


def test_clients_have_separate_tokens(home: Path) -> None:
    pairing.pair("codex")
    pairing.pair("claude")

    pairing.revoke("codex")

    assert pairing.pairing_id("codex") is None
    assert pairing.authenticate(_token(home, "claude")) == (
        "claude",
        pairing.pairing_id("claude"),
    )


def test_unknown_client_has_no_pairing(home: Path) -> None:
    assert pairing.pairing_id("../codex") is None


@pytest.mark.parametrize("client", CLIENTS)
def test_registration_refers_to_the_token_by_variable(home: Path, client: str) -> None:
    pairing.pair(client, port=8123)

    registered = json.loads((home / f"{client}.json").read_text())
    assert registered == {
        "url": "http://127.0.0.1:8123/mcp",
        "auth": {
            "codex": "CODEGRAPH_CODEX_TOKEN",
            "claude": "Authorization: Bearer ${CODEGRAPH_CLAUDE_TOKEN}",
        }[client],
    }


@pytest.mark.parametrize("client", CLIENTS)
def test_token_stays_out_of_arguments_output_and_hash_file(
    home: Path, client: str, capfd: pytest.CaptureFixture[str]
) -> None:
    pairing.main(["pair", client])
    token = _token(home, client)
    pairing.main(["pair", client])
    pairing.main(["revoke", client])

    captured = capfd.readouterr()
    assert token not in captured.out + captured.err
    assert token not in (home / "calls.jsonl").read_text()


def test_files_are_private(home: Path) -> None:
    directory = home / ".config/codegraph"
    directory.mkdir(parents=True, mode=0o755)

    pairing.pair("codex")

    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert {path.name: stat.S_IMODE(path.stat().st_mode) for path in directory.iterdir()} == {
        "codex.token": 0o600,
        "codex.sha256": 0o600,
        "workspace": 0o700,
    }
    assert _token(home, "codex") not in (directory / "codex.sha256").read_text()


@pytest.mark.parametrize("client", CLIENTS)
def test_pairing_again_replaces_the_token_and_keeps_the_registration(
    home: Path, client: str
) -> None:
    pairing.pair(client)
    old_token = _token(home, client)

    pairing.pair(client)

    assert pairing.authenticate(old_token) is None
    assert pairing.authenticate(_token(home, client)) is not None
    assert sum(call["args"][1] == "add" for call in _calls(home)) == 1


def test_failed_rotation_leaves_no_temporary_files(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pairing.pair("codex")
    old_token = _token(home, "codex")

    def fail(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(pairing.os, "replace", fail)
    assert pairing.main(["pair", "codex"]) == 1

    assert pairing.authenticate(old_token) is not None
    assert _files(home) == {"codex.token", "codex.sha256"}


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("command", ["pair", "revoke"])
def test_unrelated_server_with_the_same_name_is_left_alone(
    home: Path, client: str, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    unrelated = json.dumps({"url": "http://127.0.0.1:8000/mcp", "auth": FOREIGN_AUTH[client]})
    (home / f"{client}.json").write_text(unrelated)

    assert pairing.main([command, client]) == 1

    assert (home / f"{client}.json").read_text() == unrelated
    assert pairing.pairing_id(client) is None
    assert "other-secret" not in capsys.readouterr().err


def test_registration_for_a_remote_url_is_not_ours(home: Path) -> None:
    (home / "codex.json").write_text(
        json.dumps({"url": "https://example.com/mcp", "auth": "CODEGRAPH_CODEX_TOKEN"})
    )

    with pytest.raises(pairing.PairingError, match="different MCP server"):
        pairing.pair("codex")


@pytest.mark.parametrize("client", CLIENTS)
def test_changing_the_port_requires_revoking_first(home: Path, client: str) -> None:
    pairing.pair(client)
    token = _token(home, client)

    with pytest.raises(pairing.PairingError, match="revoke"):
        pairing.pair(client, port=9000)
    assert pairing.authenticate(token) is not None

    pairing.revoke(client)
    pairing.pair(client, port=9000)


@pytest.mark.parametrize("action", ["get", "add"])
def test_failed_registration_creates_no_token(
    home: Path, action: str, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / f"fail-{action}").touch()

    assert pairing.main(["pair", "codex"]) == 1

    assert _files(home) == set()
    assert "other-secret" not in capsys.readouterr().err


@pytest.mark.parametrize("client", CLIENTS)
def test_revoke_removes_access_and_registration(home: Path, client: str) -> None:
    pairing.pair(client)
    token = _token(home, client)

    assert pairing.main(["revoke", client]) == 0
    assert pairing.main(["revoke", client]) == 0

    assert pairing.authenticate(token) is None
    assert _files(home) == set()
    assert not (home / f"{client}.json").exists()


def test_revoke_works_without_the_client_installed(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pairing.pair("codex")
    token = _token(home, "codex")
    (home / "bin/codex").unlink()

    assert pairing.main(["revoke", "codex"]) == 1

    assert pairing.authenticate(token) is None
    assert "Access is revoked" in capsys.readouterr().err


def _run_session(home: Path, client: str) -> dict:
    # `run` replaces its process, so it needs one of its own.
    child = os.fork()
    if child == 0:
        try:
            pairing.run(client)
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0
    return json.loads((home / "session.json").read_text())


@pytest.mark.parametrize("client", CLIENTS)
def test_run_gives_the_client_only_its_token_and_harmless_variables(
    home: Path, client: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "NEO4J_PASSWORD"):
        monkeypatch.setenv(name, "fake")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake-sign-in")
    pairing.pair("codex")
    pairing.pair("claude")

    session = _run_session(home, client)

    environment = session["env"]
    assert not {name for name, value in environment.items() if value == "fake"}
    assert environment["CLAUDE_CODE_OAUTH_TOKEN"] == "fake-sign-in"
    assert {name for name in environment if name.startswith("CODEGRAPH_")} == {
        pairing.TOKEN_VARIABLES[client]
    }
    assert environment[pairing.TOKEN_VARIABLES[client]] == _token(home, client)
    assert _token(home, client) not in json.dumps(session["args"])
    assert Path(session["cwd"]) == (home / ".config/codegraph/workspace").resolve()


def test_run_restricts_codex(home: Path) -> None:
    pairing.pair("codex")

    arguments = _run_session(home, "codex")["args"]

    assert "--no-daemon" in arguments
    assert arguments[arguments.index("--sandbox") + 1] == "read-only"
    assert arguments[arguments.index("--ask-for-approval") + 1] == "on-request"
    assert "shell_tool" in arguments
    assert arguments[arguments.index("plugins") - 1] == "--disable"
    # A plugin's server must not be named: Codex would reject its settings.
    assert [argument for argument in arguments if "mcp_servers" in argument] == [
        "mcp_servers.docs.enabled=false"
    ]


def test_run_restricts_claude_to_our_server(home: Path) -> None:
    pairing.pair("claude", port=8123)

    arguments = _run_session(home, "claude")["args"]

    assert arguments[arguments.index("--tools") + 1] == "ToolSearch"
    assert arguments[-2:] == ["--permission-mode", "manual"]
    assert "--strict-mcp-config" in arguments
    # Only the desktop app approves our tools beforehand.
    assert not {"--allowedTools", "--allowed-tools"} & set(arguments)
    assert json.loads(arguments[arguments.index("--mcp-config") + 1])["mcpServers"] == {
        "codegraph": {
            "type": "http",
            "url": "http://127.0.0.1:8123/mcp",
            "headers": {"Authorization": "Bearer ${CODEGRAPH_CLAUDE_TOKEN}"},
        }
    }


@pytest.mark.parametrize("client", CLIENTS)
def test_connect_starts_the_restricted_client_with_the_question_prompt(
    home: Path, client: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def serve(name: str, port: int, token: str, start_client: companion.StartClient) -> None:
        assert (port, token) == (8000, _token(home, client))
        assert start_client("question-1").wait() == 0

    pairing.pair(client)
    run_session = _run_session(home, client)
    monkeypatch.setattr(companion, "connect", serve)

    pairing.connect(client)

    session = json.loads((home / "session.json").read_text())
    *options, prompt = session["args"]
    assert options == run_session["args"]
    assert "Question ID: question-1\n" in prompt
    assert session["cwd"] == run_session["cwd"]
    assert session["env"].keys() == run_session["env"].keys()


SIGN_IN_STATUS = {"codex": "codex login status", "claude": "claude auth status"}


@pytest.mark.parametrize("client", CLIENTS)
def test_run_prints_the_billing_notice_before_the_client_replaces_it(
    home: Path, client: str, capfd: pytest.CaptureFixture[str]
) -> None:
    pairing.pair(client)

    _run_session(home, client)

    output = capfd.readouterr().out
    assert output.count("may incur API charges") == 1
    assert SIGN_IN_STATUS[client] in output
    assert _token(home, client) not in output


@pytest.mark.parametrize("client", CLIENTS)
def test_connect_prints_the_billing_notice_once_before_any_question(
    home: Path, client: str, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def serve(name: str, port: int, token: str, start_client: companion.StartClient) -> None:
        before = capfd.readouterr().out
        assert before.count("may incur API charges") == 1
        assert SIGN_IN_STATUS[client] in before
        assert token not in before
        for question_id in ("question-1", "question-2"):
            assert start_client(question_id).wait() == 0

    pairing.pair(client)
    monkeypatch.setattr(companion, "connect", serve)

    pairing.connect(client)

    assert "API charges" not in capfd.readouterr().out
    # The notice never checks the sign-in itself.
    assert not any(call["args"][0] in ("login", "auth") for call in _calls(home))


def test_connect_requires_the_paired_port(home: Path) -> None:
    pairing.pair("codex", port=9000)

    with pytest.raises(pairing.PairingError, match="9000"):
        pairing.connect("codex")


def test_run_requires_a_complete_private_pairing(home: Path) -> None:
    with pytest.raises(pairing.PairingError, match="not paired"):
        pairing.run("codex")

    pairing.pair("codex")
    token_path = home / ".config/codegraph/codex.token"
    token_path.chmod(0o644)
    with pytest.raises(pairing.PairingError, match="accessible to other users"):
        pairing.run("codex")

    token_path.chmod(0o600)
    token_path.write_text("stale")
    with pytest.raises(pairing.PairingError, match="incomplete"):
        pairing.run("codex")


@pytest.mark.parametrize("port", ["0", "65536", "http"])
def test_invalid_port_is_rejected(home: Path, port: str) -> None:
    with pytest.raises(SystemExit):
        pairing.main(["pair", "codex", "--port", port])
    assert _calls(home) == []
