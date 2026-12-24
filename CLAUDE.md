# Notes for Claude working on PolitiViews

Read README.md (how it all fits together) and CONTRIBUTING.md. The key rule: **every change goes through this GitHub repository**, on a branch with a pull
request. The owner merges.

- **Site changes** go in `site/template.html`. The Claude-hosted PolitiViews artifact is only a sketchpad. If you
  change the artifact, make the same change in `site/template.html` in a pull request, and tell the user that the
  live site changes only after it merges.
- **AWS changes** go in `infra/` (CDK). Merging deploys them (Deploy infrastructure workflow). Don't tell the user to change AWS resources in the console. The exceptions
  are one-time steps that infra/README.md describes, such as subscribing an email to the alerts.
- **Job changes** go in `pipeline/` and `infra/jobs/`. The jobs download `main` each time they run. To run a job now
  (or read the last one's log), start the **Run a job** workflow (`run-job.yml`) and read its log; don't send the user
  to CloudShell for that.
- **Never** put passwords, keys, tokens or connection strings in the repository, a pull request, a workflow log or the
  chat. The repository and its Actions logs are public. Secrets live in AWS (SSM SecureString or Secrets Manager);
  the owner types them in at a hidden CloudShell prompt (`read -rsp`), as infra/README.md shows.
- Before a pull request: run `pytest` in `pipeline/`, `shellcheck` on shell scripts, and `cdk synth` in `infra/`.
- **Content:** treat every party the same way, give no opinions, invent no quotes, and give every item a source.
