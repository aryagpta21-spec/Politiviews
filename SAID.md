# Collecting "Said" quotes

One command collects quotes for everyone on every topic:

    cd pipeline
    python -m politiviews.said                 # everyone, saves to the database
    python -m politiviews.said --people r,d    # just some people
    python -m politiviews.said --no-ai         # rules only, no AI cost

On AWS it runs by itself every Monday at 09:41 UTC (the weekly Fargate job), or any time with
`infra/run-job.sh weekly` in CloudShell. Changes to this code reach the job once merged: it downloads `main` when it starts.

## How it works
1. **List** documents where each person speaks: presidential documents (GovInfo), the American Presidency
   Project, and the Congressional Record (floor speeches, found by each member's Bioguide ID).
2. **Fetch** only documents not seen before. Downloads are cached in `data/said_cache/`, so later runs are fast.
3. **Mine**: `quote_miner.py` takes short passages spoken by that person (never by reporters or other speakers),
   sorts them into the 25 topics with the keyword rules in `topics.py`, ranks them (clear positions, specifics),
   and drops greetings, tributes, near-duplicates and lines about opponents. Every quote is an exact excerpt.
4. **Review (optional AI)**: with `ANTHROPIC_API_KEY` set, Claude Haiku reads the top 30 candidates per person and
   topic and keeps up to 10 that show the person's own position, within `PV_MONTHLY_BUDGET`. About 200 small
   calls for 8 people; spending is logged in `ai_spend` as `said_review`. Without a key, the rule ranking is used.
5. **Save** as `said` entries in the database; the read API serves them to the site, and the job refreshes its cache.

## Adding a person
Add one line to `SAID_SOURCES` in `said.py` with their sources and roles (for the context line), e.g.

    "newid": {"name": "Smith", "crec": "S000123", "roles": [("2025-01-03", None, "As a senator, Smith")]},

`app` (Presidency Project page name and speaker labels) and `dcpd` (presidential terms) are the other sources.

## Known gaps
- House leaders speak rarely on the floor; their press releases (adapter `press.py`) should be added as a source.
- Vance's Vice President remarks are mostly on whitehouse.gov, which isn't a source yet.
- First run downloads a lot (each Congressional Record day index is about 3 MB). Later runs only fetch new days.

## Social media posts and press releases
- **Truth Social** (`"truth": (account id, handle)` in `SAID_SOURCES`): the public post feed, no key needed. If Truth Social
  refuses the AWS job, it reads the trumpstruth.org archive, which links each post to the original.
- **Bluesky** (`"bluesky": [handle]`): the public API, no key needed. An account is used only if Bluesky marks it verified or
  its handle is an official .gov domain.
- **Press releases and transcripts** (`"press": [...]`): office websites on WordPress (speaker.gov, jeffries.house.gov) or the
  House member site platform. Only words the release attributes to the person count.
- Only the person's own original posts count (no reposts or replies). Each quote is an exact excerpt of the post and links to it.
- `PV_SOCIAL_FROM` sets the oldest post to collect (default: two years back). Posts are cached in `data/said_cache/social/`.
- X (Twitter) needs a paid API plan, and Facebook and Instagram don't allow this kind of collection, so they aren't sources.
