"""Fixed broad positions: written once, checked for neutrality and broadness, new entries sorted into them."""
import json

from politiviews import positions as P


def test_position_titles_must_be_broad_and_neutral():
    assert P.check_position("Increase border enforcement") is None
    assert P.check_position("Expand legal immigration") is None
    assert P.check_position("Support the Republican border plan")              # party word
    assert P.check_position("Pass the Secure Border Act")                      # a specific bill
    assert P.check_position("Oppose the 2025 reconciliation spending cuts")    # a year
    assert P.check_position("Increase enforcement at every port of entry along the southern border")   # too long


def test_parse_positions_keeps_good_ones_and_drops_the_rest():
    reply = "Here you go: " + json.dumps({"positions": [
        {"title": "Increase border enforcement", "description": "More agents and barriers at the border."},
        {"title": "Expand legal immigration.", "description": "More visas and faster processing."},
        {"title": "Increase border enforcement", "description": "duplicate"},
        {"title": "Stop the radical open-border agenda", "description": "loaded"},
        {"title": "Create a path to citizenship", "description": "Liberals want this."},   # party word in description
    ]})
    kept, rejected = P.parse_positions(reply)
    assert [k["title"] for k in kept] == ["Increase border enforcement", "Expand legal immigration",
                                         "Create a path to citizenship"]
    assert kept[2]["description"] == ""                                        # description dropped, position kept
    assert {why for _, why in rejected} == {"duplicate", "label uses a loaded word"}


def test_the_sample_has_no_names():
    people = {"aoc": {"name": "Alexandria Ocasio-Cortez", "said": [{"text": "We need to expand access to care now."}],
                      "did": [{"kind": "Bill", "text": "Medicare for All Act"}]},
              "r": {"name": "Donald Trump", "said": [{"text": "We will secure the border like never before."}], "did": []},
              "d": {"name": "Kamala Harris", "said": [{"text": "Donald Trump's plan would raise prices on families."}], "did": []}}
    text = P.sample_text(people)
    assert "Ocasio" not in text and "Trump" not in text and "aoc" not in text and "Harris" not in text
    assert "[a politician] plan would raise prices" in text
    assert "expand access to care" in text and "Medicare for All Act" in text


def test_parse_sort_keeps_only_valid_numbers():
    got = P.parse_sort('{"1": [2], "2": [], "3": [1, 9, "x", 2], "7": [1], "z": [1]}', n_items=3, n_positions=4)
    assert got == {1: [2], 2: [], 3: [1, 2]}
    assert P.parse_sort("sorry, I can't", 3, 4) is None


def test_prices_follow_the_model():
    usage = {"input_tokens": 1_000_000, "output_tokens": 0}
    assert P.price("claude-haiku-5-5", usage) == 1.0
    assert P.price("claude-sonnet-5-5", usage) == 3.0


def test_subtopic_kept_only_when_listed():
    text = json.dumps({"positions": [{"title": "Lower prescription drug prices", "description": "Cut what patients pay.", "subtopic": "Prescription drug prices"},
                                     {"title": "Expand public health coverage", "description": "More people covered.", "subtopic": "Made up"}]})
    kept, _ = P.parse_positions(text, ["Prescription drug prices", "Insurance coverage"])
    assert [k["subtopic"] for k in kept] == ["Prescription drug prices", None]


def test_sort_reply_cut_off_or_wrapped():
    cut = 'Here you go:\n```json\n{"1": [2], "2": [], "3": [1, 4], "4": [3'
    assert P.parse_sort(cut, 5, 4) == {1: [2], 2: [], 3: [1, 4]}
    assert P.parse_sort("I can't do that.", 5, 4) is None


def test_sorting_turns_thinking_off_where_allowed():
    assert P.request_body("claude-haiku-5-5", "x", 100, think=False)["thinking"] == {"type": "disabled"}
    assert "thinking" not in P.request_body("claude-sonnet-5-5", "x", 100, think=False)
    assert "thinking" not in P.request_body("claude-haiku-5-5", "x", 100)
