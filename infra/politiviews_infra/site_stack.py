"""One copy of the PolitiViews website: a private S3 bucket served through CloudFront.

- The bucket is never public. CloudFront reads it through Origin Access Control (OAC).
- CloudFront compresses the page (the 1.7 MB index.html shrinks a lot) and forces HTTPS.
- With a domain: a certificate (ACM, checked through DNS) and Route 53 records (IPv4 + IPv6).
- The read API at /api/*: a Lambda function only CloudFront can call. CloudFront keeps each answer until the
  next deploy clears the cache, so the database is asked once per answer per update (see api.py).
- Phase 2 (editing.py): readers' flags and editor tools, photos at /media/*, approvals and photos at /api/site.
- A role that only GitHub Actions in this repository's matching GitHub environment can use. It can upload
  to this one bucket and clear this one distribution's cache, and nothing else.
"""
import aws_cdk as cdk
from aws_cdk import (
    aws_certificatemanager as acm,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_iam as iam,
    aws_route53 as route53,
    aws_route53_targets as targets,
    aws_s3 as s3,
    aws_ssm as ssm,
)
from constructs import Construct

from .api import ReadApi
from .editing import Editing
from .github_stack import github_provider_arn


class SiteStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, env_name: str, github_subject: str, github_environment: str,
                 domain_names: list, data, hosted_zone_id: str = "", zone_name: str = "", **kw):
        super().__init__(scope, cid, **kw)
        prod = env_name == "production"

        bucket = s3.Bucket(
            self, "SiteBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            versioned=prod,  # production keeps earlier versions of each file, so a bad deploy can be rolled back
            lifecycle_rules=[s3.LifecycleRule(noncurrent_version_expiration=cdk.Duration.days(30))] if prod else None,
            removal_policy=cdk.RemovalPolicy.RETAIN if prod else cdk.RemovalPolicy.DESTROY,
            auto_delete_objects=not prod,
        )

        zone = cert = None
        if domain_names:
            zone = route53.HostedZone.from_hosted_zone_attributes(
                self, "Zone", hosted_zone_id=hosted_zone_id, zone_name=zone_name)
            cert = acm.Certificate(
                self, "Cert", domain_name=domain_names[0],
                subject_alternative_names=domain_names[1:] or None,
                validation=acm.CertificateValidation.from_dns(zone))

        headers = cloudfront.ResponseHeadersPolicy(
            self, "Headers",
            comment=f"PolitiViews {env_name} security headers",
            security_headers_behavior=cloudfront.ResponseSecurityHeadersBehavior(
                content_type_options=cloudfront.ResponseHeadersContentTypeOptions(override=True),
                frame_options=cloudfront.ResponseHeadersFrameOptions(
                    frame_option=cloudfront.HeadersFrameOption.SAMEORIGIN, override=True),
                referrer_policy=cloudfront.ResponseHeadersReferrerPolicy(
                    referrer_policy=cloudfront.HeadersReferrerPolicy.STRICT_ORIGIN_WHEN_CROSS_ORIGIN, override=True),
                strict_transport_security=cloudfront.ResponseHeadersStrictTransportSecurity(
                    access_control_max_age=cdk.Duration.days(365), include_subdomains=False, override=True),
            ),
            # Keep previews out of search engines; the public site stays indexable.
            custom_headers_behavior=None if prod else cloudfront.ResponseCustomHeadersBehavior(custom_headers=[
                cloudfront.ResponseCustomHeader(header="X-Robots-Tag", value="noindex, nofollow", override=True)]),
        )

        api = ReadApi(self, "Api", env_name=env_name, data=data)
        # API answers stay cached until a deploy clears them (the Lambda asks for that with s-maxage). Nothing from
        # the visitor's request is part of the cache key except the path, so every visitor shares the same answers.
        api_cache = cloudfront.CachePolicy(
            self, "ApiCache",
            comment=f"PolitiViews {env_name} API: cached until the next deploy clears it",
            default_ttl=cdk.Duration.days(1), min_ttl=cdk.Duration.seconds(0), max_ttl=cdk.Duration.days(365),
            enable_accept_encoding_gzip=True, enable_accept_encoding_brotli=True,
            header_behavior=cloudfront.CacheHeaderBehavior.none(),
            cookie_behavior=cloudfront.CacheCookieBehavior.none(),
            query_string_behavior=cloudfront.CacheQueryStringBehavior.none(),
        )

        edit = Editing(self, "Edit", env_name=env_name, api_cache=api_cache, headers=headers)

        dist = cloudfront.Distribution(
            self, "Site",
            comment=f"PolitiViews {env_name}",
            default_root_object="index.html",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD,
                compress=True,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                response_headers_policy=headers,
            ),
            additional_behaviors={**edit.behaviors, "/api/*": cloudfront.BehaviorOptions(
                origin=origins.FunctionUrlOrigin.with_origin_access_control(api.url, read_timeout=cdk.Duration.seconds(60)),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD,
                compress=True,
                cache_policy=api_cache,
                response_headers_policy=headers,
            )},
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,  # North America and Europe edges: the cheapest tier
            http_version=cloudfront.HttpVersion.HTTP2_AND_3,
            # Only applies with your own certificate; CloudFront's default address has a fixed policy.
            minimum_protocol_version=cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021 if cert else None,
            domain_names=domain_names or None,
            certificate=cert,
        )

        if zone:
            for i, name in enumerate(domain_names):
                rec = name[: -len(zone_name)].rstrip(".") or None  # None = the bare domain
                target = route53.RecordTarget.from_alias(targets.CloudFrontTarget(dist))
                route53.ARecord(self, f"A{i}", zone=zone, record_name=rec, target=target)
                route53.AaaaRecord(self, f"AAAA{i}", zone=zone, record_name=rec, target=target)

        # Only this repository's GitHub environment can use the deploy role. GitHub names the repository with its
        # permanent ID numbers (repo:OWNER@ID/REPO@ID), so a renamed or re-created repository can't take over.
        role = iam.Role(
            self, "GitHubDeployRole",
            description=f"GitHub Actions deploys the PolitiViews {env_name} site",
            max_session_duration=cdk.Duration.hours(1),
            assumed_by=iam.WebIdentityPrincipal(github_provider_arn(self), conditions={
                "StringEquals": {
                    "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                    "token.actions.githubusercontent.com:sub": f"{github_subject}:environment:{github_environment}",
                },
            }),
        )
        role.add_to_policy(iam.PolicyStatement(actions=["s3:ListBucket"], resources=[bucket.bucket_arn]))
        role.add_to_policy(iam.PolicyStatement(actions=["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                                               resources=[bucket.arn_for_objects("*")]))
        if prod:
            # Two one-time workflows copy a GitHub secret into AWS without printing it: "Copy the database address
            # to AWS" (DATABASE_URL, for the Supabase-to-Aurora copy) and "Copy the Claude API key to AWS"
            # (ANTHROPIC_API_KEY, for the nightly AI steps). Only these two parameters, and only from main.
            from .data_stack import ANTHROPIC_PARAM, SUPABASE_PARAM
            role.add_to_policy(iam.PolicyStatement(
                actions=["ssm:PutParameter"],
                resources=[f"arn:{cdk.Aws.PARTITION}:ssm:{cdk.Aws.REGION}:{cdk.Aws.ACCOUNT_ID}:parameter{n}"
                           for n in (SUPABASE_PARAM, ANTHROPIC_PARAM)]))
        role.add_to_policy(iam.PolicyStatement(
            actions=["cloudfront:CreateInvalidation", "cloudfront:GetInvalidation"],
            resources=[f"arn:{cdk.Aws.PARTITION}:cloudfront::{cdk.Aws.ACCOUNT_ID}:distribution/{dist.distribution_id}"]))

        url = f"https://{domain_names[0]}" if domain_names else f"https://{dist.distribution_domain_name}"
        from .data_stack import SITES_PATH
        edit.finish(dist, [f"https://{d}" for d in domain_names] + [f"https://{dist.distribution_domain_name}"],
                    SITES_PATH)
        # The deploy workflow reads the phase 2 settings (IDs and addresses, no secrets) to put them in the page.
        role.add_to_policy(iam.PolicyStatement(actions=["ssm:GetParameter"],
                                               resources=[edit.config_param.parameter_arn]))
        # These four values go into the GitHub environment as variables (see infra/README.md).
        cdk.CfnOutput(self, "AwsRoleArn", value=role.role_arn, description="GitHub variable AWS_ROLE_ARN")
        cdk.CfnOutput(self, "SiteBucketName", value=bucket.bucket_name, description="GitHub variable SITE_BUCKET")
        cdk.CfnOutput(self, "DistributionId", value=dist.distribution_id, description="GitHub variable DISTRIBUTION_ID")
        # The nightly job (data stack) finds each site here, to clear its cache and load the API answers.
        ssm.StringParameter(self, "SiteDistributionId", parameter_name=f"{SITES_PATH}/{env_name}/distribution-id",
                            string_value=dist.distribution_id)
        ssm.StringParameter(self, "SiteUrl", parameter_name=f"{SITES_PATH}/{env_name}/url", string_value=url)
        cdk.CfnOutput(self, "ApiFunctionName", value=api.function.function_name,
                      description="Lambda behind /api/* (its logs are in CloudWatch under this name)")
        cdk.CfnOutput(self, "SiteAddress", value=url, description="GitHub variable SITE_URL")
