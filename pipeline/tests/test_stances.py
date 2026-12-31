"""Checks for the position-grouping step (no database, no network).

  cd pipeline && python -m pytest tests/test_stances.py -q
"""
from politiviews import stances as S

PEOPLE = {
    "a": {"name": "Person A", "said": [{"id": 11, "text": "Tax cuts should go to working families, not billionaires.",
                                        "date_text": "May 1, 2025", "context": ""}],
          "did": [{"id": 12, "kind": "Vote", "text": "Voted against the tax bill.", "date_text": "July 3, 2025"}]},
    "b": {"name": "Person B", "said": [{"id": 21, "text": "No more tax breaks for the wealthy.", "date_text": "", "context": None}],
          "did": []},
    "c": {"name": "Person C", "said": [{"id": 31, "text": "Make the 2017 tax cuts permanent.", "date_text": "", "context": ""}],
          "did": []},
}
SUBS = ["Taxes", "Jobs and wages"]


def refs():
    return S.make_refs(PEOPLE)[0]


def test_refs_map_to_entry_ids():
    r, text = S.make_refs(PEOPLE)
    assert r["a:S0"] == ("a", 11) and r["a:D0"] == ("a", 12) and r["c:S0"] == ("c", 31)
    assert "[a:S0]" in text and "Person B (person id: b)" in text


def test_good_group_is_kept_with_entry_ids():
    g = [{"label": "Target tax cuts to the middle class", "description": "Says tax cuts should not favor the wealthy.",
          "subtopic": "Taxes", "members": [{"person": "a", "refs": ["a:S0", "a:D0"]}, {"person": "b", "refs": ["[b:S0]"]}]}]
    kept, rejected = S.validate(g, refs(), SUBS)
    assert kept[0]["members"] == {"a": [11, 12], "b": [21]} and kept[0]["subtopic"] == "Taxes" and not rejected


def test_someone_elses_reference_is_not_accepted():
    g = [{"label": "Target tax cuts to the middle class", "subtopic": "Taxes",
          "members": [{"person": "a", "refs": ["a:S0"]}, {"person": "c", "refs": ["b:S0"]}]}]   # c cites b's quote
    kept, rejected = S.validate(g, refs(), SUBS)
    assert kept == [] and any("not theirs" in why for _, why in rejected)


def test_made_up_reference_and_single_person_group_dropped():
    g = [{"label": "Make the 2017 tax cuts permanent", "members": [{"person": "c", "refs": ["c:S0", "c:S9"]}]}]
    kept, rejected = S.validate(g, refs(), SUBS)
    assert kept == [] and any("only 1 person" in why for _, why in rejected)


def test_party_and_loaded_labels_rejected():
    m = [{"person": "a", "refs": ["a:S0"]}, {"person": "b", "refs": ["b:S0"]}]
    for bad in ("Democrats oppose tax cuts", "Reject radical tax cuts", "x" * 80):
        kept, rejected = S.validate([{"label": bad, "members": m}], refs(), SUBS)
        assert kept == [], bad


def test_unknown_subtopic_becomes_none_and_sorting_by_size():
    small = {"label": "Group two", "subtopic": "Made up", "members": [{"person": "a", "refs": ["a:S0"]}, {"person": "b", "refs": ["b:S0"]}]}
    big = {"label": "Group one", "members": [{"person": p, "refs": [p + ":S0"]} for p in "abc"]}
    kept, _ = S.validate([small, big], refs(), SUBS)
    assert [g["label"] for g in kept] == ["Group one", "Group two"] and kept[1]["subtopic"] is None


def test_parse_reply_tolerates_text_around_json():
    assert S.parse_reply('Here you go:\n{"groups": [{"label": "X"}]}\nThanks') == [{"label": "X"}]
    assert S.parse_reply("not json") == []


def test_hash_changes_when_entries_change():
    _, t1 = S.make_refs(PEOPLE)
    _, t2 = S.make_refs({**PEOPLE, "b": {**PEOPLE["b"], "said": []}})
    assert S.input_hash(t1) != S.input_hash(t2)


def test_only_the_clearest_quotes_are_sent():
    from politiviews import stances
    rows = [{"id": i, "text": "Thank you all so much for being here today, it is great to see you.", "where": ""} for i in range(10)]
    rows.insert(3, {"id": 99, "text": "We must pass a law to cut prescription drug prices for every senior in America this year.",
                    "where": "Remarks at a hearing"})
    top = stances.top_quotes(rows)
    assert len(top) == stances.SAID_PER_PERSON
    assert top[0]["id"] == 99
