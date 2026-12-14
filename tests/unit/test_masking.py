"""Tests for masking secret values."""

from marten.masking import MASK, Masker, build_masker, escape_braces


def test_every_occurrence_is_masked() -> None:
    masker = Masker(["hunter22"])
    assert masker.mask("pw=hunter22, again hunter22") == f"pw={MASK}, again {MASK}"


def test_text_without_secrets_is_unchanged() -> None:
    assert Masker(["hunter22"]).mask("nothing here") == "nothing here"
    assert Masker().mask("hunter22") == "hunter22"


def test_longer_secret_wins_over_its_prefix() -> None:
    masker = Masker(["token", "token-with-suffix"])
    assert masker.mask("x token-with-suffix y") == f"x {MASK} y"


def test_overlapping_secrets_are_masked_as_one_span() -> None:
    masker = Masker(["abcdef", "defghi"])
    assert masker.mask("[abcdefghi]") == f"[{MASK}]"


def test_adjacent_occurrences_merge() -> None:
    assert Masker(["abcd"]).mask("abcdabcd!") == f"{MASK}!"


def test_multi_line_secrets_are_masked_whole_and_per_line() -> None:
    key = "-----BEGIN KEY-----\nAAAABBBB\n-----END KEY-----"
    masker = Masker([key])
    assert masker.mask(f"key: {key}") == f"key: {MASK}"
    assert masker.mask("line AAAABBBB") == f"line {MASK}"


def test_short_values_are_not_masked_and_reported_by_name() -> None:
    masker, too_short = build_masker({"PIN": "123", "TOKEN": "s3cret", "EMPTY": ""})
    assert too_short == ["PIN"]
    assert masker.mask("123 s3cret") == f"123 {MASK}"


def test_masker_truthiness() -> None:
    assert not Masker()
    assert not Masker(["abc"])
    assert Masker(["abcd"])


def test_secrets_with_braces_are_masked_in_escaped_templates() -> None:
    masker = Masker(["s3cr{et}KEY"])
    assert masker.mask("raw s3cr{et}KEY") == f"raw {MASK}"
    assert masker.mask(f"template {escape_braces('s3cr{et}KEY')}") == f"template {MASK}"
