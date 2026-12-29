"""MemoryStack: long-term memory for agents that turn it on (Task 13, ADR-0014).

One AgentCore Memory resource for the stage, with the built-in semantic strategy. Only the
backend calls it, so no role is created and agents get no memory permission. The backend
files each member's facts under `/facts/<agent>/<member>/`.

Cost: no charge for the resource itself. About $0.75 per 1,000 stored facts a month, $0.50
per 1,000 lookups, and $1 per GB saved (at least 12 KB per saved exchange).
"""

from typing import Any, Final

import aws_cdk as cdk
from aws_cdk import aws_bedrockagentcore as agentcore
from constructs import Construct

from cordin_infra.config import StageConfig

# The backend's actor ID is `<agent>/<member>`.
FACTS_NAMESPACE: Final = "/facts/{actorId}/"
# Raw exchanges kept by AWS; the same 30 days Cordin keeps a conversation.
EVENT_EXPIRY_DAYS: Final = 30


def memory_name(stage: StageConfig) -> str:
    # Memory names take letters, digits and underscores only.
    return f"cordin_{stage.name}_memory"


class MemoryStack(cdk.Stack):
    def __init__(self, scope: Construct, cid: str, *, stage: StageConfig, **kwargs: Any) -> None:
        super().__init__(scope, cid, **kwargs)
        memory = agentcore.CfnMemory(
            self,
            "Memory",
            name=memory_name(stage),
            description="Facts Cordin agents remember about each member",
            event_expiry_duration=EVENT_EXPIRY_DAYS,
            memory_strategies=[
                agentcore.CfnMemory.MemoryStrategyProperty(
                    semantic_memory_strategy=agentcore.CfnMemory.SemanticMemoryStrategyProperty(
                        name="facts", namespace_templates=[FACTS_NAMESPACE]
                    )
                )
            ],
        )
        # Same rule as the user pool: dev may be torn down, real users' data is kept.
        memory.apply_removal_policy(
            cdk.RemovalPolicy.RETAIN if stage.protect_user_pool else cdk.RemovalPolicy.DESTROY
        )
        self.memory_id = memory.attr_memory_id
        cdk.CfnOutput(self, "MemoryId", value=self.memory_id)
