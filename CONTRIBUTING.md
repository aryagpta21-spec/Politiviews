# How changes are made to PolitiViews

**Rule: every change goes through this GitHub repository.** politiviews.org is built only from what is merged into
`main`. A change made anywhere else doesn't reach the site, or gets overwritten the next time the site is deployed.

| To change... | Do this | Not this |
|---|---|---|
| The site (layout, text, features) | Edit `site/template.html` on a branch and open a pull request | Edit the Claude-hosted PolitiViews artifact and expect the site to change |
| AWS (servers, database, schedules, alerts) | Edit the CDK code in `infra/` and merge; the Deploy infrastructure workflow deploys it | Click changes in the AWS console |
| The nightly and weekly jobs | Edit `pipeline/` or `infra/jobs/` and merge (each job downloads `main` when it starts) | Change code on a server |
| The data | Change what the jobs collect, or the seed files in `db/`, and merge | Edit database rows by hand |
| Secrets (database address, Claude API key) | Store them as GitHub secrets or in AWS, typed in by you | Put them in a file, a pull request, a chat or a log |

## The steps

1. **Branch.** Work on a branch, never directly on `main`.
2. **Pull request.** Open a pull request. The tests run on it automatically.
3. **Preview on staging.** Run **Actions → Deploy site to AWS** on the branch, choosing *staging*. The pull request
   gets a comment with the link to https://staging.politiviews.org.
4. **Merge.** Merging into `main` deploys the site to production. Changes in `infra/` are deployed to AWS by the
   Deploy infrastructure workflow, which then redeploys both sites.

## The Claude-hosted copy

The PolitiViews artifact on claude.ai is a **sketchpad**. Use it to try ideas quickly. When an idea is ready, put
the same change into `site/template.html` through a pull request; only then is it real. If the artifact and the
repository disagree, the repository wins.

## Content rules (unchanged)

- Treat every party and person the same way.
- No opinions.
- No invented quotes.
- Every item links to its source.

## Enforcing it in GitHub (owner, once)

**Settings → Rules → Rulesets → New branch ruleset.** Target the default branch (`main`) and turn on:
- **Require a pull request before merging**
- **Require status checks to pass**, adding the **pytest** check (from the Tests workflow)
- **Block force pushes**

Then nobody can push straight to `main` or merge with failing tests, Claude included.
