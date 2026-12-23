# Running PolitiViews for free

Everything here is free at the current size (8 people, about 11 MB of data). The only things you pay for are the
domain name (about $15 a year, optional) and AI use (a few dollars a month at most, capped by `PV_MONTHLY_BUDGET`).

| Part | Service | Cost |
|---|---|---|
| Code and nightly update | GitHub (public repository, GitHub Actions) | Free |
| The website | GitHub Pages | Free |
| Database | Supabase Free plan (500 MB; we use about 11 MB) | Free |
| Official records | Congress.gov, GovInfo, Federal Register, Senate.gov, House Clerk | Free |
| Summaries and position groups | Claude API | Pay per use, capped |

## One-time setup

1. **Supabase:** sign up at supabase.com (Sign in with GitHub works), create a project named `politiviews` on the
   Free plan, and save its database password in a password manager. Click **Connect**, choose the
   **Session pooler** connection string, and put your password in place of `[YOUR-PASSWORD]`. That line is your
   `DATABASE_URL`. Keep it private.
2. **Secrets:** in this repository, **Settings → Secrets and variables → Actions**:
   - Secret `DATABASE_URL`: the line from step 1.
   - Secret `ANTHROPIC_API_KEY`: a key from console.anthropic.com (optional; without it, no new summaries or groups).
   - Variable `PV_MONTHLY_BUDGET`: for example `10`.
3. **Website:** **Settings → Pages → Build and deployment → Source: GitHub Actions**.
4. **Fill the database:** **Actions → Set up database (run once) → Run workflow**.
5. **First update:** **Actions → Daily update → Run workflow**. When it finishes, the site is live at
   `https://<your-username>.github.io/politiviews/`. After that it updates itself every night.

## What runs by itself

- **Daily update** (every night): new bills, votes and orders; summaries; position groups; glossary terms; rebuilds the site.
- **Collect Said quotes** (every Monday, `.github/workflows/said.yml`): new speeches and floor remarks for everyone,
  sorted into topics. See `SAID.md`.
- **Set up database**: runs again by itself when files in `db/` change; it never duplicates anything.

The site's extra files in `site/` (`said-more.js`, `stances-more.js`, `capitol-aoc.jpg`) are published with it. The
position groups in `stances-more.js` fill any topic the database hasn't grouped yet.

## Everyday tasks

- **Add or remove a person:** add them to `db/seed.json` and their Congress ID in `pipeline/politiviews/actions.py`,
  then run `python -m politiviews.seed --activate their-id`. The next nightly run fills them in.
- **Check AI spending:** Supabase → SQL editor → `select * from ai_spend_this_month;`
- **Approve a position group:** Supabase → Table editor → `stance_groups`: set `label` to `ai_verified`, and fill in
  `reviewer` and `reviewed_at`.
- **See what each run did:** the `runs` table, or the run's log under **Actions**.

## Hosting on AWS (optional)

`infra/` holds the AWS setup: the website (S3 + CloudFront, staging and production), the read API (`/api/*`), and
the database (Aurora) with the nightly and weekly jobs on Fargate. `.github/workflows/deploy-site.yml` deploys the
site. Follow `infra/README.md`. Once the jobs run on AWS, the repository variable `PV_JOBS_ON_AWS=true` stops the
GitHub jobs described above.

## Good to know

- Supabase pauses free projects after a week with no activity. The nightly update keeps it active.
- The site on GitHub Pages is read-only: the "Report an error" flags and the editors' Review page work only in the
  Claude-hosted copy for now.
- Using politiviews.org instead of the github.io address: buy the domain, then add it under **Settings → Pages →
  Custom domain** and follow GitHub's instructions for the DNS records.
