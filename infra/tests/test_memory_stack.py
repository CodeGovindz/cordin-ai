"""MemoryStack (Task 13)."""

import re
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from cordin_infra.config import DEV, REGION
from cordin_infra.memory_stack import MemoryStack


@pytest.fixture(scope="module")
def template() -> Template:
    app = cdk.App()
    env = cdk.Environment(region=REGION)
    return Template.from_stack(MemoryStack(app, "t-memory", stage=DEV, env=env))


def memory(template: Template) -> dict[str, Any]:
    (resource,) = template.find_resources("AWS::BedrockAgentCore::Memory").values()
    return dict(resource)


def test_one_memory_with_only_the_semantic_strategy(template: Template) -> None:
    props = memory(template)["Properties"]
    assert props["MemoryStrategies"] == [
        {
            "SemanticMemoryStrategy": {
                "Name": "facts",
                "NamespaceTemplates": ["/facts/{actorId}/"],
            }
        }
    ]
    assert props["EventExpiryDuration"] == 30


def test_the_name_fits_the_backends_setting(template: Template) -> None:
    name = memory(template)["Properties"]["Name"]
    # AWS appends `-<10 characters>` to form the ID that CORDIN_MEMORY_ID accepts.
    assert re.fullmatch(r"cordin_[a-z0-9]+_memory", name)


def test_no_role_is_created(template: Template) -> None:
    template.resource_count_is("AWS::IAM::Role", 0)
    assert "MemoryExecutionRoleArn" not in memory(template)["Properties"]


def test_dev_memory_goes_with_the_stack(template: Template) -> None:
    assert memory(template)["DeletionPolicy"] == "Delete"


def test_outputs(template: Template) -> None:
    assert "MemoryId" in template.to_json()["Outputs"]
