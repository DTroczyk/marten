"""Tests for the ``secrets.env`` parser and provider."""

import logging
from pathlib import Path

import pytest

from marten.runner.errors import RunStartError
from marten.runner.secrets import MissingSecretsError, SecretsEnvProvider, parse_secrets

VALUE = "s3cr3t-value"


def test_parser_reads_keys_values_and_ignores_comments_and_blank_lines() -> None:
    text = (
        "# comment\n"
        "\n"
        "PLAIN=abc\n"
        "  SPACED  =  padded value  \n"
        'DOUBLE="quoted # not a comment"\n'
        "SINGLE='it''s'\n"
        "EMPTY=\n"
        "EQUALS=a=b=c\n"
        "NOINTERP=$HOME\n"
        "MISMATCH=\"open'\n"
        "PLAIN=last wins\r\n"
    )
    assert parse_secrets(text) == {
        "PLAIN": "last wins",
        "SPACED": "padded value",
        "DOUBLE": "quoted # not a comment",
        "SINGLE": "it''s",
        "EMPTY": "",
        "EQUALS": "a=b=c",
        "NOINTERP": "$HOME",
        "MISMATCH": "\"open'",
    }


def test_malformed_lines_are_skipped_without_logging_their_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    text = f"no separator {VALUE}\nlower={VALUE}\n9START={VALUE}\nGOOD=1\n"
    with caplog.at_level(logging.WARNING):
        assert parse_secrets(text, source="test.env") == {"GOOD": "1"}
    messages = [record.getMessage() for record in caplog.records]
    assert messages == [
        "test.env: line 1 is not KEY=VALUE and is ignored",
        "test.env: line 2 is not KEY=VALUE and is ignored",
        "test.env: line 3 is not KEY=VALUE and is ignored",
    ]
    assert VALUE not in caplog.text


async def test_provider_returns_only_requested_secrets(tmp_path: Path) -> None:
    path = tmp_path / "secrets.env"
    path.write_text(f"TOKEN={VALUE}\nOTHER=x\n")
    provider = SecretsEnvProvider(path)
    assert await provider.get(["TOKEN"]) == {"TOKEN": VALUE}
    assert await provider.get([]) == {}


async def test_missing_secret_is_named_without_values(tmp_path: Path) -> None:
    path = tmp_path / "secrets.env"
    path.write_text(f"TOKEN={VALUE}\n")
    with pytest.raises(MissingSecretsError) as info:
        await SecretsEnvProvider(path).get(["TOKEN", "B_KEY", "A_KEY"])
    assert info.value.names == ("A_KEY", "B_KEY")
    assert str(info.value) == "secret(s) not found: A_KEY, B_KEY"
    assert VALUE not in str(info.value)


async def test_missing_file_means_no_secrets(tmp_path: Path) -> None:
    provider = SecretsEnvProvider(tmp_path / "absent.env")
    assert await provider.get([]) == {}
    with pytest.raises(MissingSecretsError, match="TOKEN"):
        await provider.get(["TOKEN"])


async def test_unreadable_or_undecodable_file_is_a_start_error(tmp_path: Path) -> None:
    folder = tmp_path / "dir.env"
    folder.mkdir()
    with pytest.raises(RunStartError, match="cannot read"):
        await SecretsEnvProvider(folder).get(["TOKEN"])

    binary = tmp_path / "binary.env"
    binary.write_bytes(b"TOKEN=\xff\xfe\n")
    with pytest.raises(RunStartError, match="not valid UTF-8") as info:
        await SecretsEnvProvider(binary).get(["TOKEN"])
    assert "0xff" not in str(info.value)
