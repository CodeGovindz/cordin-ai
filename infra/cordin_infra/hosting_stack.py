"""HostingStack: the backend on AWS (Task 15b, ADR-0017).

    api.<domain> -> REST API (throttled, streaming) -> API function -> AWS
                                                          |
                                                          v
                        schedules -> worker function <- job queue

- The API function runs the FastAPI app behind the Lambda Web Adapter. It cannot create,
  change or delete IAM roles or harnesses.
- The worker function builds and promotes agents, runs test cases, and twice on a schedule:
  every 10 minutes it queues lost jobs again, and daily it checks for drift and retiring
  models and writes to the owner.
- One table holds everything, as `repositories/table.py` defines it.

Both functions run the zip that `backend/scripts/build_lambda.py` builds. Idle cost: the
schedules' few thousand short runs and three alarms stay within the free tiers. API Gateway
is $3.50 per million requests; the rate limit does not cap a month's bill.
"""

from pathlib import Path
from typing import Any, Final

import aws_cdk as cdk
from aws_cdk import aws_apigateway as apigateway
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cloudwatch_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as event_sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as scheduler_targets
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from cordin_infra.agents_stack import AgentsStack, agent_role_path, harness_name_prefix
from cordin_infra.auth_stack import AuthStack
from cordin_infra.backend_role import invoke_statements
from cordin_infra.backend_stack import BackendStack
from cordin_infra.config import REGION, StageConfig
from cordin_infra.memory_stack import MemoryStack
from cordin_infra.tool_filter_stack import ToolFilterStack
from cordin_infra.tool_hook_stack import ToolHookStack
from cordin_infra.tools_stack import (
    ToolsStack,
    connector_secret_prefix,
    credential_provider_prefix,
)
from cordin_infra.user_tools_stack import UserToolsStack
from cordin_infra.web_fetch_stack import WebFetchStack

# AWS's Lambda Web Adapter 1.1.0, published by AWS in this account.
WEB_ADAPTER_LAYER: Final = f"arn:aws:lambda:{REGION}:753240598075:layer:LambdaAdapterLayerArm64:30"
# A request and a streamed response end at 15 minutes; a job may take 30.
API_TIMEOUT: Final = cdk.Duration.minutes(15)
WORKER_TIMEOUT: Final = cdk.Duration.minutes(30)
# Seconds. Runs end inside the function's limit; one-reply answers before API Gateway
# gives up on a silent response; test cases before the worker's limit.
RUN_CAP_SECONDS: Final = 14 * 60
REPLY_CAP_SECONDS: Final = 270
KEEPALIVE_SECONDS: Final = 30
EVALUATION_BUDGET_SECONDS: Final = 25 * 60
# Requests a second, over the whole API.
RATE_LIMIT: Final = 10
BURST_LIMIT: Final = 20
# Jobs run at once. The account's concurrency is shared with the API and the tools.
WORKERS_AT_ONCE: Final = 2
_DATA_ACTIONS: Final = (
    "dynamodb:GetItem",
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:Query",
    "dynamodb:BatchWriteItem",
    "dynamodb:ConditionCheckItem",
)


def app_table_name(stage: StageConfig) -> str:
    return f"cordin-{stage.name}-app"


class HostingStack(cdk.Stack):
    def __init__(
        self,
        scope: Construct,
        cid: str,
        *,
        stage: StageConfig,
        auth: AuthStack,
        agents: AgentsStack,
        backend: BackendStack,
        tools: ToolsStack,
        user_tools: UserToolsStack,
        tool_filter: ToolFilterStack,
        tool_hook: ToolHookStack,
        web_fetch: WebFetchStack,
        memory: MemoryStack,
        certificate: acm.ICertificate,
        package: Path,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, cid, termination_protection=True, **kwargs)
        host, role = stage.public_host, backend.backend
        if host is None or role is None:
            raise ValueError("hosting needs a public address and the backend's policies")
        name = f"cordin-{stage.name}"
        # Where browsers sign in: the app's address, which passes /auth and /v1 on to here.
        browser = f"https://{stage.app_host or host}"

        # ------------------------------------------------------------ storage and messages
        table = dynamodb.Table(
            self,
            "Table",
            table_name=app_table_name(stage),
            partition_key=dynamodb.Attribute(name="PK", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="SK", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expires_at_epoch",
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            deletion_protection=True,
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )
        failed = sqs.Queue(
            self,
            "FailedJobs",
            queue_name=f"{name}-jobs-failed",
            retention_period=cdk.Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
        )
        jobs = sqs.Queue(
            self,
            "Jobs",
            queue_name=f"{name}-jobs",
            # At least the worker's time limit, so a running job is not delivered twice.
            visibility_timeout=cdk.Duration.minutes(31),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
            # Only a message whose function was cut off comes back; the sweep retries jobs.
            dead_letter_queue=sqs.DeadLetterQueue(queue=failed, max_receive_count=3),
        )
        alerts = sns.Topic(self, "Alerts", topic_name=f"{name}-alerts", enforce_ssl=True)

        # ------------------------------------------------------------ functions
        environment = {
            "CORDIN_ENV": "prod",
            "CORDIN_DYNAMODB_TABLE": table.table_name,
            "CORDIN_AUTH_USER_POOL_ID": auth.user_pool.user_pool_id,
            "CORDIN_AUTH_CLIENT_ID": auth.bff_client.user_pool_client_id,
            "CORDIN_AUTH_DOMAIN_URL": auth.domain.base_url(),
            "CORDIN_AUTH_REDIRECT_URI": f"{browser}/auth/callback",
            "CORDIN_AUTH_POST_LOGOUT_URI": f"{browser}/",
            "CORDIN_AUTH_GOOGLE_ENABLED": "true" if stage.google_secret_name else "false",
            "CORDIN_PUBLISH_TARGET": "agentcore",
            "CORDIN_AGENT_BOUNDARY_ARN": agents.boundary.managed_policy_arn,
            "CORDIN_AGENT_ROLE_PATH": agent_role_path(stage),
            "CORDIN_HARNESS_NAME_PREFIX": harness_name_prefix(stage),
            "CORDIN_TOOLS_GATEWAY_ARN": tools.gateway.attr_gateway_arn,
            "CORDIN_TOOLS_POLICY_ENGINE_ID": tools.engine.attr_policy_engine_id,
            "CORDIN_CONNECTOR_SECRET_PREFIX": connector_secret_prefix(stage),
            "CORDIN_CREDENTIAL_PROVIDER_PREFIX": credential_provider_prefix(stage),
            "CORDIN_KNOWLEDGE_ROLE_ARN": tools.knowledge_role.role_arn,
            "CORDIN_USER_TOOLS_GATEWAY_ARN": user_tools.gateway.attr_gateway_arn,
            "CORDIN_EXCHANGE_PROVIDER_ARN": (
                user_tools.exchange_provider.attr_credential_provider_arn
            ),
            "CORDIN_EXCHANGE_SECRET_ARN": user_tools.exchange_secret.secret_arn,
            "CORDIN_CONSENT_PORTAL_URL": user_tools.portal.attr_portal_url,
            "CORDIN_RECONNECT_TABLE": tool_filter.reconnect_table.table_name,
            "CORDIN_TOOL_HOOK_ARN": tool_hook.function.function_arn,
            "CORDIN_TOOL_RULES_TABLE": tool_hook.rules_table.table_name,
            "CORDIN_WEB_FETCH_ARN": web_fetch.function.function_arn,
            "CORDIN_WEB_HOSTS_TABLE": web_fetch.hosts_table.table_name,
            "CORDIN_MEMORY_ID": memory.memory_id,
            "CORDIN_JOB_QUEUE_URL": jobs.queue_url,
            "CORDIN_ALERTS_TOPIC_ARN": alerts.topic_arn,
            "CORDIN_RUN_CAP_SECONDS": str(RUN_CAP_SECONDS),
            "CORDIN_REPLY_CAP_SECONDS": str(REPLY_CAP_SECONDS),
            "CORDIN_STREAM_KEEPALIVE_SECONDS": str(KEEPALIVE_SECONDS),
            "CORDIN_EVALUATION_BUDGET_SECONDS": str(EVALUATION_BUDGET_SECONDS),
        }
        if stage.app_host is not None:
            environment["CORDIN_SIGN_IN_PAGE_URL"] = f"{browser}/login"
        if user_tools.github_provider is not None:
            environment["CORDIN_GITHUB_PROVIDER_ARN"] = (
                user_tools.github_provider.attr_credential_provider_arn
            )
        code = lambda_.Code.from_asset(str(package))

        def own_statements(*more: str) -> list[iam.PolicyStatement]:
            return [
                iam.PolicyStatement(
                    sid="AppTable",
                    actions=[*_DATA_ACTIONS, *more],
                    resources=[table.table_arn],
                ),
                iam.PolicyStatement(
                    sid="QueueJobs",
                    actions=["sqs:SendMessage"],
                    resources=[jobs.queue_arn],
                ),
            ]

        def function(
            part: str,
            *,
            handler: str,
            timeout: cdk.Duration,
            policies: list[iam.IManagedPolicy],
            statements: list[iam.PolicyStatement],
            extra: dict[str, str] | None = None,
            layers: list[lambda_.ILayerVersion] | None = None,
        ) -> lambda_.Function:
            full = f"{name}-{part}"
            group = logs.LogGroup(
                self,
                f"{part.title()}Logs",
                log_group_name=f"/aws/lambda/{full}",
                retention=logs.RetentionDays.ONE_MONTH,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            )
            execution = iam.Role(
                self,
                f"{part.title()}Role",
                role_name=full,
                description=f"Cordin hosted {part}",
                assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
                managed_policies=policies,
            )
            for statement in [
                *statements,
                iam.PolicyStatement(
                    sid="OwnLogs",
                    actions=["logs:CreateLogStream", "logs:PutLogEvents"],
                    resources=[f"{group.log_group_arn}:*"],
                ),
            ]:
                execution.add_to_policy(statement)
            made = lambda_.Function(
                self,
                part.title(),
                function_name=full,
                description=f"Cordin hosted {part}",
                runtime=lambda_.Runtime.PYTHON_3_12,
                architecture=lambda_.Architecture.ARM_64,
                handler=handler,
                code=code,
                layers=layers,
                memory_size=1024,
                timeout=timeout,
                environment={**environment, **(extra or {})},
                role=execution,
                log_group=group,
            )
            cdk.Validations.of(execution).acknowledge(
                cdk.Acknowledgment(
                    id="AwsSolutions-IAM5",
                    reason="Log streams of the function's own log group only.",
                )
            )
            cdk.Validations.of(made).acknowledge(
                cdk.Acknowledgment(
                    id="AwsSolutions-L1",
                    reason="Python 3.12 is the backend's runtime; moved with it.",
                )
            )
            return made

        # The worker reports drift; the API reports waitlist requests.
        tell_owner = iam.PolicyStatement(
            sid="TellTheOwner", actions=["sns:Publish"], resources=[alerts.topic_arn]
        )

        api_function = function(
            "api",
            handler="run.sh",
            timeout=API_TIMEOUT,
            layers=[
                lambda_.LayerVersion.from_layer_version_arn(self, "WebAdapter", WEB_ADAPTER_LAYER)
            ],
            extra={
                "AWS_LAMBDA_EXEC_WRAPPER": "/opt/bootstrap",
                "AWS_LWA_INVOKE_MODE": "response_stream",
                "AWS_LWA_READINESS_CHECK_PATH": "/health",
                "PORT": "8080",
            },
            policies=[role.data_policy, backend.denies],
            statements=[*invoke_statements(stage), *own_statements(), tell_owner],
        )
        worker = function(
            "worker",
            handler="cordin.worker.handler",
            timeout=WORKER_TIMEOUT,
            policies=[role.agent_policy, role.data_policy, backend.denies],
            statements=[
                # Scan: the daily check reads every workspace's deployments.
                *own_statements("dynamodb:Scan"),
                tell_owner,
            ],
        )
        cdk.Validations.of(worker).acknowledge(
            cdk.Acknowledgment(
                id="CloudFormation-Validate::E3717",
                reason="CDK's bundled schema predates Lambda's 30 minute timeout. The live "
                "CloudFormation schema allows 1800 seconds (checked 2026-12-29).",
            )
        )
        worker.add_event_source(
            event_sources.SqsEventSource(jobs, batch_size=1, max_concurrency=WORKERS_AT_ONCE)
        )

        # ------------------------------------------------------------ schedules
        caller = iam.Role(
            self,
            "SchedulerRole",
            role_name=f"{name}-scheduler",
            description="Cordin schedules: start the worker",
            assumed_by=iam.ServicePrincipal(
                "scheduler.amazonaws.com",
                conditions={"StringEquals": {"aws:SourceAccount": self.account}},
            ),
        )

        def every(cid_: str, when: scheduler.ScheduleExpression, task: str) -> None:
            scheduler.Schedule(
                self,
                cid_,
                schedule=when,
                target=scheduler_targets.LambdaInvoke(
                    worker,
                    input=scheduler.ScheduleTargetInput.from_object({"task": task}),
                    retry_attempts=0,  # the next run does the same work
                    role=caller,
                ),
            )

        every("Sweep", scheduler.ScheduleExpression.rate(cdk.Duration.minutes(10)), "sweep")
        # 03:30 UTC is 09:00 in India.
        every("DailyCheck", scheduler.ScheduleExpression.cron(hour="3", minute="30"), "daily_check")

        cdk.Validations.of(caller).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-IAM5",
                reason="Versions and aliases of the worker function only (CDK's grant).",
            )
        )

        # ------------------------------------------------------------ alarms
        for alarm_id, metric, what in (
            (
                "FailedJobsAlarm",
                failed.metric_approximate_number_of_messages_visible(),
                "A publish job was cut off three times",
            ),
            ("WorkerErrors", worker.metric_errors(), "The worker function failed or timed out"),
            ("ApiErrors", api_function.metric_errors(), "The API function failed or timed out"),
        ):
            alarm = cloudwatch.Alarm(
                self,
                alarm_id,
                alarm_name=f"{name}-{alarm_id}",
                alarm_description=what,
                metric=metric,
                threshold=1,
                evaluation_periods=1,
                comparison_operator=(
                    cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
                ),
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            alarm.add_alarm_action(cloudwatch_actions.SnsAction(alerts))

        # ------------------------------------------------------------ the front door
        api = apigateway.RestApi(
            self,
            "RestApi",
            rest_api_name=name,
            description="Cordin AI API",
            endpoint_types=[apigateway.EndpointType.REGIONAL],
            binary_media_types=["*/*"],  # uploads arrive as bytes
            disable_execute_api_endpoint=True,  # the custom address is the only one
            cloud_watch_role=False,
            deploy_options=apigateway.StageOptions(
                stage_name="live",
                throttling_rate_limit=RATE_LIMIT,
                throttling_burst_limit=BURST_LIMIT,
            ),
        )
        integration = apigateway.LambdaIntegration(
            api_function,
            response_transfer_mode=apigateway.ResponseTransferMode.STREAM,
            timeout=API_TIMEOUT,
        )
        api.root.add_method("ANY", integration)
        api.root.add_proxy(default_integration=integration, any_method=True)
        domain = apigateway.DomainName(
            self,
            "Domain",
            domain_name=host,
            certificate=certificate,
            endpoint_type=apigateway.EndpointType.REGIONAL,
            security_policy=apigateway.SecurityPolicy.TLS_1_2,
        )
        domain.add_base_path_mapping(api, stage=api.deployment_stage)

        cdk.CfnOutput(self, "ApiAddress", value=f"https://{host}")
        # The CNAME record the owner adds at the registrar.
        cdk.CfnOutput(self, "DnsTarget", value=domain.domain_name_alias_domain_name)
        cdk.CfnOutput(self, "TableName", value=table.table_name)
        cdk.CfnOutput(self, "AlertsTopicArn", value=alerts.topic_arn)

        for rule, reason in (
            (
                "AwsSolutions-APIG1",
                "Access logs need an account-wide CloudWatch role; the function logs every "
                "request with its ID.",
            ),
            ("AwsSolutions-APIG6", "As APIG1."),
            ("AwsSolutions-APIG2", "The application validates every request (Pydantic)."),
            (
                "AwsSolutions-APIG3",
                "WAF costs $5 a month and more; the budget is under $20. Rate limited.",
            ),
            (
                "AwsSolutions-APIG4",
                "The application signs members in (Cognito sessions, API keys) and refuses "
                "everyone else.",
            ),
            ("AwsSolutions-COG4", "As APIG4."),
        ):
            cdk.Validations.of(api).acknowledge(cdk.Acknowledgment(id=rule, reason=reason))
        cdk.Validations.of(alerts).acknowledge(
            cdk.Acknowledgment(
                id="AwsSolutions-SNS2",
                reason="Alarms cannot publish to a topic encrypted with the AWS key, and a "
                "key of our own costs $1 a month. The messages name agents, not people.",
            )
        )
