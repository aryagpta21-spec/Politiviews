# PolitiViews on AWS: phase 1 (the website)

This puts the site on **Amazon S3 + CloudFront**, with a **staging** copy for previews and a **production** copy for
the public. GitHub Actions deploys both. It signs in to AWS with GitHub's OIDC token, so **no AWS keys are stored
anywhere**.

| Copy | Gets deployed when | Page comes from |
|---|---|---|
| staging | you push a branch that changes `site/` | `site/template.html` on that branch (no database needed) |
| production | a change to `site/` is merged into `main`, and after every nightly update | rebuilt from the database |

What gets created in your AWS account (all in **us-east-1**, N. Virginia, because CloudFront certificates must live there):

| Stack | What's in it |
|---|---|
| `PolitiViews-GitHub` | GitHub's OIDC sign-in for the account (one per account) |
| `PolitiViews-Staging` | private S3 bucket, CloudFront distribution, a deploy role only the `staging` GitHub environment can use; hidden from search engines |
| `PolitiViews-Production` | the same for `production`; the bucket keeps 30 days of old file versions so a bad deploy can be rolled back |

Each deploy role can only upload to its own bucket and clear its own CloudFront cache. The buckets are never
public: only their CloudFront distribution can read them.

---

## One-time setup (about 20 minutes)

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

## If a deploy says "Not authorized to perform sts:AssumeRoleWithWebIdentity"

The deploy role only trusts the exact name in GitHub's sign-in token, compared letter for letter. GitHub names
this repository with its permanent ID numbers, and `github_oidc_subject` in `infra/cdk.json` must match that name:

```
repo:aryagpta21-spec@363826220/Politiviews@1480257937
```

The format is `repo:OWNER@OWNER_ID/REPO@REPO_ID`. To find the numbers for another repository:
`gh api repos/OWNER/REPO --jq '"\(.owner.id) \(.id)"'`. Also check that the GitHub environment is named exactly
`staging` or `production`. After changing `cdk.json`, run `npx aws-cdk@2 deploy --all` again.

## Everyday use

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

- **Phase 2:** report-an-error flags and editor tools on the public site (Lambda function URLs with IAM sign-in
  through Cognito: guest identities for public actions, signed-in editors for the rest).
- **Phase 3:** the nightly and weekly jobs on ECS Fargate, with the database on Aurora Serverless v2 (scales to 0).
