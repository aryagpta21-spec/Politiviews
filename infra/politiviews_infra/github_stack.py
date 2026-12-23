"""GitHub's OIDC sign-in for this AWS account.

GitHub Actions gets a short-lived token from GitHub, and AWS trades it for temporary credentials for one role.
No AWS keys are ever stored in GitHub. An AWS account can hold only one provider for this address, so if one
already exists, deploy with -c create_oidc_provider=false and this stack only points to it.
"""
import aws_cdk as cdk
from aws_cdk import aws_iam as iam
from constructs import Construct

GITHUB_OIDC_URL = "https://token.actions.githubusercontent.com"


class GitHubOidcStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, create_provider: bool = True, **kw):
        super().__init__(scope, cid, **kw)
        if create_provider:
            p = iam.OidcProviderNative(self, "GitHubOidc", url=GITHUB_OIDC_URL, client_ids=["sts.amazonaws.com"])
            self.provider_arn = p.oidc_provider_arn
        else:
            self.provider_arn = f"arn:{cdk.Aws.PARTITION}:iam::{cdk.Aws.ACCOUNT_ID}:oidc-provider/token.actions.githubusercontent.com"
        # Other stacks read the ARN through this export.
        cdk.CfnOutput(self, "GitHubOidcProviderArn", value=self.provider_arn)
