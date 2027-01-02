"""Finding stand-in clients and reading their sign-in."""

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from app import desktop_clients
from app.client_launch import (
    claude_terminal_arguments,
    codex_exec_arguments,
    desktop_environment,
)
from app.handoff.mcp_server import TOOLS


CLAUDE_SIGN_IN = {
    "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
    "email": "person@example.com", "subscriptionType": "max",
}  # fmt: skip


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(desktop_clients, "SYSTEM_FOLDERS", (str(tmp_path / "system"),))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    return tmp_path


def install(home: Path, client: str, script: str, folder: str = ".local/bin") -> Path:
    path = home / folder / client
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)
    return path


def install_codex(home: Path, file: str, keyring: str = "Not logged in", help: str = "") -> None:
    options = help or " ".join(desktop_clients._NEEDED_OPTIONS["codex"][1])
    install(
        home,
        "codex",
        f"""case "$*" in
            'login status --config cli_auth_credentials_store="file"') message='{file}';;
            'login status --config cli_auth_credentials_store="keyring"') message='{keyring}';;
            'exec --help') echo '{options}'; exit;;
        esac
        echo "$message" >&2
        case "$message" in Logged*) exit 0;; *) exit 1;; esac""",
    )


def install_claude(home: Path, status: str, help: str = "") -> None:
    options = help or " ".join(desktop_clients._NEEDED_OPTIONS["claude"][1])
    install(
        home,
        "claude",
        f"""case "$*" in
            'auth status --json') echo '{status}';;
            --help) echo '{options}';;
        esac""",
    )


def status(client: str) -> str:
    return asyncio.run(desktop_clients.client_status(client))


@pytest.mark.parametrize(
    ("file", "keyring", "expected"),
    [
        ("Logged in using ChatGPT", "", "ready"),
        ("Not logged in", "Logged in using ChatGPT", "ready"),
        ("Not logged in", "Not logged in", "signed_out"),
        ("Logged in using an API key - sk-***", "Logged in using ChatGPT", "unsupported"),
        ("Logged in using access token", "", "unsupported"),
        ("Not logged in", "Logged in using Amazon Bedrock API key", "unsupported"),
        ("Logged in using ChatGPT Business API", "", "unsupported"),
        ("Not logged in", "keychain is locked", "unknown"),
        ("", "", "unknown"),
    ],
)
def test_codex_status(home: Path, file: str, keyring: str, expected: str) -> None:
    install_codex(home, file, keyring)
    assert status("codex") == expected


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, "ready"),
        ({"loggedIn": False, "authMethod": "none"}, "signed_out"),
        ({"authMethod": "api_key", "apiKeySource": "ANTHROPIC_API_KEY"}, "unsupported"),
        ({"apiKeySource": "apiKeyHelper"}, "unsupported"),
        ({"authMethod": "oauth_token"}, "unsupported"),
        ({"apiProvider": "bedrock"}, "unsupported"),
        ({"subscriptionType": None}, "unsupported"),
        ({"subscriptionType": "free"}, "unsupported"),
        ({"loggedIn": "yes"}, "unknown"),
    ],
)
def test_claude_status(home: Path, changes: dict[str, object], expected: str) -> None:
    install_claude(home, json.dumps(CLAUDE_SIGN_IN | changes))
    assert status("claude") == expected


def test_missing_broken_and_old_clients(home: Path) -> None:
    assert [status("codex"), status("claude")] == ["missing", "missing"]
    install_codex(home, "Logged in using ChatGPT", help="--json")
    install_claude(home, json.dumps(CLAUDE_SIGN_IN), help="--print")
    assert [status("codex"), status("claude")] == ["unsupported", "unsupported"]
    install_claude(home, "not json")
    assert status("claude") == "unknown"


def test_a_slow_or_endless_client_is_stopped(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(desktop_clients, "COMMAND_SECONDS", 0.5)
    install(home, "codex", f"/bin/sleep 60 & echo $! > {home}/child; wait")
    started = time.monotonic()
    assert status("codex") == "unknown"
    assert time.monotonic() - started < 5
    child = int((home / "child").read_text())
    deadline = time.monotonic() + 5
    while True:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline
        time.sleep(0.02)
    install(home, "claude", "exec /usr/bin/yes")
    assert status("claude") == "unknown"


def test_clients_are_found_in_the_usual_folders(home: Path) -> None:
    for version in ("v9.1.0", "v22.0.0"):
        install(home, "codex", "", f".nvm/versions/node/{version}/bin")
    assert desktop_clients.find_client("codex") == str(
        home / ".nvm/versions/node/v22.0.0/bin/codex"
    )
    expected = install(home, "codex", "", "system")
    assert desktop_clients.find_client("codex") == str(expected)
    expected.chmod(0o644)
    (home / ".local/bin/codex").mkdir(parents=True)
    assert "v22.0.0" in str(desktop_clients.find_client("codex"))


def test_a_client_in_a_closed_folder_is_skipped(home: Path) -> None:
    hidden = install(home, "codex", "", "closed/bin")
    (home / "system").mkdir()
    (home / "system/codex").symlink_to(hidden)
    (home / "closed").chmod(0)
    try:
        assert status("codex") == "missing"
        expected = install(home, "codex", "")
        assert desktop_clients.find_client("codex") == str(expected)
    finally:
        (home / "closed").chmod(0o700)


def test_the_environment_has_no_other_sign_in_and_keeps_proxies_away() -> None:
    environment = desktop_environment(
        {
            "HOME": "/home", "OPENAI_API_KEY": "stale", "CODEX_API_KEY": "stale",
            "ANTHROPIC_API_KEY": "stale", "ANTHROPIC_BASE_URL": "stale", "CODEX_HOME": "stale",
            "CLAUDE_CONFIG_DIR": "stale", "CLAUDE_CODE_OAUTH_TOKEN": "stale",
            "HTTPS_PROXY": "http://proxy", "NO_PROXY": "example.com", "PATH": "/stale",
        },
        ["/clients"],
    )  # fmt: skip
    assert "stale" not in environment.values()
    assert environment["PATH"].startswith("/clients:/usr/bin")
    assert environment["HTTPS_PROXY"] == "http://proxy"
    assert environment["NO_PROXY"] == "example.com,127.0.0.1,localhost"


def test_codex_is_started_without_the_users_settings_or_a_shell() -> None:
    arguments = codex_exec_arguments("http://127.0.0.1:1/mcp", "keyring")
    assert arguments[0] == "exec" and arguments[-1] == "-"
    assert {"--ignore-user-config", "--ignore-rules", "--ephemeral"} <= set(arguments)
    assert arguments[arguments.index("--sandbox") + 1] == "read-only"
    settings = [arguments[i + 1] for i, name in enumerate(arguments) if name == "--config"]
    assert 'approval_policy="never"' in settings
    assert 'cli_auth_credentials_store="keyring"' in settings
    assert 'mcp_servers.codegraph.url="http://127.0.0.1:1/mcp"' in settings
    assert 'model_provider="openai"' in settings
    assert 'mcp_servers.codegraph.bearer_token_env_var="CODEGRAPH_CODEX_TOKEN"' in settings
    assert 'mcp_servers.codegraph.default_tools_approval_mode="approve"' in settings
    assert {setting.split(".")[1] for setting in settings if setting.startswith("mcp_")} == {
        "codegraph"
    }
    assert arguments[arguments.index("--web-search") + 1] == "disabled"
    assert "--no-subagents" in arguments
    disabled = {arguments[i + 1] for i, name in enumerate(arguments) if name == "--disable"}
    assert {"shell_tool", "unified_exec", "apps", "plugins"} <= disabled


def test_claude_is_started_interactively_with_only_our_server() -> None:
    arguments = claude_terminal_arguments("http://127.0.0.1:1/mcp")
    server = {
        "type": "http",
        "url": "http://127.0.0.1:1/mcp",
        "alwaysLoad": True,
        # Claude Code itself fills in the token from its environment.
        "headers": {"Authorization": "Bearer ${CODEGRAPH_CLAUDE_TOKEN}"},
    }
    assert json.loads(arguments[arguments.index("--mcp-config") + 1]) == {
        "mcpServers": {"codegraph": server}
    }
    settings = json.loads(arguments[arguments.index("--settings") + 1])
    [hook] = settings["hooks"]["UserPromptSubmit"][0]["hooks"]
    assert hook["type"] == "http" and hook["url"] == server["url"]
    assert hook["headers"]["Authorization"] == server["headers"]["Authorization"]
    assert hook["allowedEnvVars"] == ["CODEGRAPH_CLAUDE_TOKEN"]
    assert {"--restricted", "--strict-mcp-config", "--disable-slash-commands"} <= set(arguments)
    assert arguments[arguments.index("--tools") + 1] == "ToolSearch"
    # Last, because the prompt follows.
    assert arguments[-2:] == ["--permission-mode", "manual"]
    for option in ("-p", "--print", "--dangerously-skip-permissions"):
        assert option not in arguments


def test_claude_may_use_exactly_our_servers_tools_without_asking() -> None:
    arguments = claude_terminal_arguments("http://127.0.0.1:1/mcp")
    assert arguments.count("--allowedTools") == 1
    position = arguments.index("--allowedTools")
    allowed = arguments[position + 1].split(",")
    assert allowed == [
        "mcp__codegraph__get_question",
        "mcp__codegraph__search_code",
        "mcp__codegraph__read",
        "mcp__codegraph__relations",
        "mcp__codegraph__submit_answer",
    ]
    # A tool added to the server needs a decision here first.
    assert allowed == [f"mcp__codegraph__{name}" for name in TOOLS]
    # The option takes every value up to the next one, and would take the prompt too.
    assert arguments[position + 2].startswith("--")


def test_claude_without_the_approval_option_is_too_old(home: Path) -> None:
    options = [o for o in desktop_clients._NEEDED_OPTIONS["claude"][1] if o != "--allowedTools"]
    install_claude(home, json.dumps(CLAUDE_SIGN_IN), help=" ".join(options))
    assert status("claude") == "unsupported"
