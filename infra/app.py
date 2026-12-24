#!/usr/bin/env python3
"""PolitiViews on AWS (see infra/README.md).

Stacks (all in us-east-1, which CloudFront certificates require):
  PolitiViews-GitHub      the account's sign-in link for GitHub Actions (one per AWS account; skipped if it exists)
  PolitiViews-Deployer    the role the Deploy infrastructure workflow uses to run cdk deploy (main branch only)
  PolitiViews-Data        VPC, Aurora Serverless v2 (0 ACU), and the nightly/weekly jobs on Fargate
  PolitiViews-Staging     staging site: S3 + CloudFront, read API, flags and editor tools
  PolitiViews-Production  the public site, the same pieces

Settings come from cdk.json "context" or -c on the command line:
  github_oidc_subject    who may deploy, as GitHub's sign-in token names the repository:
                         repo:OWNER@OWNER_ID/REPO@REPO_ID (see infra/README.md); ":environment:<name>" is added
  domain                 e.g. politiviews.org; empty = use the CloudFront address only
  hosted_zone_id         the Route 53 hosted zone for that domain (needed when domain is set)
  create_oidc_provider   "true" to create GitHub's OIDC provider (cdk.json says "false": this project's account has one)
"""
import os

import aws_cdk as cdk

from politiviews_infra.data_stack import DataStack
from politiviews_infra.deployer_stack import DeployerStack
from politiviews_infra.github_stack import GitHubOidcStack
from politiviews_infra.site_stack import SiteStack

app = cdk.App()


def ctx(name, default=""):
    v = app.node.try_get_context(name)
    return default if v is None else str(v).strip()


subject = ctx("github_oidc_subject", "repo:aryagpta21-spec@363826220/Politiviews@1480257937")  # compared exactly
domain = ctx("domain").lower().rstrip(".")
zone_id = ctx("hosted_zone_id")
create_oidc = ctx("create_oidc_provider", "false").lower() == "true"

if domain and not zone_id:
    raise SystemExit("domain is set but hosted_zone_id is not. See infra/README.md, step 'Use your own domain'.")

env = cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region="us-east-1")
tags = {"project": "politiviews"}

# The account's GitHub sign-in provider. If the account already has one, there's nothing to create.
github = GitHubOidcStack(app, "PolitiViews-GitHub", env=env,
                         description="PolitiViews: lets GitHub Actions sign in to this AWS account without stored keys"
                         ) if create_oidc else None

# Lets the "Deploy infrastructure" GitHub workflow run cdk deploy (main branch only).
deployer = DeployerStack(app, "PolitiViews-Deployer", env=env, github_subject=subject,
                         description="PolitiViews: lets GitHub Actions deploy this CDK app from the main branch")
if github:
    deployer.add_stack_dependency(github)

# The database and the jobs. Termination protection: deleting this stack needs a deliberate extra step.
repo_name = subject.split("/")[1].split("@")[0] if "/" in subject else "Politiviews"
owner = subject.split(":")[1].split("@")[0] if ":" in subject else "aryagpta21-spec"
tarball = ctx("jobs_tarball", f"https://codeload.github.com/{owner}/{repo_name}/tar.gz/refs/heads/main")
data = DataStack(app, "PolitiViews-Data", env=env, repo_tarball=tarball, termination_protection=True,
                 github_subject=subject,
                 description="PolitiViews database (Aurora Serverless v2) and nightly/weekly jobs (Fargate)")

for env_name, gh_env, names in (
    ("staging", "staging", [f"staging.{domain}"] if domain else []),
    ("production", "production", [domain, f"www.{domain}"] if domain else []),
):
    st = SiteStack(app, f"PolitiViews-{env_name.capitalize()}", env=env,
                   env_name=env_name, github_subject=subject, github_environment=gh_env,
                   domain_names=names, data=data, hosted_zone_id=zone_id,
                   zone_name=domain, description=f"PolitiViews website ({env_name})")
    if github:
        st.add_stack_dependency(github)  # create the provider first; no cross-stack exports are used

for k, v in tags.items():
    cdk.Tags.of(app).add(k, v)

app.synth()
