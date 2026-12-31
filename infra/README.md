# PolitiViews on AWS

Everything runs in AWS account 442707444240, region **us-east-1** (N. Virginia, where CloudFront certificates must
live). It's defined here in code (AWS CDK, Python) and deployed by GitHub Actions. GitHub signs in with its OIDC
token, so **no AWS keys are stored anywhere**.

## What's in it

| Stack | What it holds |
|---|---|
| `PolitiViews-Deployer` | The role the **Deploy infrastructure** workflow uses to run `cdk deploy`. Only the `infrastructure` GitHub environment (main branch) can use it, and it can only take on CDK's own deploy roles |
| `PolitiViews-Data` | A small VPC (no NAT gateway); Aurora PostgreSQL 17 Serverless v2; the nightly and weekly jobs on Fargate; the bill-file cache (S3); failure alerts (SNS) |
| `PolitiViews-Staging` | `staging.politiviews.org`: S3 + CloudFront, the read API, flags and editor tools, the site deploy role. Hidden from search engines |
| `PolitiViews-Production` | `politiviews.org` and `www`: the same; it keeps 30 days of old page versions, and its bucket, table and editor accounts survive even if the stack is deleted |
| `PolitiViews-GitHub` | GitHub's OIDC sign-in for the account. This account already had one, so it's skipped (`create_oidc_provider` in `cdk.json`) |

| Part | Details |
|---|---|
| **Database** | Aurora PostgreSQL 17, Serverless v2, 0 to 2 ACU. It pauses after 10 idle minutes and resumes in about 15 seconds. Encrypted; 7 days of backups; deletion protection; a final snapshot if the stack is ever deleted |
| **Jobs** | ECS Fargate (arm64). **Nightly at 10:17 UTC** and **Mondays at 09:41 UTC** (EventBridge Scheduler). Each run downloads `main` from GitHub and runs `infra/jobs/run.py`. The nightly job first applies `db/` (schema, people, topics). If what visitors see changed, a job clears the CloudFront caches and loads every API answer once. Any failure emails you |
| **Read API** | `/api/people`, `/api/person/{id}`, `/api/health`: a Lambda in the private subnets, behind CloudFront (only CloudFront can call it). It logs in to Aurora as the read-only user `pv_api` with IAM, so no password is stored. CloudFront keeps every answer until the next job or deploy clears it |
| **Admin page** (`/#admin`) | For members of the Cognito group `admins` (they get the admin role when they sign in). Three tabs: **Visitors** (page views and daily visitors, counted by `/api/hit` without cookies: a visitor is kept only as a hash with a daily random value, deleted after two days; robots aren't counted), **AI spending** (this month against the cap, by use, by day and month, latest calls), **Position groups**: each topic has 4 to 6 broad positions, written once by AI (`pipeline/politiviews/positions.py`), waiting hidden until an admin approves them (which replaces the topic's older groups); every night only new entries are sorted into them by the cheaper model, so they don't change and cost very little. Once a month each approved topic is checked for a clearly different view the positions miss; at most two suggestions wait for approval, and existing positions are never changed by it. Topics and subtopics themselves are a fixed list in the seed data; AI never adds or changes them. Admins can edit, add or delete positions and move people in or out, and those corrections stick, **Settings** (the monthly AI budget and the AI models, kept in Aurora's `settings` table and read by every job at start; and this site's flag limits, kept in its DynamoDB table and applied within a minute). The admin function reaches Aurora through a second function in the private subnets that logs in as `pv_admin`, which can read everything but change only `stance_groups`, `stance_members` and `settings`. Titles get the same neutrality checks as AI-made groups, and a topic an admin changed is no longer rebuilt by the nightly job. Staging and production share the database, so group changes on either show on both |
| **Flags and editor tools** | Each site has its own DynamoDB table, photos bucket (`/media/*`), cached `/api/site` (photos and approvals) and two IAM-signed function URLs: flags (any visitor, signed with an invisible Cognito guest sign-in; 20 a day per visitor, 500 a day per site) and editor tools (invite-only Cognito user pool). Every editor change goes into an audit log. Details: `politiviews_infra/editing.py` |
| **Secrets** | Aurora's admin login is in Secrets Manager. The Claude API key is the SSM SecureString `/politiviews/anthropic-api-key`. The page's settings (`/politiviews/sites/<env>/edit`) are IDs and addresses only |

Who can do what: each site's deploy role can only upload to its own bucket, clear its own cache and read its own
settings. The buckets are never public. The database accepts connections only from the read API and the jobs.

## How changes are deployed

| Change | Deployed by |
|---|---|
| `site/` | **Deploy site to AWS**: a branch goes to staging (with a comment on its pull request), `main` goes to production. It refuses to deploy if the read API isn't answering, so the live page is never replaced by a broken one |
| `infra/` (and `pipeline/politiviews/`, which the read API bundles) | **Deploy infrastructure** on merge to `main`: `cdk diff` (shown in the run summary), a safety stop, `cdk deploy --all`, then both sites redeploy. Pull requests run `cdk synth` in the Tests workflow first |
| `pipeline/`, `infra/jobs/` | Nothing to deploy: the next job run downloads `main` |

**The safety stop:** if a change would delete or replace something that holds data (the database, the DynamoDB
tables, buckets, the network, Cognito pools, secrets), Deploy infrastructure stops before deploying. If you really
mean it, run the workflow by hand from the Actions tab with **Allow changes that delete or replace...** ticked.

`cdk.context.json` pins the network's availability zones (us-east-1a and us-east-1b are used), so every deploy builds
the same network.

## Everyday operations

**Running a job:** in GitHub, go to **Actions → Run a job → Run workflow** and pick `last`, `daily`, `daily-full`,
`weekly`, `refresh` or `test-alert`. The run shows the job's log, with its end on the run's summary page. You can
also ask Claude to run one. The log is public, like every Actions log here (the jobs never print secrets). Only
`main` can run jobs, through the role `politiviews-github-jobs`, which can only start the jobs and read their logs.

**In AWS CloudShell** (needed for `setup` and for managing editors and admins), open the AWS console in **us-east-1**,
click the CloudShell icon (`>_`), then:

```bash
cd ~/politiviews && git pull        # first time: chmod go-w ~ && git clone https://github.com/aryagpta21-spec/politiviews.git
```

| Command | What it does |
|---|---|
| `infra/run-job.sh last` | show the log of the most recent job (such as last night's) without starting one |
| `infra/run-job.sh daily` | run the nightly update now (only changed bills are reprocessed) |
| `infra/run-job.sh daily-full` | the same, but rescan every bill |
| `infra/run-job.sh weekly` | collect "Said" quotes now; `infra/run-job.sh weekly r,aoc` limits it to those people |
| `infra/run-job.sh refresh` | clear both sites' caches and reload every API answer |
| `infra/run-job.sh test-alert` | fail on purpose, to check the failure email arrives |
| `infra/run-job.sh setup` | fill an **empty** database (a new account, or after a reset); refuses if there are tables |
| `infra/add-editor.sh production EMAIL` | invite an editor (Cognito emails a temporary password); use `staging` for staging |
| `infra/add-editor.sh production EMAIL --remove` | remove an editor; any open session ends within an hour |
| `infra/add-editor.sh production --list` | list the editors |
| `infra/add-admin.sh production EMAIL` | make someone an admin (invites them if they're new); they see **Admin** in the menu after signing in again |
| `infra/add-admin.sh production EMAIL --remove` | take admin away (they stay an editor) |
| `infra/add-admin.sh production --list` | list the admins |

Job logs are also in CloudWatch (the `JobLogGroup` output of `PolitiViews-Data`).

The database logins `pv_api` (read API) and `pv_admin` (admin page) are created and kept up to date by every job,
including `infra/run-job.sh refresh`.

**Editors** sign in with the **Editors** link at the bottom of the site, or at `/#review`. The first sign-in asks
them to replace the temporary password, and **Forgot password?** emails a reset code. They stay signed in for up to 7
days in that browser. Photos are shrunk to 800 pixels and re-saved in the browser before upload, which also strips
hidden details such as the camera's location. Only use photos you may use, such as official portraits.

**The Claude API key** powers summaries, position groups and glossary definitions (capped by the monthly budget on the Admin page's Settings tab,
$10 a month by default). To set or change it, paste a key from console.anthropic.com at the hidden prompt:

```bash
read -rsp 'Paste the Claude API key, then press Enter: ' PV_KEY; echo
aws ssm put-parameter --name /politiviews/anthropic-api-key --type SecureString --value "$PV_KEY" --overwrite && unset PV_KEY && echo saved
```

**Failure emails:** subscribe an address once. It's kept in AWS, not in this public repository:

```bash
topic=$(aws cloudformation describe-stacks --stack-name PolitiViews-Data --query "Stacks[0].Outputs[?OutputKey=='AlertTopicArn'].OutputValue" --output text)
read -rp 'Email for failure alerts: ' PV_EMAIL
aws sns subscribe --topic-arn "$topic" --protocol email --notification-endpoint "$PV_EMAIL"
```

Click **Confirm subscription** in the email AWS sends, then try `infra/run-job.sh test-alert`.

**Roll back the public site:** revert the commit in GitHub (merging the revert redeploys). Or, in the production
bucket, turn on **Show versions**, restore an older `index.html`, and run `infra/run-job.sh refresh`.

### How the nightly job avoids repeat work

The GovInfo bill files (about 230 MB) are kept in the jobs' S3 bucket between runs, and each file is downloaded
again only if GovInfo says it changed. Then only bills whose content changed since the last run are scanned: each
bill's checksum is compared with the one stored in the `bulk_processed` table. Every bill is rescanned when the
people tracked or the matching rules change. If nothing visitors would see changed, the job keeps the caches and only
checks that the API answers. Details: `pipeline/politiviews/bulkcache.py`.

## Troubleshooting

**The site or a deploy says the API isn't answering.**
- If `curl https://politiviews.org/api/health` fails, the site stack isn't deployed.
- If `/api/health` works but `/api/people` says "temporarily unavailable", the function can't read the database.
  For the exact reason, ask the function directly and read the end of its log:

  ```bash
  fn=$(aws cloudformation describe-stacks --stack-name PolitiViews-Production --query "Stacks[0].Outputs[?OutputKey=='ApiFunctionName'].OutputValue" --output text)
  aws lambda invoke --function-name "$fn" --cli-binary-format raw-in-base64-out \
    --payload '{"rawPath":"/api/people","requestContext":{"http":{"method":"GET"}}}' \
    --log-type Tail --query LogResult --output text /tmp/out.json | base64 -d | tail -15
  ```

**A deploy says "Flags and editor tools: off".** The run's warning says why. Usually the site stack has no editing
settings yet: run **Deploy infrastructure**, which redeploys the sites afterwards.

**"Not authorized to perform sts:AssumeRoleWithWebIdentity".** The roles trust GitHub's sign-in token letter for
letter, and GitHub names this repository with its ID numbers: `github_oidc_subject` in `cdk.json` must be
`repo:aryagpta21-spec@363826220/Politiviews@1480257937`. To find the numbers for another repository:
`gh api repos/OWNER/REPO --jq '"\(.owner.id) \(.id)"'`. Also check the GitHub environment's exact name: `staging`,
`production` or `infrastructure`.

**Deploy infrastructure stopped at "Stop if data would be deleted or replaced".** Read the listed resources in the
log. If the change wasn't meant to replace them, fix the code. Otherwise rerun it by hand with the box ticked.

**CloudShell: "No space left on device".** CloudShell's home folder holds only 1 GB. To free space:
`rm -rf ~/politiviews/infra/cdk.out ~/.npm/_npx ~/.npm/_cacache ~/.cache/pip`.
(CDK builds go to `/tmp/politiviews-cdk.out`.)

**CloudShell: "No module named 'aws_cdk'" or "Cannot use the jsii package cache".**
`cd ~/politiviews/infra && . .venv/bin/activate`, and if needed `export JSII_RUNTIME_PACKAGE_CACHE=disabled`.

## Cost

With no NAT gateway and Aurora idle at 0 ACU, the steady costs are small:
- the Secrets Manager secret
- Aurora storage and backups (the data is about 11 MB)
- a few minutes of Fargate a day
- Lambda, CloudFront, DynamoDB and Cognito, mostly within free tiers at this traffic (Cognito guests don't count as users)

The daily flag limits stop a flood of fake flags from running up a bill. Keep an AWS Budgets alert on the account, and
look at **Billing → Cost Explorer** now and then.

## Rebuilding from scratch (a new AWS account)

Only needed for a new account. Run in CloudShell in us-east-1, as an administrator (not the root user).

1. **Get the code:**

   ```bash
   chmod go-w ~ && git clone https://github.com/aryagpta21-spec/politiviews.git && cd politiviews/infra
   python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
   ```

2. **Check GitHub's sign-in provider:** run `aws iam list-open-id-connect-providers`. If
   `token.actions.githubusercontent.com` isn't listed, add `-c create_oidc_provider=true` to the deploy in step 4.

3. **Set up CDK in the account (once):**

   ```bash
   npx aws-cdk@2 bootstrap aws://$(aws sts get-caller-identity --query Account --output text)/us-east-1
   ```

   Then check `cdk.json`: `github_oidc_subject`, `domain` and `hosted_zone_id` (the Route 53 zone of the domain). Delete
   `cdk.context.json` so the new account's zones are looked up, and commit the new file the deploy writes.

4. **Create everything:** run `npx aws-cdk@2 deploy --all` (20 to 30 minutes; Aurora and CloudFront take longest).

5. **Tell GitHub where to deploy:** in **Settings → Environments**, create three environments.

   | Environment | Deployment branches | Variables (from the deploy's outputs) |
   |---|---|---|
   | `staging` | any | `AWS_ROLE_ARN`, `SITE_BUCKET`, `DISTRIBUTION_ID`, `SITE_URL` (from `PolitiViews-Staging`) |
   | `production` | `main` only | the same four, from `PolitiViews-Production` |
   | `infrastructure` | `main` only | `CDK_ROLE_ARN` (the `CdkRoleArn` output of `PolitiViews-Deployer`) |

6. **Fill the database and switch everything on:**
   - Run `infra/run-job.sh setup`. It loads `db/` and the data snapshot in `site/template.html`. If you have a
     database backup, restore it instead.
   - Set the Claude key and the failure emails (above).
   - Run **Actions → Deploy site to AWS** for staging, then production.
   - Invite editors with `infra/add-editor.sh`.
   - Run `infra/run-job.sh daily` to bring the data up to date.

## Testing locally (no AWS account needed)

```bash
cd infra && pip install -r requirements.txt
npx aws-cdk@2 synth --quiet          # builds the templates into /tmp/politiviews-cdk.out
```

The pipeline tests (`cd pipeline && python -m pytest -q tests`) cover the read API, the jobs, the bill cache and the
editor functions. The editor tests use moto, a local stand-in for AWS.
