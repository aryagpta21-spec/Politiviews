#!/usr/bin/env python3
"""PolitiViews on AWS, phase 1: the website.

Stacks (all in us-east-1, which CloudFront certificates require):
  PolitiViews-GitHub      the account's sign-in link for GitHub Actions (one per AWS account)
  PolitiViews-Staging     a private S3 bucket + CloudFront site for previews of branches
  PolitiViews-Production  the public site

Settings come from cdk.json "context" or -c on the command line:
  github_repo            owner/repo allowed to deploy            (default aryagpta21-spec/politiviews)
  domain                 e.g. politiviews.org; empty = use the CloudFront address only
  hosted_zone_id         the Route 53 hosted zone for that domain (needed when domain is set)
  create_oidc_provider   "false" if this AWS account already has GitHub's OIDC provider
"""
import os

import aws_cdk as cdk

from politiviews_infra.github_stack import GitHubOidcStack
from politiviews_infra.site_stack import SiteStack

app = cdk.App()


def ctx(name, default=""):
    v = app.node.try_get_context(name)
    return default if v is None else str(v).strip()


repo = ctx("github_repo", "aryagpta21-spec/politiviews")
domain = ctx("domain").lower().rstrip(".")
zone_id = ctx("hosted_zone_id")
create_oidc = ctx("create_oidc_provider", "true").lower() != "false"

if domain and not zone_id:
    raise SystemExit("domain is set but hosted_zone_id is not. See infra/README.md, step 'Use your own domain'.")

env = cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region="us-east-1")
tags = {"project": "politiviews"}

github = GitHubOidcStack(app, "PolitiViews-GitHub", env=env, create_provider=create_oidc,
                         description="PolitiViews: lets GitHub Actions sign in to this AWS account without stored keys")

for env_name, gh_env, names in (
    ("staging", "staging", [f"staging.{domain}"] if domain else []),
    ("production", "production", [domain, f"www.{domain}"] if domain else []),
):
    st = SiteStack(app, f"PolitiViews-{env_name.capitalize()}", env=env,
                   env_name=env_name, github_repo=repo, github_environment=gh_env,
                   oidc_provider_arn=github.provider_arn, domain_names=names, hosted_zone_id=zone_id,
                   zone_name=domain, description=f"PolitiViews website ({env_name})")
    st.add_dependency(github)

for k, v in tags.items():
    cdk.Tags.of(app).add(k, v)

app.synth()
