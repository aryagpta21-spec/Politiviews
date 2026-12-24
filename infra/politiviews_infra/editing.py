"""Readers' flags and editor tools for one copy of the site (staging and production each get their own).

- DynamoDB table (pay per request; point-in-time recovery; production's is kept even if the stack is deleted).
- Photos bucket, served by the site's CloudFront at /media/*. Editors upload with a short-lived presigned POST.
- GET /api/site: a small Lambda (not in the VPC, so it never wakes Aurora) behind CloudFront, cached like the read API.
- GET /api/hit: counts page views and daily visitors (no cookies; see edit_handlers.hit_handler), never cached.
- Admins: a Cognito group "admins" whose members get the admin role, which may also call the admin function URL
  (the #admin page: visitors, AI spending, position groups). The admin function reaches Aurora through the admin
  database function in the private network (api.py, AdminDb).
- Two Lambda function URLs that require AWS-signed requests (AWS_IAM):
    flags   any visitor, signed with a Cognito guest identity (identity pool, unauthenticated role)
    editor  editors only, signed with a Cognito user-pool sign-in (identity pool, authenticated role)
- Cognito user pool for editors: invite-only (an admin creates each account; nobody can sign up), email sign-in.
- Cognito identity pool: turns a guest visit or an editor sign-in into short-lived AWS credentials for exactly one
  of the two roles above. Guests use the basic flow because the enhanced flow's built-in limits for guests leave out
  Lambda; both roles only trust this identity pool, and the guest role can only invoke the flags function.
The browser gets the IDs it needs from a small config the deploy workflow puts in the page (SSM <sites>/<env>/edit).
"""
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import (
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_cognito as cognito,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_s3 as s3,
    aws_ssm as ssm,
)
from constructs import Construct

SRC = Path(__file__).resolve().parents[2] / "infra" / "edit"


class Editing(Construct):
    """Create with Editing(...), add `behaviors` to the distribution, then call finish(dist, ...)."""

    def __init__(self, scope: Construct, cid: str, *, env_name: str, api_cache, headers):
        super().__init__(scope, cid)
        self.env_name = env_name
        prod = env_name == "production"
        keep = cdk.RemovalPolicy.RETAIN if prod else cdk.RemovalPolicy.DESTROY

        self.table = dynamodb.TableV2(
            self, "Table", partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing=dynamodb.Billing.on_demand(), time_to_live_attribute="ttl",
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True),
            deletion_protection=prod, removal_policy=keep)

        self.media = s3.Bucket(
            self, "Media", block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED, enforce_ssl=True,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED, removal_policy=keep,
            auto_delete_objects=not prod,
            # The browser posts the photo straight to S3. Only a presigned form from the editor function is accepted,
            # so allowing any origin here doesn't let anyone else upload.
            cors=[s3.CorsRule(allowed_methods=[s3.HttpMethods.POST], allowed_origins=["*"], allowed_headers=["*"],
                              max_age=3000)])

        code = lambda_.Code.from_asset(str(SRC), exclude=["__pycache__", "*.pyc"])

        def fn(name, handler, desc, timeout=10, **env):
            f = lambda_.Function(
                self, name, runtime=lambda_.Runtime.PYTHON_3_12, architecture=lambda_.Architecture.ARM_64,
                handler=f"edit_handlers.{handler}", code=code, memory_size=256, timeout=cdk.Duration.seconds(timeout),
                description=f"PolitiViews {env_name}: {desc}",
                environment={"PV_TABLE": self.table.table_name, **env},
                log_group=logs.LogGroup(self, f"{name}Logs", retention=logs.RetentionDays.THREE_MONTHS,
                                        removal_policy=cdk.RemovalPolicy.DESTROY))
            return f

        self.site_fn = fn("SiteApi", "site_handler", "photos and approvals for /api/site")
        hits_fn = fn("Hits", "hit_handler", "page views and daily visitors for /api/hit")
        self.table.grant_read_write_data(hits_fn)
        hits_url = hits_fn.add_function_url(auth_type=lambda_.FunctionUrlAuthType.AWS_IAM)
        # The visitor's address and browser go to the counter (hashed with a daily random value, never stored).
        hit_headers = cloudfront.OriginRequestPolicy(
            self, "HitHeaders", comment=f"PolitiViews {env_name}: /api/hit",
            header_behavior=cloudfront.OriginRequestHeaderBehavior.allow_list(
                "CloudFront-Viewer-Address", "User-Agent"),
            query_string_behavior=cloudfront.OriginRequestQueryStringBehavior.none(),
            cookie_behavior=cloudfront.OriginRequestCookieBehavior.none())
        self.table.grant_read_data(self.site_fn)
        site_url = self.site_fn.add_function_url(auth_type=lambda_.FunctionUrlAuthType.AWS_IAM)

        # Goes in the distribution's additional_behaviors (before "/api/*", which CloudFront matches after it).
        self.behaviors = {
            "/api/site": cloudfront.BehaviorOptions(
                origin=origins.FunctionUrlOrigin.with_origin_access_control(site_url),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD, compress=True,
                cache_policy=api_cache, response_headers_policy=headers),
            "/api/hit": cloudfront.BehaviorOptions(
                origin=origins.FunctionUrlOrigin.with_origin_access_control(hits_url),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD,
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED, origin_request_policy=hit_headers,
                response_headers_policy=headers),
            "/media/*": cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(self.media),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD, compress=True,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED, response_headers_policy=headers),
        }
        self._fn = fn

    def finish(self, dist, site_origins: list, ssm_path: str, admin_db=None):
        stack = cdk.Stack.of(self)
        env_name = self.env_name

        flag_fn = self._fn("Flags", "flag_handler", "readers' flags (guest-signed)")
        self.table.grant_read_write_data(flag_fn)
        editor_fn = self._fn("Editor", "editor_handler", "review tools (editors only)",
                             PV_MEDIA_BUCKET=self.media.bucket_name, PV_DISTRIBUTION_ID=dist.distribution_id)
        self.table.grant_read_write_data(editor_fn)
        self.media.grant_put(editor_fn, "photos/*")
        editor_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudfront:CreateInvalidation"],
            resources=[f"arn:{stack.partition}:cloudfront::{stack.account}:distribution/{dist.distribution_id}"]))

        cors = lambda_.FunctionUrlCorsOptions(
            allowed_origins=site_origins,
            allowed_methods=[lambda_.HttpMethod.GET, lambda_.HttpMethod.POST],
            allowed_headers=["authorization", "content-type", "x-amz-date", "x-amz-security-token",
                             "x-amz-content-sha256"],
            max_age=cdk.Duration.hours(1))
        flag_url = flag_fn.add_function_url(auth_type=lambda_.FunctionUrlAuthType.AWS_IAM, cors=cors)
        editor_url = editor_fn.add_function_url(auth_type=lambda_.FunctionUrlAuthType.AWS_IAM, cors=cors)

        admin_fn = self._fn("Admin", "admin_handler", "admin page (admins only)", timeout=45,
                            PV_DISTRIBUTION_ID=dist.distribution_id,
                            PV_ADMIN_DB_FN=admin_db.function_name if admin_db else "")
        self.table.grant_read_write_data(admin_fn)
        if admin_db:
            admin_db.grant_invoke(admin_fn)
        admin_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudfront:CreateInvalidation"],
            resources=[f"arn:{stack.partition}:cloudfront::{stack.account}:distribution/{dist.distribution_id}"]))
        admin_url = admin_fn.add_function_url(auth_type=lambda_.FunctionUrlAuthType.AWS_IAM, cors=cors)

        # ----- editors: invite-only user pool -----
        pool = cognito.UserPool(
            self, "Editors", user_pool_name=f"politiviews-{env_name}-editors",
            self_sign_up_enabled=False, sign_in_aliases=cognito.SignInAliases(email=True),
            sign_in_case_sensitive=False, auto_verify=cognito.AutoVerifiedAttrs(email=True),
            password_policy=cognito.PasswordPolicy(min_length=12, require_symbols=False),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            mfa=cognito.Mfa.OPTIONAL, mfa_second_factor=cognito.MfaSecondFactor(sms=False, otp=True),
            user_invitation=cognito.UserInvitationConfig(
                email_subject="You're invited to edit PolitiViews",
                email_body="You've been added as a PolitiViews editor. Sign in on the site's Review page "
                           f"({site_origins[0]}/#review) with this email and the temporary password "
                           "{####} (your username is {username}). You'll choose your own password."),
            removal_policy=cdk.RemovalPolicy.RETAIN if env_name == "production" else cdk.RemovalPolicy.DESTROY)
        client = pool.add_client(
            "Site", generate_secret=False, prevent_user_existence_errors=True,
            auth_flows=cognito.AuthFlow(user_password=True, user_srp=True),
            id_token_validity=cdk.Duration.hours(1), access_token_validity=cdk.Duration.hours(1),
            refresh_token_validity=cdk.Duration.days(7))

        # ----- identity pool: guest and editor credentials -----
        ipool = cognito.CfnIdentityPool(
            self, "Identities", identity_pool_name=f"politiviews_{env_name}",
            allow_unauthenticated_identities=True, allow_classic_flow=True,
            cognito_identity_providers=[cognito.CfnIdentityPool.CognitoIdentityProviderProperty(
                client_id=client.user_pool_client_id, provider_name=pool.user_pool_provider_name,
                server_side_token_check=True)])

        def role(name, amr, desc):
            return iam.Role(self, name, description=desc, max_session_duration=cdk.Duration.hours(1),
                            assumed_by=iam.FederatedPrincipal(
                                "cognito-identity.amazonaws.com",
                                {"StringEquals": {"cognito-identity.amazonaws.com:aud": ipool.ref},
                                 "ForAnyValue:StringLike": {"cognito-identity.amazonaws.com:amr": amr}},
                                "sts:AssumeRoleWithWebIdentity"))

        guest = role("GuestRole", "unauthenticated", f"PolitiViews {env_name} visitors: send a flag")
        editor = role("EditorRole", "authenticated", f"PolitiViews {env_name} editors: review tools")
        admin = role("AdminRole", "authenticated", f"PolitiViews {env_name} admins: review tools and admin page")

        def may_call(r, f):
            r.add_to_policy(iam.PolicyStatement(
                actions=["lambda:InvokeFunctionUrl"], resources=[f.function_arn],
                conditions={"StringEquals": {"lambda:FunctionUrlAuthType": "AWS_IAM"}}))
            r.add_to_policy(iam.PolicyStatement(
                actions=["lambda:InvokeFunction"], resources=[f.function_arn],
                conditions={"Bool": {"lambda:InvokedViaFunctionUrl": "true"}}))

        may_call(guest, flag_fn)
        may_call(editor, flag_fn)
        may_call(editor, editor_fn)
        for f in (flag_fn, editor_fn, admin_fn):
            may_call(admin, f)
        # Members of this group get the admin role when they sign in (the identity pool reads the group from the
        # sign-in token); everyone else signed in gets the editor role.
        cognito.CfnUserPoolGroup(self, "Admins", user_pool_id=pool.user_pool_id, group_name="admins",
                                 description="PolitiViews admins (infra/add-admin.sh)", precedence=1,
                                 role_arn=admin.role_arn)
        cognito.CfnIdentityPoolRoleAttachment(self, "Roles", identity_pool_id=ipool.ref,
                                              roles={"unauthenticated": guest.role_arn,
                                                     "authenticated": editor.role_arn},
                                              role_mappings={"editors": cognito.CfnIdentityPoolRoleAttachment.RoleMappingProperty(
                                                  type="Token", ambiguous_role_resolution="AuthenticatedRole",
                                                  identity_provider=f"{pool.user_pool_provider_name}:{client.user_pool_client_id}")})

        config = {"region": stack.region, "identityPoolId": ipool.ref, "guestRoleArn": guest.role_arn,
                  "userPoolId": pool.user_pool_id, "clientId": client.user_pool_client_id,
                  "flagUrl": flag_url.url, "editorUrl": editor_url.url, "adminUrl": admin_url.url}
        self.config_param = ssm.StringParameter(
            self, "Config", parameter_name=f"{ssm_path}/{env_name}/edit",
            string_value=stack.to_json_string(config),
            description="Editing settings the deploy workflow puts in the page (no secrets)")
        cdk.CfnOutput(stack, "EditorsUserPoolId", value=pool.user_pool_id,
                      description="Add editors to this user pool with infra/add-editor.sh")
        cdk.CfnOutput(stack, "EditTableName", value=self.table.table_name)
        return config
