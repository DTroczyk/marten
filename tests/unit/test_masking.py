"""Tests for masking secret values."""

from marten.masking import MASK, Masker, SecretsInUse, escape_braces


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


def test_short_values_are_not_masked() -> None:
    masker = Masker(["123", "s3cret", ""])
    assert masker.mask("123 s3cret") == f"123 {MASK}"


def test_masker_truthiness() -> None:
    assert not Masker()
    assert not Masker(["abc"])
    assert Masker(["abcd"])


def test_secrets_with_braces_are_masked_in_escaped_templates() -> None:
    masker = Masker(["s3cr{et}KEY"])
    assert masker.mask("raw s3cr{et}KEY") == f"raw {MASK}"
    assert masker.mask(f"template {escape_braces('s3cr{et}KEY')}") == f"template {MASK}"


def test_secrets_in_use_mask_fixed_and_held_values_until_released() -> None:
    in_use = SecretsInUse(["fixed-value"])
    assert in_use.masker().mask("fixed-value held-value") == f"{MASK} held-value"
    hold = in_use.hold(["held-value", "abc"])
    assert in_use.masker().mask("fixed-value held-value abc") == f"{MASK} {MASK} abc"
    hold.release()
    hold.release()  # a second release does nothing
    assert in_use.masker().mask("fixed-value held-value") == f"{MASK} held-value"


def test_a_value_held_twice_stays_until_both_are_released() -> None:
    in_use = SecretsInUse()
    assert not in_use.masker()
    first, second = in_use.hold(["shared-value"]), in_use.hold(["shared-value"])
    first.release()
    assert in_use.masker().mask("shared-value") == MASK
    second.release()
    assert not in_use.masker()
