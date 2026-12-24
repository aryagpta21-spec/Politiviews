"""Lets GitHub Actions run `cdk deploy` (the "Deploy infrastructure" workflow), so AWS changes go out by merging.

The role can do one thing: take on the CDK bootstrap roles that `cdk bootstrap` created in this account. Those roles
are what actually publish files and run CloudFormation, exactly as when you run `npx aws-cdk@2 deploy` in CloudShell.

Only workflow jobs in this repository's `infrastructure` GitHub environment can use it. That environment is limited
to the main branch, so only merged code can change AWS. (CloudFormation itself has full rights in the account; that is
how CDK works. Requiring a pull request to merge into main, and optionally a reviewer on the environment, is what
guards it. See CONTRIBUTING.md.)
"""
import aws_cdk as cdk
from aws_cdk import aws_iam as iam
from constructs import Construct

from .github_stack import github_provider_arn

ROLE_NAME = "politiviews-github-cdk-deploy"
GITHUB_ENVIRONMENT = "infrastructure"
QUALIFIER = "hnb659fds"     # CDK's default bootstrap qualifier


class DeployerStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, github_subject: str, **kw):
        super().__init__(scope, cid, **kw)
        role = iam.Role(
            self, "CdkDeploy", role_name=ROLE_NAME, max_session_duration=cdk.Duration.hours(1),
            description="GitHub Actions (infrastructure environment, main branch only): run cdk deploy",
            assumed_by=iam.WebIdentityPrincipal(github_provider_arn(self), {
                "StringEquals": {
                    "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                    "token.actions.githubusercontent.com:sub": f"{github_subject}:environment:{GITHUB_ENVIRONMENT}",
                }}))
        role.add_to_policy(iam.PolicyStatement(
            actions=["sts:AssumeRole", "sts:TagSession"],
            resources=[f"arn:{self.partition}:iam::{self.account}:role/cdk-{QUALIFIER}-{kind}-role-{self.account}-{self.region}"
                       for kind in ("deploy", "file-publishing", "image-publishing", "lookup")]))
        cdk.CfnOutput(self, "CdkRoleArn", value=role.role_arn,
                      description="Set as the CDK_ROLE_ARN variable of the 'infrastructure' GitHub environment")
