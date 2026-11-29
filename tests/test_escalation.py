"""Escalation rules as an admin types them (#235)."""

from __future__ import annotations

import pytest

from aha.escalation import RulesError, format_rules, parse_rules
from aha.modcasestore import EscalationRule


def test_the_examples_parse() -> None:
    assert parse_rules("3 → timeout 1h\n5 → kick\n7 → ban 7d") == [
        EscalationRule(3, "timeout", 3600),
        EscalationRule(5, "kick", None),
        EscalationRule(7, "ban", 7 * 86400),
    ]


def test_the_arrow_may_be_typed_two_ways_and_case_and_blank_lines_do_not_matter() -> None:
    assert parse_rules("\n  2 -> TIMEOUT 30m \n\n4 =>  Ban \n") == [
        EscalationRule(2, "timeout", 1800),
        EscalationRule(4, "ban", None),
    ]


def test_no_text_means_no_rules_which_switches_escalation_off() -> None:
    assert parse_rules("") == [] and parse_rules("  \n \n") == []


def test_five_rules_are_the_most() -> None:
    five = "\n".join(f"{n} → kick" for n in range(1, 6))

    assert len(parse_rules(five)) == 5
    with pytest.raises(RulesError) as error:
        parse_rules(five + "\n6 → kick")
    assert (error.value.key, error.value.line) == ("config.esc.too_many", 0)


@pytest.mark.parametrize(
    ("text", "key", "line"),
    [
        ("three → kick", "config.esc.bad_line", 1),
        ("3 kick", "config.esc.bad_line", 1),
        ("0 → kick", "config.esc.bad_line", 1),
        ("100 → kick", "config.esc.bad_line", 1),
        ("3 → ", "config.esc.bad_line", 1),
        ("1 → kick\nnonsense", "config.esc.bad_line", 2),
        ("3 → mute 1h", "config.esc.bad_action", 1),
        ("3 → warn", "config.esc.bad_action", 1),
        ("3 → kick\n3 → ban", "config.esc.not_increasing", 2),
        ("5 → kick\n3 → ban", "config.esc.not_increasing", 2),
        ("3 → kick 1h", "config.esc.kick_length", 1),
        ("3 → timeout", "config.esc.timeout_length", 1),
        ("3 → timeout soon", "config.esc.bad_length", 1),
        ("3 → timeout 30s", "config.esc.bad_length", 1),
        ("3 → timeout 29d", "config.esc.bad_length", 1),
        ("3 → ban 30s", "config.esc.bad_length", 1),
        ("3 → ban 366d", "config.esc.bad_length", 1),
        ("3 → ban forever", "config.esc.bad_length", 1),
    ],
)
def test_every_mistake_names_the_line_and_what_is_wrong(text: str, key: str, line: int) -> None:
    with pytest.raises(RulesError) as error:
        parse_rules(text)

    assert (error.value.key, error.value.line) == (key, line)


def test_the_limits_of_a_length_are_inclusive() -> None:
    assert parse_rules("1 → timeout 1m") == [EscalationRule(1, "timeout", 60)]
    assert parse_rules("1 → timeout 28d") == [EscalationRule(1, "timeout", 28 * 86400)]
    assert parse_rules("1 → ban 1m") == [EscalationRule(1, "ban", 60)]
    assert parse_rules("1 → ban 365d") == [EscalationRule(1, "ban", 365 * 86400)]
    assert parse_rules("99 → kick") == [EscalationRule(99, "kick", None)]
    assert parse_rules("1 → kick") == [EscalationRule(1, "kick", None)]


def test_rules_read_back_as_the_text_that_parses_to_them() -> None:
    rules = [
        EscalationRule(3, "timeout", 5400),
        EscalationRule(5, "kick", None),
        EscalationRule(7, "ban", 7 * 86400),
        EscalationRule(9, "ban", None),
    ]

    text = format_rules(rules)

    assert text == "3 → timeout 1h 30m\n5 → kick\n7 → ban 7d\n9 → ban"
    assert parse_rules(text) == rules
    assert format_rules([]) == ""


def test_an_error_carries_its_key_as_its_message_and_defaults_to_no_line() -> None:
    error = RulesError("config.esc.too_many")

    assert str(error) == "config.esc.too_many" and error.key == "config.esc.too_many"
    assert error.line == 0
