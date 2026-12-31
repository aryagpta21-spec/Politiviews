"""Social media and press-release sources: only the person's own words, with links to the original."""
import datetime as dt

from politiviews import press, social


def test_clean_html_drops_tags_and_links():
    assert social.clean_html("<p>We will END the cartels!</p><p>Read more https://x.co/abc</p>") == "We will END the cartels!\nRead more"


def test_truth_skips_reposts_replies_and_old_posts(monkeypatch, tmp_path):
    feed = [
        {"id": "300", "created_at": "2026-12-20T10:00:00Z", "content": "<p>We will make the tax cuts permanent for every working family in America.</p>",
         "url": "https://truthsocial.com/@realDonaldTrump/300"},
        {"id": "299", "created_at": "2026-12-19T10:00:00Z", "content": "<p>repost</p>", "reblog": {"id": "1"}},
        {"id": "298", "created_at": "2026-12-18T10:00:00Z", "content": "<p>reply</p>", "in_reply_to_id": "5"},
        {"id": "200", "created_at": "2020-01-01T10:00:00Z", "content": "<p>Too old to keep in this run.</p>"},
    ]
    calls = []
    monkeypatch.setattr(social, "_get", lambda url, as_json=True: calls.append(url) or (feed if len(calls) == 1 else []))
    posts = social.truth_posts("1", "realDonaldTrump", "2025-01-01", tmp_path, log=lambda *a: None)
    assert [p["url"] for p in posts] == ["https://truthsocial.com/@realDonaldTrump/300"]


def test_bluesky_needs_verification_or_official_domain():
    assert social.bsky_trusted({"handle": "aoc.bsky.social", "verification": {"verifiedStatus": "valid"}})
    assert social.bsky_trusted({"handle": "booker.senate.gov"})
    assert not social.bsky_trusted({"handle": "aoc-fan.bsky.social"})


def test_to_docs_labels_the_platform_and_skips_dates_without_a_role():
    posts = [{"url": "u1", "date": "2026-03-01", "text": "Congress must pass the bill to lower drug prices for seniors now."},
             {"url": "u2", "date": "2010-03-01", "text": "Before any office this person held, so there is no role line."}]
    role = lambda d: "As President, Trump" if d >= dt.date(2025, 1, 20) else None
    docs = social.to_docs(posts, "Truth Social", "@realDonaldTrump", role, "Trump")
    assert len(docs) == 1 and docs[0]["ctx"].startswith("As President, Trump wrote this in a post on Truth Social")


def test_press_keeps_only_attributed_words():
    paras = ["WASHINGTON — The House passed the bill today.",
             "“This bill lowers costs for working families,” said Leader Jeffries.",
             "“It is a disaster,” said Rep. Smith."]
    words = press.own_words(paras, ["Jeffries", "Leader Jeffries"])
    assert words == ["This bill lowers costs for working families"]
