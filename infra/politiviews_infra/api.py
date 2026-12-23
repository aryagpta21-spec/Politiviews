"""The read API: one Lambda function behind CloudFront at /api/*.

- Packaged on the machine running `cdk deploy` with pip (no Docker needed, so it works in AWS CloudShell).
  The code is infra/api/handler.py plus the pipeline package, so the API builds data exactly like the nightly export.
- Its function URL requires AWS sign-in (AWS_IAM). Only this stack's CloudFront distribution signs requests to it,
  through Origin Access Control, so nobody can call the function directly.
- It reads the database address from SSM Parameter Store, from a SecureString you create once (infra/README.md).
"""
import shutil
import subprocess
import sys
from pathlib import Path

import aws_cdk as cdk
import jsii
from aws_cdk import aws_iam as iam, aws_lambda as lambda_, aws_logs as logs
from constructs import Construct

REPO = Path(__file__).resolve().parents[2]
API_SRC = REPO / "infra" / "api"
PIPELINE_PKG = REPO / "pipeline" / "politiviews"
DB_PARAM = "/politiviews/database-url"
PACKAGES = ["psycopg[binary]>=3.1,<4", "requests>=2.31,<3"]


@jsii.implements(cdk.ILocalBundling)
class _PipBundle:
    """Builds the Lambda package locally: our code plus Linux arm64 wheels for Python 3.12."""

    def try_bundle(self, output_dir: str, options) -> bool:
        out = Path(output_dir)
        shutil.copy2(API_SRC / "handler.py", out / "handler.py")
        shutil.copytree(PIPELINE_PKG, out / "politiviews",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"), dirs_exist_ok=True)
        cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-compile",
               "--target", str(out),
               "--implementation", "cp", "--python-version", "3.12", "--only-binary=:all:",
               "--platform", "manylinux2014_aarch64", "--platform", "manylinux_2_28_aarch64", *PACKAGES]
        subprocess.run(cmd, check=True)
        return True


class ReadApi(Construct):
    def __init__(self, scope: Construct, cid: str, *, env_name: str):
        super().__init__(scope, cid)
        stack = cdk.Stack.of(self)
        param_arn = f"arn:{stack.partition}:ssm:{stack.region}:{stack.account}:parameter{DB_PARAM}"

        self.function = lambda_.Function(
            self, "Function",
            description=f"PolitiViews read API ({env_name})",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            # The package is hashed after it's built, so a change to the pipeline code also redeploys the function.
            code=lambda_.Code.from_asset(str(API_SRC), asset_hash_type=cdk.AssetHashType.OUTPUT,
                                         bundling=cdk.BundlingOptions(
                image=lambda_.Runtime.PYTHON_3_12.bundling_image,   # used only if local packaging fails
                command=["bash", "-c", "echo 'Local packaging failed; see the error above.' && exit 1"],
                local=_PipBundle())),
            memory_size=1024,          # more memory also means more CPU: the data build finishes faster
            timeout=cdk.Duration.seconds(30),
            environment={"PV_DB_PARAM": DB_PARAM},
            log_group=logs.LogGroup(self, "Logs", retention=logs.RetentionDays.ONE_MONTH,
                                    removal_policy=cdk.RemovalPolicy.DESTROY),
        )
        self.function.add_to_role_policy(iam.PolicyStatement(actions=["ssm:GetParameter"], resources=[param_arn]))
        self.url = self.function.add_function_url(auth_type=lambda_.FunctionUrlAuthType.AWS_IAM)
