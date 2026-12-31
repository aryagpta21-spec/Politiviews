"""The read API: one Lambda function behind CloudFront at /api/*.

- Packaged on the machine running `cdk deploy` with pip (no Docker needed, so it works in AWS CloudShell).
  The code is infra/api/handler.py and admin_db.py plus the few pipeline modules they use (PIPELINE_MODULES).
- Its function URL requires AWS sign-in (AWS_IAM). Only this stack's CloudFront distribution signs requests to it,
  through Origin Access Control, so nobody can call the function directly.
- It runs in the data stack's private subnets and logs in to Aurora as a read-only user with IAM (no password).
"""
import shutil
import subprocess
import sys
from pathlib import Path

import aws_cdk as cdk
import jsii
from aws_cdk import aws_ec2 as ec2, aws_lambda as lambda_, aws_logs as logs
from constructs import Construct

REPO = Path(__file__).resolve().parents[2]
API_SRC = REPO / "infra" / "api"
PIPELINE_PKG = REPO / "pipeline" / "politiviews"
# Only the pipeline modules the read API and the admin database function use. Keeping the package this small means
# a change to the rest of the pipeline (the jobs' code) doesn't change these functions or need a deploy.
PIPELINE_MODULES = ("__init__.py", "store.py", "export_site.py", "settings.py", "stances.py", "positions.py")
# typing-extensions is listed on purpose: psycopg only asks for it on Python < 3.13, and pip judges that by the Python
# doing the packaging, not Lambda's 3.12, so it gets left out when packaging on a newer Python.
PACKAGES = ["psycopg[binary]>=3.1,<4", "typing-extensions>=4.6", "requests>=2.31,<3"]
# How Lambda's runtime looks to package requirements (used to check nothing it needs is missing).
LAMBDA_ENV = {"python_version": "3.12", "python_full_version": "3.12.0", "implementation_name": "cpython",
              "platform_python_implementation": "CPython", "sys_platform": "linux", "platform_system": "Linux",
              "platform_machine": "aarch64", "os_name": "posix", "platform_release": "", "platform_version": "",
              "implementation_version": "3.12.0"}


def check_bundle(out: Path):
    """Fail the build if any bundled package needs another package (for Lambda's Python 3.12) that isn't there."""
    import email
    from pip._vendor.packaging.markers import default_environment
    from pip._vendor.packaging.requirements import Requirement
    from pip._vendor.packaging.utils import canonicalize_name
    env = {**default_environment(), **LAMBDA_ENV}
    dists = {}
    for meta in out.glob("*.dist-info/METADATA"):
        msg = email.message_from_string(meta.read_text(encoding="utf-8", errors="replace"))
        dists[canonicalize_name(msg["Name"])] = msg.get_all("Requires-Dist") or []
    wanted_extras = {"psycopg": {"binary"}}
    missing = []
    for name, reqs in dists.items():
        for line in reqs:
            r = Requirement(line)
            extras = wanted_extras.get(name, set()) | {""}
            if r.marker and not any(r.marker.evaluate({**env, "extra": x}) for x in extras):
                continue
            if canonicalize_name(r.name) not in dists:
                missing.append(f"{name} needs {r.name}")
    if missing:
        raise RuntimeError("The Lambda package is missing: " + "; ".join(sorted(set(missing))))


@jsii.implements(cdk.ILocalBundling)
class _PipBundle:
    """Builds the Lambda package locally: our code plus Linux arm64 wheels for Python 3.12."""

    def try_bundle(self, output_dir: str, options) -> bool:
        out = Path(output_dir)
        for f in ("handler.py", "admin_db.py"):
            shutil.copy2(API_SRC / f, out / f)
        (out / "politiviews").mkdir(exist_ok=True)
        for f in PIPELINE_MODULES:
            shutil.copy2(PIPELINE_PKG / f, out / "politiviews" / f)
        cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-compile",
               "--target", str(out),
               "--implementation", "cp", "--python-version", "3.12", "--only-binary=:all:",
               "--platform", "manylinux2014_aarch64", "--platform", "manylinux_2_28_aarch64", *PACKAGES]
        subprocess.run(cmd, check=True)
        check_bundle(out)
        return True


class ReadApi(Construct):
    @staticmethod
    def _code():
        return lambda_.Code.from_asset(str(API_SRC), asset_hash_type=cdk.AssetHashType.OUTPUT,
                                       bundling=cdk.BundlingOptions(
            image=lambda_.Runtime.PYTHON_3_12.bundling_image,   # used only if local packaging fails
            command=["bash", "-c", "echo 'Local packaging failed; see the error above.' && exit 1"],
            local=_PipBundle()))

    def __init__(self, scope: Construct, cid: str, *, env_name: str, data):
        super().__init__(scope, cid)
        from .data_stack import API_DB_USER, DB_NAME
        self.code = self._code()      # shared with the admin database function (one package to build)

        self.function = lambda_.Function(
            self, "Function",
            description=f"PolitiViews read API ({env_name})",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            # The package is hashed after it's built, so a change to the pipeline code also redeploys the function.
            code=self.code,
            memory_size=1024,          # more memory also means more CPU: the data build finishes faster
            timeout=cdk.Duration.seconds(55),   # Aurora may need ~15 s to resume; CloudFront waits up to 60 s
            vpc=data.vpc, vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            security_groups=[data.api_sg],
            environment={"PV_DB_HOST": data.db_host, "PV_DB_PORT": "5432", "PV_DB_NAME": DB_NAME,
                         "PV_DB_USER": API_DB_USER},
            log_group=logs.LogGroup(self, "Logs", retention=logs.RetentionDays.ONE_MONTH,
                                    removal_policy=cdk.RemovalPolicy.DESTROY),
        )
        data.cluster.grant_connect(self.function, API_DB_USER)
        self.url = self.function.add_function_url(auth_type=lambda_.FunctionUrlAuthType.AWS_IAM)


class AdminDb(Construct):
    """The admin database function: same package as the read API, logs in as pv_admin (reads everything, writes
    only the position-group tables). No function URL: only the admin function may invoke it."""

    def __init__(self, scope: Construct, cid: str, *, env_name: str, data, code=None):
        super().__init__(scope, cid)
        from .data_stack import ADMIN_DB_USER, DB_NAME
        self.function = lambda_.Function(
            self, "Function", description=f"PolitiViews admin database access ({env_name})",
            runtime=lambda_.Runtime.PYTHON_3_12, architecture=lambda_.Architecture.ARM_64,
            handler="admin_db.handler", code=code or ReadApi._code(), memory_size=512,
            timeout=cdk.Duration.seconds(40),
            vpc=data.vpc, vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            security_groups=[data.api_sg],
            environment={"PV_DB_HOST": data.db_host, "PV_DB_PORT": "5432", "PV_DB_NAME": DB_NAME,
                         "PV_DB_USER": ADMIN_DB_USER, "PV_MONTHLY_BUDGET": "10"},
            log_group=logs.LogGroup(self, "Logs", retention=logs.RetentionDays.THREE_MONTHS,
                                    removal_policy=cdk.RemovalPolicy.DESTROY))
        data.cluster.grant_connect(self.function, ADMIN_DB_USER)
