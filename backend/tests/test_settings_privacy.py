"""Settings must not reveal credentials, and tests must not load real ones."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app import config
from app.config import Settings


DUMMY_VALUES = {
    "GITHUB_WEBHOOK_SECRET": "dummy-webhook-secret",
    "GITHUB_TOKEN": "dummy-github-token",
    "NEO4J_URI": "bolt://dummy-host:7687",
    "NEO4J_USER": "dummy-user",
    "NEO4J_PASSWORD": "dummy-password",
    "ANTHROPIC_API_KEY": "dummy-anthropic-key",
    "OPENAI_API_KEY": "dummy-openai-key",
}


def _assert_private(text: str) -> None:
    assert [name for name, value in DUMMY_VALUES.items() if value in text] == []


def test_printing_settings_omits_sensitive_values() -> None:
    dummy = Settings(**DUMMY_VALUES)

    assert {name: getattr(dummy, name) for name in DUMMY_VALUES} == DUMMY_VALUES
    for text in (repr(dummy), str(dummy), f"{dummy}"):
        assert "ENABLE_PAID_API" in text
        _assert_private(text)


def test_failed_monkeypatch_omits_sensitive_values(monkeypatch: pytest.MonkeyPatch) -> None:
    dummy = Settings(**DUMMY_VALUES)

    with pytest.raises(AttributeError, match="MISSING_SETTING") as error:
        monkeypatch.setattr(dummy, "MISSING_SETTING", True)

    _assert_private(str(error.value))
    _assert_private(str(error.getrepr(style="long", showlocals=True)))


@pytest.mark.parametrize("name", DUMMY_VALUES)
def test_validation_error_omits_the_rejected_input(name: str) -> None:
    with pytest.raises(ValidationError, match=name) as error:
        Settings(**{name: [DUMMY_VALUES[name]]})

    assert "input_value" not in str(error.value)
    _assert_private(str(error.value))
    _assert_private(repr(error.value))


def test_tests_configure_no_env_file() -> None:
    assert Settings.model_config["env_file"] is None


@pytest.mark.parametrize("value", ["16000", "24000", "32000"])
def test_source_token_limit_from_environment(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("SOURCE_TOKEN_LIMIT", value)
    assert Settings().SOURCE_TOKEN_LIMIT == int(value)


@pytest.mark.parametrize("value", ["15999", "32001", "unlimited"])
def test_invalid_source_token_limit(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("SOURCE_TOKEN_LIMIT", value)
    with pytest.raises(ValidationError, match="SOURCE_TOKEN_LIMIT"):
        Settings()


@pytest.mark.parametrize(
    ("environment", "expected"),
    [({}, "dummy-password"), ({"SETTINGS_ENV_FILE": ""}, "")],
    ids=["application", "tests"],
)
def test_env_file_is_read_unless_disabled(
    tmp_path: Path, environment: dict[str, str], expected: str
) -> None:
    """Load a copy of the module that sits beside a dummy ``.env``."""

    (tmp_path / "app").mkdir()
    shutil.copy(config.__file__, tmp_path / "app" / "config.py")
    (tmp_path / ".env").write_text("NEO4J_PASSWORD=dummy-password\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-c", "from app.config import settings; print(settings.NEO4J_PASSWORD)"],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], **environment},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected
