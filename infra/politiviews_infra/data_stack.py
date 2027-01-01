"""PolitiViews data: the database and the jobs that fill it.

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
  plus one-off runs with infra/run-job.sh: setup (fill an empty database), refresh, test-alert.
- A private S3 bucket keeps the GovInfo bill files between nightly runs, so only changed files are downloaded and
  only changed bills reprocessed (pipeline/politiviews/bulkcache.py). Reached through a free S3 gateway endpoint.
- Failure alerts: an SNS topic gets a message when a job stops with an error or can't start, or when a schedule
  can't launch its job. Subscribe your email to it once (infra/README.md); the address isn't kept in this
  public repository.
"""

import aws_cdk as cdk
from aws_cdk import (
    aws_ec2 as ec2,
    aws_cloudwatch as cw,
    aws_cloudwatch_actions as cw_actions,
    aws_ecs as ecs,
    aws_events as events,
    aws_events_targets as events_targets,
    aws_iam as iam,
    aws_logs as logs,
    aws_rds as rds,
    aws_s3 as s3,
    aws_sns as sns,
    aws_scheduler as scheduler,
    aws_scheduler_targets as targets,
)
from constructs import Construct

DB_NAME = "politiviews"
API_DB_USER = "pv_api"
ADMIN_DB_USER = "pv_admin"      # the admin page: reads everything, writes only the position-group tables
ANTHROPIC_PARAM = "/politiviews/anthropic-api-key"    # optional: without it, no new AI summaries or groups
SITES_PATH = "/politiviews/sites"                     # each site stack writes its distribution ID and address here
JOBS_IMAGE = "public.ecr.aws/docker/library/python:3.12-slim"

# Download the repository and run the job runner. "$0" is the job name given as the container command, and "$@" any
# extra arguments (such as --full-scan, or --people r,aoc for the weekly job).
BOOT = (
    "set -e; "
    "python -c \"import io,os,tarfile,urllib.request; "
    "tarfile.open(fileobj=io.BytesIO(urllib.request.urlopen(os.environ['PV_TARBALL'],timeout=120).read()))"
    ".extractall('/app',filter='data')\"; "
    "cd /app/*/ && pip install --quiet --no-cache-dir --disable-pip-version-check -r requirements.txt boto3 "
    "&& exec python infra/jobs/run.py \"$0\" \"$@\""
)


class DataStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, repo_tarball: str, github_subject: str = "", **kw):
        super().__init__(scope, cid, **kw)

        self.vpc = ec2.Vpc(
            self, "Vpc", max_azs=2, nat_gateways=0, restrict_default_security_group=True,
            subnet_configuration=[
                ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24),
                ec2.SubnetConfiguration(name="private", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=24),
            ])
        private = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED)
        public = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC)
        # Free: the jobs reach S3 (the bill-file cache) without going out to the internet.
        self.vpc.add_gateway_endpoint("S3", service=ec2.GatewayVpcEndpointAwsService.S3, subnets=[public])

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

        # GovInfo bill files kept between nightly runs (about 230 MB, under a cent a month), and the weekly job's
        # downloaded documents (one archive). Only a cache: anything
        # missing is downloaded again, so files untouched for 60 days are dropped.
        cache = s3.Bucket(
            self, "JobsCache", block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED, enforce_ssl=True,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            lifecycle_rules=[s3.LifecycleRule(expiration=cdk.Duration.days(60))],
            removal_policy=cdk.RemovalPolicy.RETAIN)

        def job_task(name, job, cpu=1024, memory=2048, use_cache=False):
            td = ecs.FargateTaskDefinition(self, f"{name}Task", cpu=cpu, memory_limit_mib=memory, runtime_platform=arm)
            td.add_container(
                "job", image=ecs.ContainerImage.from_registry(JOBS_IMAGE),
                entry_point=["sh", "-c", BOOT], command=[job],
                logging=ecs.LogDrivers.aws_logs(stream_prefix=name.lower(), log_group=log_group),
                environment={"PV_TARBALL": repo_tarball, "PV_MONTHLY_BUDGET": "10", "PV_ANTHROPIC_PARAM": ANTHROPIC_PARAM,
                             "PV_SITES_PATH": SITES_PATH, "PV_API_DB_USER": API_DB_USER, "PV_ADMIN_DB_USER": ADMIN_DB_USER,
                             "PIP_ROOT_USER_ACTION": "ignore", "PYTHONUNBUFFERED": "1",
                             **({"PV_CACHE_BUCKET": cache.bucket_name} if use_cache else {})},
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
            if use_cache:
                cache.grant_read_write(role)
            return td

        daily = job_task("Daily", "daily", use_cache=True)
        weekly = job_task("Weekly", "weekly", cpu=2048, memory=4096, use_cache=True)   # keeps its downloads too

        for name, td, cron in (("Daily", daily, scheduler.ScheduleExpression.cron(minute="17", hour="10")),
                               ("Weekly", weekly, scheduler.ScheduleExpression.cron(minute="41", hour="9",
                                                                                     week_day="MON"))):
            scheduler.Schedule(
                self, f"{name}Schedule", schedule=cron,
                description=f"PolitiViews {name.lower()} update",
                target=targets.EcsRunFargateTask(
                    cluster=jobs, task_definition=td, assign_public_ip=True, security_groups=[jobs_sg],
                    vpc_subnets=public, retry_attempts=0))

        # ---------- running jobs from GitHub (the "Run a job" workflow) ----------
        # Only workflow jobs in the production GitHub environment (main branch) can use this role. It can start the
        # nightly and weekly tasks, see whether they finished, and read their logs: nothing else.
        if github_subject:
            from .github_stack import github_provider_arn
            runner = iam.Role(
                self, "GitHubJobs", role_name="politiviews-github-jobs", max_session_duration=cdk.Duration.hours(3),
                description="GitHub Actions (production environment): start PolitiViews jobs and read their logs",
                assumed_by=iam.WebIdentityPrincipal(github_provider_arn(self), {"StringEquals": {
                    "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                    "token.actions.githubusercontent.com:sub": f"{github_subject}:environment:production"}}))
            runner.add_to_policy(iam.PolicyStatement(
                actions=["cloudformation:DescribeStacks"], resources=[stack.stack_id]))
            runner.add_to_policy(iam.PolicyStatement(
                actions=["ecs:RunTask"],
                resources=[f"arn:{stack.partition}:ecs:{stack.region}:{stack.account}:task-definition/{td.family}:*"
                           for td in (daily, weekly)],
                conditions={"ArnEquals": {"ecs:cluster": jobs.cluster_arn}}))
            runner.add_to_policy(iam.PolicyStatement(
                actions=["ecs:DescribeTasks"],
                resources=[f"arn:{stack.partition}:ecs:{stack.region}:{stack.account}:task/{jobs.cluster_name}/*"]))
            runner.add_to_policy(iam.PolicyStatement(
                actions=["iam:PassRole"],
                resources=[r.role_arn for td in (daily, weekly) for r in (td.task_role, td.execution_role)],
                conditions={"StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}}))
            runner.add_to_policy(iam.PolicyStatement(
                actions=["logs:DescribeLogStreams", "logs:GetLogEvents", "logs:FilterLogEvents"],
                resources=[log_group.log_group_arn, f"{log_group.log_group_arn}:*"]))

        # ---------- failure alerts ----------
        alerts = sns.Topic(self, "JobAlerts", display_name="PolitiViews jobs")
        alerts.add_to_resource_policy(iam.PolicyStatement(
            actions=["sns:Publish"], resources=[alerts.topic_arn],
            principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
            conditions={"StringEquals": {"aws:SourceAccount": stack.account}}))
        logs_link = (f"https://console.aws.amazon.com/cloudwatch/home?region={stack.region}"
                     f"#logsV2:log-groups/log-group/{log_group.log_group_name}")
        # Any job in the cluster (nightly, weekly, or one started with run-job.sh) that exits with an error or
        # can't start. Messages carry no secrets.
        events.Rule(
            self, "JobFailed", description="PolitiViews job stopped with an error",
            event_pattern=events.EventPattern(
                source=["aws.ecs"], detail_type=["ECS Task State Change"],
                detail={"clusterArn": [jobs.cluster_arn], "lastStatus": ["STOPPED"],
                        "$or": [{"containers": {"exitCode": [{"anything-but": 0}]}},
                                {"stopCode": ["TaskFailedToStart"]}]}),
            targets=[events_targets.SnsTopic(alerts, message=events.RuleTargetInput.from_multiline_text(
                f"A PolitiViews job failed at {events.EventField.time}.\n\n"
                f"Job: {events.EventField.from_path('$.detail.group')}\n"
                f"Exit code: {events.EventField.from_path('$.detail.containers[0].exitCode')}\n"
                f"Reason: {events.EventField.from_path('$.detail.stoppedReason')}\n\n"
                "To see what happened, run this in AWS CloudShell:  cd ~/politiviews && infra/run-job.sh last\n"
                f"Or open the job logs: {logs_link}\n"))])
        # A schedule that couldn't even launch its job (e.g. a permission or capacity problem).
        cw.Alarm(
            self, "ScheduleFailed", alarm_description="A PolitiViews schedule couldn't start its job. "
            "Check EventBridge Scheduler in the AWS console, then run the job with infra/run-job.sh.",
            metric=cw.Metric(namespace="AWS/Scheduler", metric_name="TargetErrorCount",
                             dimensions_map={"ScheduleGroup": "default"}, statistic="Sum",
                             period=cdk.Duration.hours(1)),
            threshold=0, comparison_operator=cw.ComparisonOperator.GREATER_THAN_THRESHOLD, evaluation_periods=1,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(cw_actions.SnsAction(alerts))

        out = {
            "JobsCluster": jobs.cluster_name,
            "DailyTaskArn": daily.task_definition_arn,
            "WeeklyTaskArn": weekly.task_definition_arn,
            "JobsSubnets": ",".join(s.subnet_id for s in self.vpc.public_subnets),
            "JobsSecurityGroup": jobs_sg.security_group_id,
            "JobLogGroup": log_group.log_group_name,
            "DbEndpoint": self.db_host,
            "DbSecretArn": secret.secret_arn,
            "AlertTopicArn": alerts.topic_arn,
            "CacheBucket": cache.bucket_name,
        }
        for k, v in out.items():
            cdk.CfnOutput(self, f"Out{k}", key=k, value=v)
