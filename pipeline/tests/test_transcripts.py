import datetime as dt

from politiviews import press as P
from politiviews import transcripts as T

CBS = ["On this broadcast:", "MARGARET BRENNAN: Welcome. Senator, thanks for joining.",
       "SENATOR JOHN THUNE: Good to be with you, Margaret.", "MARGARET BRENNAN: What about the budget?",
       "SENATOR JOHN THUNE: We are going to pass it in January.", "And we will keep the government open.",
       "KIRSTEN JOHNSON: Cases are rising.", "MARGARET BRENNAN: And the nominee?", "THUNE: We'll vote next week.",
       "(COMMERCIAL BREAK)"]


def test_guest_turns_full_name_then_last_name():
    words = T.own_turns(CBS, ["John Thune"])
    assert words == ["Good to be with you, Margaret.", "We are going to pass it in January.",
                     "And we will keep the government open.", "We'll vote next week."]


def test_other_people_with_the_same_last_name_never_match():
    paras = ["SPEAKER MIKE JOHNSON: One.", "SPEAKER JOHNSON: Two.", "JOHNSON: Three.", "KIRSTEN JOHNSON: Not him."]
    assert T.own_turns(paras, ["Mike Johnson"]) == ["One.", "Two.", "Three."]
    assert T.own_turns(["KIRSTEN JOHNSON: a", "KIRSTEN JOHNSON: b", "KIRSTEN JOHNSON: c"], ["Mike Johnson"]) == []


def test_a_short_clip_is_not_a_guest_appearance():
    paras = ["KRISTEN WELKER:", "Let's listen.", "VICE PRESIDENT JD VANCE: We will win.", "KRISTEN WELKER: Senator?"]
    assert T.own_turns(paras, ["JD Vance", "J.D. Vance"]) == []


def test_nbc_label_on_its_own_line():
    paras = ["KRISTEN WELKER:", "Senator, welcome.", "SEN. CORY BOOKER:", "Thanks for having me.", "It matters.",
             "KRISTEN WELKER:", "Why?", "SEN. BOOKER:", "Because people are hurting."]
    assert T.own_turns(paras, ["Cory Booker"]) == ["Thanks for having me.", "It matters.", "Because people are hurting."]


def test_hyphenated_last_name():
    paras = ["REP. ALEXANDRIA OCASIO-CORTEZ: One.", "OCASIO-CORTEZ: Two.", "REP. OCASIO-CORTEZ: Three."]
    assert T.own_turns(paras, ["Alexandria Ocasio-Cortez"]) == ["One.", "Two.", "Three."]


STATE = """<html><body><main><h1>Secretary of State Marco Rubio With Bret Baier of Fox News</h1>
<p>Interview</p><p>Marco Rubio, Secretary of State</p><p>Washington, D.C.</p><p>July 28, 2026</p>
<p>QUESTION:  Secretary, great to have you.</p><p>SECRETARY RUBIO:  Glad to be back.</p>
<p>QUESTION:  Cuba?</p><p>SECRETARY RUBIO:  Cuba is a threat to the region.</p><p>It spies on us.</p></main></body></html>"""

STATEMENT = """<html><body><main><h1>On the Ceasefire</h1><p>Press Statement</p><p>Marco Rubio, Secretary of State</p>
<p>December 23, 2026</p><p>The United States welcomes the ceasefire and calls on all parties to keep it.</p>
<p>Tags</p></main></body></html>"""


def test_state_interview_and_statement():
    x = T.state_doc(STATE, "u", ["Marco Rubio"], "Rubio")
    assert x["date"] == dt.date(2026, 7, 28) and x["kind"] == "Interview"
    assert x["paras"] == ["Glad to be back.", "Cuba is a threat to the region.", "It spies on us."]
    y = T.state_doc(STATEMENT, "u", ["Marco Rubio"], "Rubio")
    assert y["paras"] == ["The United States welcomes the ceasefire and calls on all parties to keep it."]
    assert T.state_doc(STATEMENT.replace("Marco Rubio, Secretary of State", "Tammy Bruce, Department Spokesperson"),
                       "u", ["Marco Rubio"], "Rubio") is None


def test_state_url_filter():
    ok = "/releases/office-of-the-spokesman/2026/07/secretary-of-state-marco-rubio-with-bret-baier-of-fox-news/"
    call = "/releases/office-of-the-spokesman/2026/07/secretary-rubios-call-with-canadian-minister-anand/"
    assert T.STATE_URL.search(ok) and not T.STATE_URL.search(call)


def test_sundays():
    got = list(T.sundays(dt.date(2026, 12, 1), dt.date(2026, 12, 31)))
    assert got == [dt.date(2026, 12, 27), dt.date(2026, 12, 20), dt.date(2026, 12, 13), dt.date(2026, 12, 6)]


SENATE_LIST = """<div class="ArticleBlock"><div class="ArticleBlock__titleContainer"><div><p class="Heading">December 23, 2026</p></div>
<a href="https://www.schumer.senate.gov/newsroom/press-releases/schumer-statement-x"><h3>SCHUMER STATEMENT</h3></a></div></div>
<div class="ArticleBlock__title"><div><p class="ArticleBlock__date">February 06, 2023</p></div><h3 class="ArticleTitle">
<a href="/newsroom/press-releases/older-one">Older</a></h3></div>"""

SENATE_PAGE = """<html><head><meta name="date" content="2026-12-23"></head><body><div class="ArticleHeader">
<h1 class="ArticleTitle">Schumer Statement On Funding</h1><div class="ArticleHeader__date">December 23, 2026</div></div>
<div class="ArticleBody"><div class="RawHTML"><p>WASHINGTON — Senator Chuck Schumer released the following statement:</p>
<p>“We will fight to keep this funding for every family in New York.”</p></div></div></body></html>"""


def test_senate_platform_list_and_page():
    items = P.senate_rs_list(SENATE_LIST, "https://www.schumer.senate.gov", "/newsroom/press-releases")
    assert items == [("https://www.schumer.senate.gov/newsroom/press-releases/schumer-statement-x", dt.date(2026, 12, 23)),
                     ("https://www.schumer.senate.gov/newsroom/press-releases/older-one", dt.date(2023, 2, 6))]
    x = P.senate_rs_page(SENATE_PAGE, "u", ["Schumer", "Chuck Schumer"])
    assert x["date"] == "2026-12-23" and x["title"] == "Schumer Statement On Funding"
    assert x["paras"] == ["“We will fight to keep this funding for every family in New York.”"]
