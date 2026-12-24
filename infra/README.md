# PolitiViews on AWS

Everything runs in your AWS account, defined in code here (AWS CDK) and deployed by GitHub Actions. GitHub Actions
signs in with GitHub's OIDC token, so **no AWS keys are stored anywhere**.

| Copy | Gets deployed when | What visitors get |
|---|---|---|
| staging | you push a branch that changes `site/` | the page from that branch, data from the read API |
| production | a change to `site/` is merged into `main` | the page, data from the read API (refreshed by every nightly job) |

What gets created (all in **us-east-1**, N. Virginia, because CloudFront certificates must live there):

| Stack | What's in it |
|---|---|
| `PolitiViews-GitHub` | GitHub's OIDC sign-in for the account. This account already had one, so it's skipped (see step 3) |
| `PolitiViews-Data` | VPC, Aurora Serverless v2 database, the nightly and weekly jobs on Fargate (phase 3, below) |
| `PolitiViews-Staging` | private S3 bucket, CloudFront distribution, the read API, a deploy role only the `staging` GitHub environment can use; hidden from search engines |
| `PolitiViews-Production` | the same for `production`; the bucket keeps 30 days of old file versions so a bad deploy can be rolled back |

Each deploy role can only upload to its own bucket and clear its own CloudFront cache. The buckets are never
public: only their CloudFront distribution can read them. The read API can only be called through CloudFront, and
the database only accepts connections from the read API and the jobs.

---

## One-time setup: the website (about 20 minutes)

You run these commands yourself in **AWS CloudShell**, a terminal inside the AWS console that's already signed in
as you. Nothing needs installing on your computer, and no keys leave AWS.

### 1. Open CloudShell in N. Virginia

1. Sign in to the AWS console as a user who can create IAM roles, S3 buckets and CloudFront distributions
   (an administrator). Don't use the root user for day-to-day work.
2. In the region menu at the top right, choose **US East (N. Virginia) us-east-1**.
3. Click the **CloudShell** icon (`>_`) in the top bar.

### 2. Get the code

```bash
chmod go-w ~      # CloudShell's home folder lets other users write to it, and CDK refuses to run until that's fixed
git clone https://github.com/aryagpta21-spec/politiviews.git
cd politiviews/infra
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

If a later command still stops with `Cannot use the jsii package cache`, run
`export JSII_RUNTIME_PACKAGE_CACHE=disabled` and try again. That turns the cache off for this CloudShell window.

### 3. Check whether the account already trusts GitHub

```bash
aws iam list-open-id-connect-providers
```

`cdk.json` assumes the account **already has** GitHub's provider (`token.actions.githubusercontent.com` in that
list), because this project's account does. If it's there, check that it accepts the audience GitHub uses:

```bash
aws iam get-open-id-connect-provider --query ClientIDList --open-id-connect-provider-arn \
  arn:aws:iam::$(aws sts get-caller-identity --query Account --output text):oidc-provider/token.actions.githubusercontent.com
```

The output must include `"sts.amazonaws.com"`. If the list from the first command is **empty** (a new account), add
`-c create_oidc_provider=true` to every `cdk` command below, so CDK creates the provider.

### 4. Prepare the account for CDK (once per account and region)

```bash
npx aws-cdk@2 bootstrap aws://$(aws sts get-caller-identity --query Account --output text)/us-east-1
```

### 5. Create everything

```bash
npx aws-cdk@2 deploy --all
```

If it prints `current credentials could not be used to assume ... cdk-hnb659fds-...-role ... Proceeding anyway`,
you're probably signed in as the account's **root user**, which AWS doesn't allow to switch into roles. The deploy
still works. For everyday work, an administrator user from IAM Identity Center is safer than root.

CDK shows the IAM permissions it's about to create and asks `Do you wish to deploy these changes (y/n)?`. Read
them, then type `y`. It takes about 5 to 10 minutes, mostly waiting for CloudFront. At the end, each site stack
prints four **Outputs**:

```
PolitiViews-Staging.AwsRoleArn      = arn:aws:iam::...:role/PolitiViews-Staging-GitHubDeployRole...
PolitiViews-Staging.SiteBucketName  = politiviews-staging-sitebucket...
PolitiViews-Staging.DistributionId  = E1ABCDEF...
PolitiViews-Staging.SiteAddress     = https://d1234abcd.cloudfront.net
```

None of these are secrets. Keep the window open for the next step.

### 6. Tell GitHub where to deploy

In the repository on GitHub: **Settings → Environments**.

1. Click **New environment**, name it exactly `staging`, then **Configure environment**. Under **Environment
   variables** add four variables, using the `PolitiViews-Staging` outputs:

   | Name | Value |
   |---|---|
   | `AWS_ROLE_ARN` | `AwsRoleArn` |
   | `SITE_BUCKET` | `SiteBucketName` |
   | `DISTRIBUTION_ID` | `DistributionId` |
   | `SITE_URL` | `SiteAddress` |

2. Do the same for an environment named exactly `production`, using the `PolitiViews-Production` outputs. Also, under
   **Deployment branches and tags**, choose **Selected branches and tags** and add `main`. That way only `main`
   can deploy to the public site. The AWS role also refuses anything that isn't the `production` environment.

   Don't add **Required reviewers** to `production`. If you do, the nightly update waits for someone to click
   approve every night. Merging a pull request into `main` is already the approval step.

(You can also paste the outputs into the Claude chat and ask Claude to set the variables for you.)

### 7. First deploys

**Actions → Deploy site to AWS → Run workflow**: choose `staging`, then run it again with `production`. Each run
uploads the site, clears the CloudFront cache, loads the live address and checks:

- the page matches what was built
- it's compressed
- the extra files load
- plain `http://` redirects to `https://`

The results show on the run's summary page. Open the `SiteAddress` links to see the site.

### 8. Set a budget alert

**Billing and Cost Management → Budgets → Create budget → Use a template → Monthly cost budget**: for example $10,
with your email address. AWS emails you if spending heads past it.

---

## Use your own domain (politiviews.org)

1. **Get the domain and a Route 53 hosted zone.**
   - **Buying through Route 53** (**Route 53 → Registered domains → Register domains**) creates the hosted zone
     for you.
   - **Buying somewhere else:** create the zone with
     `aws route53 create-hosted-zone --name politiviews.org --caller-reference $(date +%s)`. Then copy the four
     `NameServers` it prints into your registrar's DNS settings, replacing theirs.
2. Find the zone ID (looks like `Z0123456789ABC`):
   `aws route53 list-hosted-zones-by-name --dns-name politiviews.org --query 'HostedZones[0].Id' --output text`
   (use the part after `/hostedzone/`).
3. In `infra/cdk.json`, set `"domain": "politiviews.org"` and `"hosted_zone_id": "Z0123456789ABC"`, commit, and in
   CloudShell run `git pull && npx aws-cdk@2 deploy --all`. This adds a free certificate (checked automatically
   through DNS; can take up to about 30 minutes the first time) and these addresses:
   - production: `politiviews.org` and `www.politiviews.org`
   - staging: `staging.politiviews.org`
4. Update `SITE_URL` in both GitHub environments to the new addresses.
5. When the AWS site works at the domain, you can turn off GitHub Pages (**Settings → Pages**).

## Phase 3: the database and the jobs move to AWS

What this adds (the `PolitiViews-Data` stack, plus the read API in each site stack):

| Part | What it is |
|---|---|
| Database | **Aurora PostgreSQL 17, Serverless v2, 0 to 2 ACU.** It pauses after 10 minutes with no connections and wakes in up to about 15 seconds when one arrives. Encrypted, 7 days of backups, deletion protection, final snapshot if the stack is ever deleted. |
| Network | A small VPC: private subnets for the database and the read API, public subnets for the jobs. **No NAT gateway** (it would cost more than everything else combined). |
| Jobs | ECS Fargate (arm64). Each run downloads this repository from GitHub and runs the same code GitHub Actions ran. **Nightly at 10:17 UTC** (`daily`), **Mondays at 09:41 UTC** (`weekly`). After writing, a job clears the sites' caches and loads every API answer once. |
| Read API | `/api/people`, `/api/person/{id}`, `/api/health`: a Lambda behind CloudFront in the private subnets. It logs in to Aurora as the read-only user `pv_api` **with IAM**, so no password is stored. CloudFront keeps answers until the next job or deploy clears them. |

Visitors never wait for the database: they get the cached API answers, and the database only wakes for the jobs and
for the first request after each update.

### Set it up (about 45 minutes, mostly waiting)

Do these in order, in CloudShell, from your `politiviews` folder. Nothing changes for visitors until step 6.

1. **Create everything** (about 20 to 30 minutes; creating Aurora takes the longest):

   ```bash
   cd ~/politiviews && git pull && cd infra && npx aws-cdk@2 deploy --all && cd ..
   ```

2. **Tell AWS where the old database is, once, for the copy.** Easiest: let GitHub do it. In GitHub, go to
   **Actions → Copy the database address to AWS (one time) → Run workflow**. It checks that the `DATABASE_URL`
   secret can log in (printing only the number of people), then stores it in AWS without ever printing it.

   Or paste it yourself: your Supabase **Session pooler** connection string with your password filled in
   (Supabase → your project → **Connect** → **Session pooler**, then put your password in place of
   `[YOUR-PASSWORD]`). When asked, paste it and press Enter. Nothing appears while you paste (on purpose):

   ```bash
   read -rsp 'Paste the Supabase connection string, then press Enter: ' PV_DB; echo
   aws ssm put-parameter --name /politiviews/supabase-url --type SecureString --value "$PV_DB" --overwrite && unset PV_DB && echo saved
   ```

3. **Optional: the Claude API key**, so the nightly job keeps writing summaries and position groups (without it,
   everything else still runs). If GitHub already has an `ANTHROPIC_API_KEY` secret, run **Actions → Copy the Claude
   API key to AWS (one time) → Run workflow** on `main`: it checks the key works and stores it in AWS without printing
   it. Otherwise, use a prompt in CloudShell and paste a key from console.anthropic.com:

   ```bash
   read -rsp 'Paste the Claude API key, then press Enter: ' PV_KEY; echo
   aws ssm put-parameter --name /politiviews/anthropic-api-key --type SecureString --value "$PV_KEY" --overwrite && unset PV_KEY && echo saved
   ```

4. **Copy the data from Supabase into Aurora** (a few minutes):

   ```bash
   infra/run-job.sh copy
   ```

   The log ends with a table-by-table row count. It must say **"Done: every table matches."** The copy refuses
   to run twice, so it can't duplicate anything.

5. **Load the API's answers:**

   ```bash
   infra/run-job.sh refresh
   curl -s https://politiviews.org/api/people | head -c 200; echo
   ```

   `refresh` should end with "8 people loaded" for production and staging, and `curl` should print the start of
   the people list.

6. **Switch the page to the API:** in GitHub, **Actions → Deploy site to AWS → Run workflow**, first `staging`, then
   `production`. Each run summary should say **"Data: from the read API (8 people …)"**.

7. **Hand the jobs over to AWS:** in GitHub, **Settings → Secrets and variables → Actions → Variables → New
   repository variable**: name `PV_JOBS_ON_AWS`, value `true`. That stops GitHub's nightly, weekly and database
   jobs. From then on AWS runs them, and production deploys no longer touch Supabase.

8. **Optional: run tonight's update now**, to see it work end to end (10 to 40 minutes):

   ```bash
   infra/run-job.sh daily
   ```

### Failure emails (once)

Any job that fails (nightly, weekly, or one you start), or a schedule that can't start its job, sends a message to
an SNS topic. Subscribe your email to it. The address is kept in AWS, not in this public repository:

```bash
topic=$(aws cloudformation describe-stacks --stack-name PolitiViews-Data --query "Stacks[0].Outputs[?OutputKey=='AlertTopicArn'].OutputValue" --output text)
read -rp 'Email for failure alerts: ' PV_EMAIL
aws sns subscribe --topic-arn "$topic" --protocol email --notification-endpoint "$PV_EMAIL"
```

AWS emails you a link: click **Confirm subscription**. Then check it works:

```bash
infra/run-job.sh test-alert     # fails on purpose; an email arrives within a few minutes
```

A job also fails, and so emails you, if the site's API doesn't answer after the job.

### Later, once it's been running well for a couple of weeks

- Remove the old address: `aws ssm delete-parameter --name /politiviews/supabase-url`
- Delete the GitHub secret `DATABASE_URL`, and pause or delete the Supabase project.

Until you do, going back is easy: set `PV_JOBS_ON_AWS` to `false` and GitHub's jobs resume on Supabase. Anything the
AWS jobs collected in the meantime would only be in Aurora.

### Everyday commands

| Command | What it does |
|---|---|
| `infra/run-job.sh last` | show the log of the most recent job (e.g. last night's), without starting one |
| `infra/run-job.sh daily` | run the nightly update now (only changed bills are reprocessed) |
| `infra/run-job.sh daily-full` | the same, but rescan every bill |
| `infra/run-job.sh weekly` | collect Said quotes now |
| `infra/run-job.sh refresh` | clear the caches and reload the API answers |
| `infra/run-job.sh setup` | fill an **empty** Aurora from the repository, instead of copying |
| `infra/run-job.sh test-alert` | fail on purpose, to check the failure email |

**How the nightly job avoids repeat work.** The GovInfo bill files (about 230 MB) are kept in a private S3 bucket
between runs. Each file is downloaded again only if GovInfo says it changed. Then only bills whose content changed
since the last run are scanned: each bill's checksum is compared with the one stored in the database (table
`bulk_processed`). Every bill is rescanned when the people tracked or the matching rules change. If nothing
visitors would see changed, the job keeps the caches and only checks that the API answers. Details:
`pipeline/politiviews/bulkcache.py`.

Each prints the job's log when it finishes. Logs are also in CloudWatch, under the `JobLogGroup` output of
`PolitiViews-Data`. A scheduled run that fails shows there, and in **ECS → Clusters → (the jobs cluster) → Tasks
→ Stopped**.

### If the API doesn't answer

- `curl https://politiviews.org/api/health` fails: the deploy in step 1 isn't finished.
- `/api/health` works but `/api/people` says "temporarily unavailable": the function can't read the database.
  Usually the data hasn't been copied yet (step 4). To see the exact reason, ask the function directly and read
  the end of its log:

  ```bash
  fn=$(aws cloudformation describe-stacks --stack-name PolitiViews-Production --query "Stacks[0].Outputs[?OutputKey=='ApiFunctionName'].OutputValue" --output text)
  aws lambda invoke --function-name "$fn" --cli-binary-format raw-in-base64-out \
    --payload '{"rawPath":"/api/people","requestContext":{"http":{"method":"GET"}}}' \
    --log-type Tail --query LogResult --output text /tmp/out.json | base64 -d | tail -15
  ```
- Until the API answers, deploys keep the data inside the page and print a warning, so visitors never get a broken
  page.

### About cost

With no NAT gateway and Aurora at 0 ACU when idle, the steady costs are small:
- the database secret in Secrets Manager
- Aurora storage and backups (the data is about 11 MB)
- a few minutes of Fargate each night
- Lambda and CloudFront, mostly within the free tiers at this traffic

Keep the **budget alert** from step 8 of the one-time setup, and check **Billing → Cost Explorer** after the first
week.

### Preview the API page locally

```bash
(cd pipeline && python -m politiviews.export_site)   # builds site/index.html from a local database
mkdir -p /tmp/site && (cd pipeline && python -m politiviews.api_page ../site/index.html /tmp/site/index.html)
cp site/said-more.js site/stances-more.js site/capitol-aoc.jpg /tmp/site/
DATABASE_URL=postgresql://... python3 infra/api/local_server.py 8000 /tmp/site   # then open http://127.0.0.1:8000
```

## If a deploy says "Not authorized to perform sts:AssumeRoleWithWebIdentity"

The deploy role only trusts the exact name in GitHub's sign-in token, compared letter for letter. GitHub names
this repository with its permanent ID numbers, and `github_oidc_subject` in `infra/cdk.json` must match that name:

```
repo:aryagpta21-spec@363826220/Politiviews@1480257937
```

The format is `repo:OWNER@OWNER_ID/REPO@REPO_ID`. To find the numbers for another repository:
`gh api repos/OWNER/REPO --jq '"\(.owner.id) \(.id)"'`. Also check that the GitHub environment is named exactly
`staging` or `production`. After changing `cdk.json`, run `npx aws-cdk@2 deploy --all` again.

## Phase 2: reader flags and editor tools

Each site (staging and production separately) gets:
- **Flags from readers.** The flag button sends the flag to AWS. Each visitor gets a temporary guest sign-in from
  Cognito, invisibly, and can send up to 20 flags a day; the whole site takes up to 500 a day.
- **Editor tools** on the Review page: the flags inbox, approving entries (shown to everyone as "Human-verified"),
  and adding photos. Editors sign in with an email and password. Accounts are invite-only: nobody can sign up.
- **Everything editors change is saved in DynamoDB** with an audit log (who, what, when), and readers see it within
  a couple of minutes (the cached `/api/site` answer is cleared).

Photos are shrunk to 800 pixels and re-saved in the browser before upload, which also strips hidden details such as
the camera's location. Only use photos you're allowed to use, such as official government portraits.

### Turn it on (about 15 minutes)

1. **Deploy** (creates the table, the photo storage, Cognito and three small functions for each site):

   ```bash
   cd ~/politiviews && git pull && cd infra && npx aws-cdk@2 deploy --all && cd ..
   ```

2. **Redeploy the site** so the page gets its settings: **Actions → Deploy site to AWS**, `staging`, then
   `production`. The run summary should say **"Flags and editor tools: on"**.

3. **Invite yourself as an editor** (repeat for each editor). Cognito emails a temporary password:

   ```bash
   infra/add-editor.sh production you@example.com      # or: staging
   ```

4. **Sign in:** open the site, click **Editors** at the bottom of the page (or go to `/#review`), and sign in with the
   email and the temporary password. You'll choose your own password (at least 12 characters).

5. **Try it:** on staging, flag an entry, then see it in the Review page's flags inbox and mark it resolved.

### Everyday editor commands

| Command | What it does |
|---|---|
| `infra/add-editor.sh production EMAIL` | invite an editor (emails a temporary password) |
| `infra/add-editor.sh production EMAIL --remove` | remove an editor; they're signed out within an hour |
| `infra/add-editor.sh production --list` | list the editors |

Forgotten passwords: the sign-in form has **Forgot password?**, which emails a code. For extra safety, an editor can
add an authenticator app (TOTP); ask Claude to add a button for it if you want it.

### Cost

Pay-per-use, so pennies at this size: DynamoDB on demand, Lambda per request, and Cognito's free tier (10,000 monthly
active users; guests don't count). The daily flag limits keep a flood of fake flags from running up a bill.

## Deploying AWS changes from GitHub

Once this is set up, merging a change under `infra/` (or the pipeline code the read API uses) into `main` runs
**Actions → Deploy infrastructure**. It does the same as `npx aws-cdk@2 deploy --all` in CloudShell, then redeploys
staging and production so the pages pick up any new settings. The run's summary lists what changed in AWS.

Safety:
- Only `main` can deploy: the workflow runs in a GitHub environment named `infrastructure`, limited to `main`.
- Pull requests are checked first: the Tests workflow builds the templates (`cdk synth`) on every push.
- If a change would delete or replace something that holds data (the database, DynamoDB tables, buckets, the
  network, editor accounts), the workflow stops before deploying. To go ahead deliberately, run it by hand with
  **Allow changes that delete or replace...** ticked.
- Optional extra gate: on the `infrastructure` environment, add yourself under **Required reviewers**. Then each run
  waits for your click before it deploys.

### Set it up (once)

1. **Create the deploy role** with one last deploy from CloudShell:

   ```bash
   cd ~/politiviews && git pull && cd infra && . .venv/bin/activate && npx aws-cdk@2 deploy --all
   ```

2. **Save CloudShell's cached account details in the repository**, so GitHub builds exactly what CloudShell built
   (it holds your account's availability zones, nothing secret):

   ```bash
   cat cdk.context.json
   ```

   Ask Claude to add it to `infra/cdk.context.json` in a pull request (or add it yourself). If it prints `{}`, skip
   this step.

3. **Create the GitHub environment:** **Settings → Environments → New environment**, name it `infrastructure`.
   - Under **Deployment branches and tags**, choose **Selected branches and tags** and add `main`.
   - Under **Environment variables**, add `CDK_ROLE_ARN` with the value
     `arn:aws:iam::442707444240:role/politiviews-github-cdk-deploy` (the `CdkRoleArn` output of the deploy in step 1).

4. **Try it:** **Actions → Deploy infrastructure → Run workflow** on `main`. With nothing changed, it should report
   no differences, deploy nothing new, and redeploy both sites.

From then on, CloudShell is only needed for running jobs by hand (`infra/run-job.sh`) and managing editors
(`infra/add-editor.sh`).

## Everyday use

**Every change goes through GitHub** (see CONTRIBUTING.md): the site, `infra/`, the jobs and the data, on a branch
with a pull request. Don't change AWS resources in the console, and don't treat the Claude-hosted artifact as the
site: it is only a sketchpad.

- **Preview a change:** push a branch with a pull request. The staging deploy comments on the pull request with
  the results and the address.
- **Publish:** merge into `main`. Production redeploys from the database, and again after every nightly update.
- **Roll back the public site:** revert the commit in GitHub. Or, in the S3 console, open the production bucket,
  turn on **Show versions**, and restore an older `index.html`. Then run the workflow for `production`.
- **Change the AWS setup:** edit `infra/`, then `npx aws-cdk@2 diff` (shows what would change) and
  `npx aws-cdk@2 deploy --all` in CloudShell.
- **Remove staging:** `npx aws-cdk@2 destroy PolitiViews-Staging` (deletes its bucket and files). Production's bucket
  is kept even if its stack is deleted, so the site's files can't be lost by accident.

## Testing locally (no AWS account needed)

```bash
cd infra && pip install -r requirements.txt
npx aws-cdk@2 synth          # builds the CloudFormation templates into cdk.out/
npx aws-cdk@2 synth -c domain=politiviews.org -c hosted_zone_id=Z0000000000TEST   # with a domain
```

## What's next

- **Public corrections page:** the audit log is already kept; showing it on the site's Corrections page is a small
  next step.
- **Read API, next steps:** answers per topic, then search on the server, so the page loads only what's needed.
