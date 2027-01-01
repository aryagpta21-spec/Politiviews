# Collecting "Said" quotes

One command collects quotes for everyone on every topic:

    cd pipeline
    python -m politiviews.said                 # everyone, saves to the database
    python -m politiviews.said --people r,d    # just some people
    python -m politiviews.said --no-ai         # rules only, no AI cost

On AWS it runs by itself every Monday at 09:41 UTC (the weekly Fargate job), or any time from **Actions → Run a job**
(`weekly`, optionally for some people). Changes to this code reach the job once merged: it downloads `main` when it starts.

## How it works
1. **List** documents where each person speaks: presidential documents (GovInfo), the American Presidency
   Project, and the Congressional Record (floor speeches, found by each member's Bioguide ID).
2. **Fetch** only documents not seen before. Downloads are cached in `data/said_cache/`, which the AWS job saves to
   its S3 cache bucket between runs, so later runs only download what's new.
3. **Mine**: `quote_miner.py` takes short passages spoken by that person (never by reporters or other speakers),
   sorts them into the 25 topics with the keyword rules in `topics.py`, ranks them (clear positions, specifics),
   and drops greetings, tributes, near-duplicates and lines about opponents. Every quote is an exact excerpt.
4. **Review (optional AI)**: with `ANTHROPIC_API_KEY` set, Claude Haiku reads the top 30 candidates per person and
   topic and keeps up to 10 that show the person's own position, within `PV_MONTHLY_BUDGET`. About 200 small
   calls for 8 people; spending is logged in `ai_spend` as `said_review`. Without a key, the rule ranking is used.
5. **Save** as `said` entries in the database; the read API serves them to the site, and the job refreshes its cache.

## Sources, and which are general
Most readers are **general**: they read a kind of website or publication, so a new person needs only a line of settings.
- **General, nothing to set:** Sunday-show transcripts (`transcripts.sunday_shows`: CBS "Face the Nation" and NBC
  "Meet the Press", the networks' own full transcripts). Everyone in `TV_NAMES` is matched by the speaker labels; a person
  counts only as a guest (at least 3 labelled turns), never from a short clip.
- **General, one setting per person:** the Congressional Record (`crec`: Bioguide ID); office websites by platform
  (`press`: WordPress with its post types, the House member platform `house_evo`, the Senate member platform `senate_rs`);
  Truth Social and Bluesky accounts.
- **For one office:** the President (`dcpd`, GovInfo's presidential documents), the Presidency Project (`app`), and the
  Secretary of State (`state`: the State Department's transcripts of interviews and remarks, and the Secretary's statements).

## Adding a person
Add one line to `SAID_SOURCES` in `said.py` with their sources and roles (for the context line), and their full name
to `TV_NAMES`, e.g.

    "newid": {"name": "Smith", "crec": "S000123",
              "press": [("senate_rs", "https://www.smith.senate.gov", ["Smith", "Jane Smith"],
                         "Office of Sen. Jane Smith (smith.senate.gov)", "her office", {"section": "/news/press"})],
              "roles": [("2025-01-03", None, "As a senator, Smith")]},

## Known gaps
- Videos aren't a source unless the network or office publishes a full written transcript: automatic captions make
  mistakes, and every quote must be exact text we can link to.
- CNN's transcripts are marked as rush transcripts that may change, so they aren't used. ABC's "This Week" isn't a
  source yet.
- Harris has no current office website; her words after January 2025 come only from TV transcripts.
- First run downloads a lot (each Congressional Record day index is about 3 MB). Later runs only fetch new days.

## Social media posts and press releases
- **Truth Social** (`"truth": (account id, handle)` in `SAID_SOURCES`): the public post feed, no key needed. If Truth Social
  refuses the AWS job, it reads the trumpstruth.org archive, which links each post to the original.
- **Bluesky** (`"bluesky": [handle]`): the public API, no key needed. An account is used only if Bluesky marks it verified or
  its handle is an official .gov domain.
- **Press releases and transcripts** (`"press": [...]`): office websites on WordPress (speaker.gov, jeffries.house.gov,
  thune.senate.gov), the House member platform or the Senate member platform (booker.senate.gov, schumer.senate.gov). Only
  words the release attributes to the person count.
- Only the person's own original posts count (no reposts or replies). Each quote is an exact excerpt of the post and links to it.
- `PV_SOCIAL_FROM` sets the oldest post to collect (default: two years back). Posts are cached in `data/said_cache/social/`.
- X (Twitter) needs paid API credits (pay per post read), so it isn't a source yet; Facebook and Instagram only allow
  approved research institutions, inside Meta's own environment.
