"""GitHub's OIDC sign-in for this AWS account.

GitHub Actions gets a short-lived token from GitHub, and AWS trades it for temporary credentials for one role.
No AWS keys are ever stored in GitHub. An AWS account can hold only one provider for this address, so if one
already exists, deploy with -c create_oidc_provider=false and this stack is skipped.
"""
import aws_cdk as cdk
from aws_cdk import aws_iam as iam
from constructs import Construct

GITHUB_OIDC_URL = "https://token.actions.githubusercontent.com"


class GitHubOidcStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, **kw):
        super().__init__(scope, cid, **kw)
        iam.OidcProviderNative(self, "GitHubOidc", url=GITHUB_OIDC_URL, client_ids=["sts.amazonaws.com"])


def github_provider_arn(stack: cdk.Stack) -> str:
    """The provider's address is the same in every account, so each stack builds it itself (no cross-stack exports)."""
    return f"arn:{stack.partition}:iam::{stack.account}:oidc-provider/token.actions.githubusercontent.com"
