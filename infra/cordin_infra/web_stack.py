"""WebStack: the browser app at its own address (app.cordin.tech).

CloudFront serves the built files from a private bucket, and passes `/v1/*` and `/auth/*`
to the hosted API. The browser therefore sees one origin: the session cookie and the CSRF
token work as they do on the API itself, and nothing needs cross-origin access.
"""

from pathlib import Path
from typing import Any, Final

import aws_cdk as cdk
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3_deployment
from constructs import Construct

from cordin_infra.config import StageConfig

# The paths the API answers. Everything else is the app.
API_PATHS: Final = ("/v1/*", "/auth/*")
# The longest CloudFront waits between two pieces of a response without a quota increase.
# The API sends something at least every 30 seconds on a quiet stream (ADR-0017).
ORIGIN_READ_SECONDS: Final = 60
CONTENT_SECURITY_POLICY: Final = (
    "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
    "object-src 'none'"
)
# The app routes in the browser, so every address without a file name is the app's page.
# A CloudFront error page would also rewrite the API's own 404s.
_APP_ROUTES: Final = """
function handler(event) {
  var request = event.request;
  if (request.uri.indexOf('.') === -1) {
    request.uri = '/index.html';
  }
  return request;
}
"""


class WebStack(cdk.Stack):
    def __init__(
        self,
        scope: Construct,
        cid: str,
        *,
        stage: StageConfig,
        certificate: acm.ICertificate,
        site: Path,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, cid, **kwargs)
        host, api_host = stage.app_host, stage.public_host
        if host is None or api_host is None:
            raise ValueError("the app needs its own address and the API's")

        bucket = s3.Bucket(
            self,
            "Files",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )
        headers = cloudfront.ResponseHeadersPolicy(
            self,
            "SecurityHeaders",
            security_headers_behavior=cloudfront.ResponseSecurityHeadersBehavior(
                content_security_policy=cloudfront.ResponseHeadersContentSecurityPolicy(
                    content_security_policy=CONTENT_SECURITY_POLICY, override=True
                ),
                content_type_options=cloudfront.ResponseHeadersContentTypeOptions(override=True),
                frame_options=cloudfront.ResponseHeadersFrameOptions(
                    frame_option=cloudfront.HeadersFrameOption.DENY, override=True
                ),
                referrer_policy=cloudfront.ResponseHeadersReferrerPolicy(
                    referrer_policy=cloudfront.HeadersReferrerPolicy.NO_REFERRER, override=True
                ),
                strict_transport_security=cloudfront.ResponseHeadersStrictTransportSecurity(
                    access_control_max_age=cdk.Duration.days(365),
                    include_subdomains=True,
                    override=True,
                ),
            ),
        )
        app_routes = cloudfront.Function(
            self,
            "AppRoutes",
            runtime=cloudfront.FunctionRuntime.JS_2_0,
            code=cloudfront.FunctionCode.from_inline(_APP_ROUTES),
        )
        api = cloudfront.BehaviorOptions(
            origin=origins.HttpOrigin(
                api_host,
                protocol_policy=cloudfront.OriginProtocolPolicy.HTTPS_ONLY,
                origin_ssl_protocols=[cloudfront.OriginSslPolicy.TLS_V1_2],
                read_timeout=cdk.Duration.seconds(ORIGIN_READ_SECONDS),
                keepalive_timeout=cdk.Duration.seconds(ORIGIN_READ_SECONDS),
            ),
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
            allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
            cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
            # Cookies, headers and the query reach the API; Host stays the API's own.
            origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
            compress=False,  # streamed replies go out as they arrive
        )
        distribution = cloudfront.Distribution(
            self,
            "Distribution",
            comment=f"Cordin {stage.name} app",
            domain_names=[host],
            certificate=certificate,
            minimum_protocol_version=cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021,
            price_class=cloudfront.PriceClass.PRICE_CLASS_200,  # includes India
            http_version=cloudfront.HttpVersion.HTTP2_AND_3,
            default_root_object="index.html",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                response_headers_policy=headers,
                function_associations=[
                    cloudfront.FunctionAssociation(
                        function=app_routes,
                        event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                    )
                ],
            ),
            additional_behaviors={path: api for path in API_PATHS},
        )
        upload_logs = logs.LogGroup(
            self,
            "UploadLogs",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        s3_deployment.BucketDeployment(
            self,
            "Upload",
            sources=[s3_deployment.Source.asset(str(site))],
            destination_bucket=bucket,
            distribution=distribution,
            distribution_paths=["/*"],
            # Browsers check for a newer file each time, so a deployment shows at once.
            cache_control=[s3_deployment.CacheControl.no_cache()],
            memory_limit=256,
            log_group=upload_logs,
        )

        cdk.CfnOutput(self, "AppAddress", value=f"https://{host}")
        # The CNAME record the owner adds at the registrar.
        cdk.CfnOutput(self, "DnsTarget", value=distribution.distribution_domain_name)

        # Acknowledged security-rule findings (cdk-nag), each with its reason.
        cdk.Validations.of(bucket).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-S1",
                reason="The bucket holds the app's public files and only CloudFront reads "
                "it. Access logs would cost storage and tell nothing.",
            )
        )
        cdk.Validations.of(distribution).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-CFR1",
                reason="The app is offered in every country.",
            ),
            cdk.Acknowledgment(
                id="AwsSolutions-CFR2",
                reason="A web ACL costs at least $6 a month; the project budget is under "
                "$20. The API limits its request rate. Revisited before real tenants.",
            ),
            cdk.Acknowledgment(
                id="AwsSolutions-CFR3",
                reason="Access logs cost storage; the API already logs every request it gets.",
            ),
        )
        # The uploader is CDK's own function, which runs only during a deployment.
        (uploader,) = (
            child
            for child in self.node.children
            if child.node.id.startswith("Custom::CDKBucketDeployment")
        )
        # A finding names the asset bucket by how much synthesis knows: the account when
        # it deploys, the partition when the CDK CLI's settings (cdk.json) apply.
        account = "<AWS::AccountId>" if cdk.Token.is_unresolved(self.account) else self.account
        assets = [
            f"arn:{partition}:s3:::cdk-hnb659fds-assets-{account}-{self.region}/*"
            for partition in ("aws", "<AWS::Partition>")
        ]
        files = f"<{self.get_logical_id(bucket.node.default_child)}.Arn>/*"  # type: ignore[arg-type]
        cdk.Validations.of(uploader).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-IAM4[Policy::arn:<AWS::Partition>:iam::aws:policy/"
                "service-role/AWSLambdaBasicExecutionRole]",
                reason="CDK's uploader writes only its own logs with it.",
            ),
            *(
                cdk.Acknowledgment(
                    id=f"AwsSolutions-IAM5[{what}]",
                    reason="CDK's uploader: reads the deployment's assets, writes this "
                    "app's bucket and invalidates the cache (which takes no resource).",
                )
                for what in (
                    "Action::s3:GetObject*",
                    "Action::s3:GetBucket*",
                    "Action::s3:List*",
                    "Action::s3:DeleteObject*",
                    "Action::s3:Abort*",
                    *(f"Resource::{arn}" for arn in assets),
                    f"Resource::{files}",
                    "Resource::*",
                )
            ),
            cdk.Acknowledgment(
                id="AwsSolutions-L1",
                reason="The runtime of CDK's uploader is chosen by the CDK version.",
            ),
        )
