"""PolitiViews data: the database and the jobs that fill it (phase 3).

- A small VPC with public subnets (for the jobs) and private isolated subnets (for the database and the read API).
  There is no NAT gateway, which would cost more per month than everything else here combined. The jobs get a public
  IP and a security group that lets nothing in.
- Aurora PostgreSQL Serverless v2 with a minimum of 0 ACU: it pauses after 10 minutes with no connections and
  resumes when one arrives (up to about 15 seconds). Encrypted, 7 days of backups, deletion protection, and a final
  snapshot if the stack is ever deleted. The read API logs in with IAM (no password); the jobs use the admin login
  kept in Secrets Manager.
- Jobs on ECS Fargate (arm64). Each run downloads this repository from GitHub, installs requirements.txt and runs
  infra/jobs/run.py, the same code GitHub Actions ran:
    daily   every day at 10:17 UTC   (python -m politiviews.daily --download, then refresh the sites)
    weekly  Mondays at 09:41 UTC     (python -m politiviews.said, then refresh the sites)
  plus one-off runs with infra/run-job.sh: setup, refresh, and the one-time copy from Supabase (migrate).
"""
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import (
    aws_ec2 as ec2,
    aws_ecs as ecs,
    aws_iam as iam,
    aws_logs as logs,
    aws_rds as rds,
    aws_scheduler as scheduler,
    aws_scheduler_targets as targets,
    aws_ssm as ssm,
)
from constructs import Construct

REPO = Path(__file__).resolve().parents[2]
DB_NAME = "politiviews"
API_DB_USER = "pv_api"
SUPABASE_PARAM = "/politiviews/supabase-url"          # the old database's address, only for the one-time copy
ANTHROPIC_PARAM = "/politiviews/anthropic-api-key"    # optional: without it, no new AI summaries or groups
SITES_PATH = "/politiviews/sites"                     # each site stack writes its distribution ID and address here
JOBS_IMAGE = "public.ecr.aws/docker/library/python:3.12-slim"
COPY_IMAGE = "public.ecr.aws/docker/library/postgres:17"

# Download the repository and run the job runner. "$0" is the job name given as the container command.
BOOT = (
    "set -e; "
    "python -c \"import io,os,tarfile,urllib.request; "
    "tarfile.open(fileobj=io.BytesIO(urllib.request.urlopen(os.environ['PV_TARBALL'],timeout=120).read()))"
    ".extractall('/app',filter='data')\"; "
    "cd /app/*/ && pip install --quiet --no-cache-dir --disable-pip-version-check -r requirements.txt boto3 "
    "&& exec python infra/jobs/run.py \"$0\""
)


class DataStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, repo_tarball: str, **kw):
        super().__init__(scope, cid, **kw)

        self.vpc = ec2.Vpc(
            self, "Vpc", max_azs=2, nat_gateways=0, restrict_default_security_group=True,
            subnet_configuration=[
                ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24),
                ec2.SubnetConfiguration(name="private", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=24),
            ])
        private = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED)
        public = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC)

        # The read API's Lambdas (in the site stacks) use this group; the database lets it and the jobs in, nothing else.
        self.api_sg = ec2.SecurityGroup(self, "ApiSg", vpc=self.vpc, description="PolitiViews read API")
        jobs_sg = ec2.SecurityGroup(self, "JobsSg", vpc=self.vpc, description="PolitiViews jobs (nothing can connect in)")
        db_sg = ec2.SecurityGroup(self, "DbSg", vpc=self.vpc, description="PolitiViews database",
                                  allow_all_outbound=False)
        db_sg.add_ingress_rule(self.api_sg, ec2.Port.tcp(5432), "read API")
        db_sg.add_ingress_rule(jobs_sg, ec2.Port.tcp(5432), "jobs")

        self.cluster = rds.DatabaseCluster(
            self, "Db",
            engine=rds.DatabaseClusterEngine.aurora_postgres(version=rds.AuroraPostgresEngineVersion.VER_17_9),
            writer=rds.ClusterInstance.serverless_v2("writer", publicly_accessible=False),
            serverless_v2_min_capacity=0, serverless_v2_max_capacity=2,
            serverless_v2_auto_pause_duration=cdk.Duration.minutes(10),
            vpc=self.vpc, vpc_subnets=private, security_groups=[db_sg],
            default_database_name=DB_NAME,
            credentials=rds.Credentials.from_generated_secret("pvadmin"),
            iam_authentication=True, storage_encrypted=True, deletion_protection=True,
            backup=rds.BackupProps(retention=cdk.Duration.days(7)),
            removal_policy=cdk.RemovalPolicy.SNAPSHOT,
        )
        self.db_host = self.cluster.cluster_endpoint.hostname
        secret = self.cluster.secret

        # ---------- jobs ----------
        jobs = ecs.Cluster(self, "Jobs", vpc=self.vpc)
        log_group = logs.LogGroup(self, "JobLogs", retention=logs.RetentionDays.THREE_MONTHS,
                                  removal_policy=cdk.RemovalPolicy.DESTROY)
        arm = ecs.RuntimePlatform(cpu_architecture=ecs.CpuArchitecture.ARM64,
                                  operating_system_family=ecs.OperatingSystemFamily.LINUX)
        stack = cdk.Stack.of(self)

        def job_task(name, job, cpu=1024, memory=2048):
            td = ecs.FargateTaskDefinition(self, f"{name}Task", cpu=cpu, memory_limit_mib=memory, runtime_platform=arm)
            td.add_container(
                "job", image=ecs.ContainerImage.from_registry(JOBS_IMAGE),
                entry_point=["sh", "-c", BOOT], command=[job],
                logging=ecs.LogDrivers.aws_logs(stream_prefix=name.lower(), log_group=log_group),
                environment={"PV_TARBALL": repo_tarball, "PV_MONTHLY_BUDGET": "10", "PV_ANTHROPIC_PARAM": ANTHROPIC_PARAM,
                             "PV_SITES_PATH": SITES_PATH, "PV_API_DB_USER": API_DB_USER,
                             "PYTHONUNBUFFERED": "1"},
                secrets={"DB_SECRET": ecs.Secret.from_secrets_manager(secret)},
            )
            role = td.task_role
            role.add_to_principal_policy(iam.PolicyStatement(
                actions=["ssm:GetParameter"],
                resources=[f"arn:{stack.partition}:ssm:{stack.region}:{stack.account}:parameter{ANTHROPIC_PARAM}"]))
            role.add_to_principal_policy(iam.PolicyStatement(
                actions=["ssm:GetParametersByPath"],
                resources=[f"arn:{stack.partition}:ssm:{stack.region}:{stack.account}:parameter{SITES_PATH}"]))
            role.add_to_principal_policy(iam.PolicyStatement(
                actions=["cloudfront:CreateInvalidation", "cloudfront:GetInvalidation"],
                resources=[f"arn:{stack.partition}:cloudfront::{stack.account}:distribution/*"]))
            return td

        daily = job_task("Daily", "daily")
        weekly = job_task("Weekly", "weekly", cpu=2048, memory=4096)

        # The one-time copy from Supabase: pg_dump/psql from the official postgres image, script in infra/jobs/migrate.sh.
        copy = ecs.FargateTaskDefinition(self, "CopyTask", cpu=1024, memory_limit_mib=2048, runtime_platform=arm)
        supabase = ssm.StringParameter.from_secure_string_parameter_attributes(
            self, "SupabaseUrl", parameter_name=SUPABASE_PARAM)
        copy.add_container(
            "copy", image=ecs.ContainerImage.from_registry(COPY_IMAGE),
            entry_point=["sh", "-c", (REPO / "infra" / "jobs" / "migrate.sh").read_text()],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="copy", log_group=log_group),
            environment={"PGSSLMODE": "require", "PGCONNECT_TIMEOUT": "60", "PV_API_DB_USER": API_DB_USER},
            secrets={"SOURCE_URL": ecs.Secret.from_ssm_parameter(supabase),
                     "PGHOST": ecs.Secret.from_secrets_manager(secret, "host"),
                     "PGPORT": ecs.Secret.from_secrets_manager(secret, "port"),
                     "PGUSER": ecs.Secret.from_secrets_manager(secret, "username"),
                     "PGPASSWORD": ecs.Secret.from_secrets_manager(secret, "password"),
                     "PGDATABASE": ecs.Secret.from_secrets_manager(secret, "dbname")},
        )

        for name, td, cron in (("Daily", daily, scheduler.ScheduleExpression.cron(minute="17", hour="10")),
                               ("Weekly", weekly, scheduler.ScheduleExpression.cron(minute="41", hour="9",
                                                                                     week_day="MON"))):
            scheduler.Schedule(
                self, f"{name}Schedule", schedule=cron,
                description=f"PolitiViews {name.lower()} update",
                target=targets.EcsRunFargateTask(
                    cluster=jobs, task_definition=td, assign_public_ip=True, security_groups=[jobs_sg],
                    vpc_subnets=public, retry_attempts=0))

        out = {
            "JobsCluster": jobs.cluster_name,
            "DailyTaskArn": daily.task_definition_arn,
            "WeeklyTaskArn": weekly.task_definition_arn,
            "CopyTaskArn": copy.task_definition_arn,
            "JobsSubnets": ",".join(s.subnet_id for s in self.vpc.public_subnets),
            "JobsSecurityGroup": jobs_sg.security_group_id,
            "JobLogGroup": log_group.log_group_name,
            "DbEndpoint": self.db_host,
            "DbSecretArn": secret.secret_arn,
        }
        for k, v in out.items():
            cdk.CfnOutput(self, f"Out{k}", key=k, value=v)
