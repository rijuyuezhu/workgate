"""Tests for G10 hosted_chat_enabled default True and explicit opt-out."""

from workgate_core.config.settings import Settings


def test_hosted_chat_enabled_defaults_true_with_explicit_opt_out() -> None:
    assert Settings().hosted_chat_enabled is True
    assert Settings(hosted_chat_enabled=False).hosted_chat_enabled is False
