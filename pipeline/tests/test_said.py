"""Checks for the Said collector: quotes are exact, topics are sensible, speakers are kept apart."""
from politiviews import quote_miner as M
from politiviews import said


def test_quotes_are_exact_excerpts():
    para = ("Thank you all for coming. (Applause.) Congress must pass a law that restores the protections of Roe "
            "v. Wade, and when it does, I will sign it. We will not go back.")
    docs = [{"url": "u", "title": "t", "date": None, "ds": "May 1, 2024", "where": "t", "src": "s", "ctx": "c",
             "paras": [para]}]
    res = M.mine(docs, per_topic=5)
    clean = M.sentences(para)[1]
    assert res["abortion"]
    for items in res.values():
        for x in items:
            assert x["q"] in clean


def test_topic_rules():
    assert "veterans" in M.topics_of("We will fix the VA so veterans get care on time.")
    assert "immigration" not in M.topics_of("The ice on the roads made driving dangerous for everyone today.")
    assert "abortion" not in M.topics_of("Representative Phil Roe joined us today to talk about the economy and jobs.")


def test_mr_president_not_split():
    assert M.SENT.split("Mr. President, the tariffs are a tax. We will end them.")[0].startswith("Mr. President")


def test_crec_paragraphs_only_the_member():
    raw = ("<pre>  Mr. THUNE. Mr. President, we will make the child tax credit permanent for working families.\n\n"
           "  Mr. SCHUMER. Mr. President, I disagree with my colleague entirely about this tax bill today.\n\n"
           "  The PRESIDING OFFICER. The Senator from South Dakota.\n</pre>")
    got = said.crec_paras(raw, "Mr. THUNE")
    assert len(got) == 1 and "child tax credit" in got[0]


def test_review_keeps_only_valid_numbers(monkeypatch):
    monkeypatch.setattr(said, "ask", lambda key, prompt: ("[4, 0, 99]", 0.001))
    cands = [{"q": f"q{i}", "d": {"ds": "May 1, 2024"}} for i in range(5)]
    picks, usd = said.review("Harris", "abortion", cands, 3, "key")
    assert picks == [4, 0] and usd == 0.001
