# PolitiViews

A nonpartisan, search-first site showing what politicians **said** and what they **did**, every item linked to its
source. Live at https://politiviews.org (staging: https://staging.politiviews.org).

## How it fits together

```mermaid
flowchart TB
    V([Visitors]) --> CF
    E([Editors and admins]) -- sign in --> COG[Cognito]
    COG -- short-lived AWS credentials --> FN

    subgraph CF["CloudFront: cached, so visitors never wait for the database"]
        direction LR
        P["/ (the page)"]
        A["/api/people<br>/api/person/id"]
        S["/api/site<br>photos, approvals"]
        H["/api/hit<br>visitor count"]
        M["/media<br>photos"]
    end

    subgraph FN["Function URLs, AWS-signed"]
        direction LR
        FL["Flags<br>(any visitor)"]
        ED["Editor tools"]
        AD["Admin page"]
    end

    subgraph JOBS["Fargate jobs, on a schedule"]
        direction LR
        D["Nightly: bills, votes, orders,<br>summaries, positions, glossary"]
        W["Mondays: Said quotes"]
    end

    P --> S3[("S3")]
    M --> S3
    A --> RAPI["Read API"] --> DB[("Aurora PostgreSQL")]
    S --> DDB[("DynamoDB")]
    H --> DDB
    FL --> DDB
    ED --> DDB
    AD --> DDB
    AD --> ADB["Admin DB access"] --> DB
    JOBS --> DB
    JOBS -. clear caches .-> CF
    JOBS -. on failure .-> SNS["Email alert"]
```

- **The page** is `site/template.html`, deployed to S3 behind CloudFront. Browsers load the data from the read
  API, and CloudFront caches every answer until a job or a deploy changes something, so visitors never wait for
  the database.
- **The data** lives in Aurora PostgreSQL Serverless v2. It scales to zero and pauses when idle.
- **The jobs** run on Fargate on a schedule. Each run downloads `main` from GitHub, so merged code is what runs.
- **Readers' flags and the editor tools** (approvals, photos, flags inbox) use Cognito, Lambda function URLs and
  DynamoDB, with an audit log.
- **The admin page** (`/#admin`, for the Cognito group `admins`) shows visitors and page views by day (counted
  without cookies), AI spending against the monthly cap, a form for maintaining position groups, and settings
  (AI budget and models, flag limits).
- **Official sources:** Congress.gov, GovInfo, the Federal Register, Senate.gov, the House Clerk and the American
  Presidency Project. The Claude API writes plain-language summaries, groups positions and defines glossary terms,
  capped by the monthly budget on the Admin page (Settings).

Everything in AWS is defined in `infra/` (AWS CDK) and deployed from GitHub. Details: [infra/README.md](infra/README.md).

## How changes go live

**Every change goes through this repository**, on a branch with a pull request (see [CONTRIBUTING.md](CONTRIBUTING.md)).

| You change | What happens |
|---|---|
| `site/` | A branch deploys to staging (the pull request gets a comment); merging deploys to production. |
| `infra/` (AWS) | Pull requests run `cdk synth`; merging runs **Deploy infrastructure**, then redeploys both sites. |
| `pipeline/`, `infra/jobs/` | The next job run uses it (jobs download `main`). Run one now with `infra/run-job.sh daily`. |
| `db/` (people, topics, glossary seed) | The next nightly job applies it. |

The Claude-hosted PolitiViews artifact is only a sketchpad for trying ideas. It isn't the site.

## Repository map

| Path | What's there |
|---|---|
| `site/template.html` | The whole page: layout, search, views, editor tools. It also holds a data snapshot the sketchpad uses; deploys strip it out |
| `site/pv-aws.js` | Browser side of flags and editor sign-in (Cognito, request signing) |
| `pipeline/politiviews/` | Data collection: `daily.py` (nightly), `said.py` (weekly), `actions.py`, `bulkcache.py`, `summarize.py`, `positions.py` (broad positions per topic), `glossary.py`; `export_site.py` builds what the API serves |
| `db/` | Schema and seed data (people, offices, topics, glossary); `db/extras/` holds quotes and position groups imported once (`politiviews.import_extras`) |
| `infra/` | AWS CDK app (`politiviews_infra/`), read API and admin database access (`api/`), flag, editor, admin and visitor functions (`edit/`), job runner (`jobs/run.py`), CloudShell helpers (`run-job.sh`, `add-editor.sh`, `add-admin.sh`) |
| `.github/workflows/` | `tests.yml`, `deploy-site.yml`, `deploy-infra.yml`, `run-job.yml` |
| `SAID.md` | How "Said" quotes are collected |

## Common tasks

- **Add or remove a person:**
  - Add them to `db/seed.json` with `"active": true` (or set `"active": false` to stop collecting).
  - Add their Congress IDs to `PEOPLE` in `pipeline/politiviews/actions.py`, and their sources to `SAID_SOURCES` in
    `said.py` and their full name to `TV_NAMES` (Congressional Record, office website, Truth Social or Bluesky;
    State Department and Sunday-show transcripts are read for everyone; see SAID.md). An optional `"bio"` in
    `db/seed.json` gives them a one-line summary.
  - Merge. The next nightly job fills them in.
- **Run a job now or see last night's log:** **Actions → Run a job** in GitHub (or ask Claude).
- **Manage editors and admins:** `infra/add-editor.sh` and `infra/add-admin.sh` in AWS CloudShell (see `infra/README.md`).
- **Position groups, AI spending, visitors, settings:** the Admin page on the live site.
- **Change the AI budget, AI models or flag limits:** the Admin page's Settings tab.

## Working locally

```bash
pip install -r requirements.txt
export DATABASE_URL=postgresql://localhost/politiviews       # any PostgreSQL
cd pipeline && python -m politiviews.seed                    # tables, people and topics
python -m politiviews.import_site ../site/template.html      # the page's data snapshot, to have something to show
python -m pytest -q tests                                    # the tests (no database needed)
```

To preview the page with the local data, see the top of `infra/api/local_server.py`.
