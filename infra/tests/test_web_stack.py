"""WebStack template tests: the app's address in front of the API."""

from typing import Any

import pytest
from aws_cdk.assertions import Match, Template

from app import build_app
from cordin_infra.web_stack import API_PATHS, WebStack
from tests.package import stand_in_package, stand_in_site


@pytest.fixture(scope="module")
def stacks() -> dict[str, Any]:
    app = build_app({"lambda_package": stand_in_package(), "web_site": stand_in_site()})
    return {child.node.id: child for child in app.node.children}


@pytest.fixture(scope="module")
def template(stacks: dict[str, Any]) -> Template:
    stack = stacks["cordin-dev-web"]
    assert isinstance(stack, WebStack)
    return Template.from_stack(stack)


def config(template: Template) -> dict[str, Any]:
    (found,) = template.find_resources("AWS::CloudFront::Distribution").values()
    props: dict[str, Any] = found["Properties"]["DistributionConfig"]
    return props


def test_the_certificate_is_for_the_app_address(stacks: dict[str, Any]) -> None:
    Template.from_stack(stacks["cordin-dev-web-certificate"]).has_resource_properties(
        "AWS::CertificateManager::Certificate",
        {"DomainName": "app.cordin.tech", "ValidationMethod": "DNS"},
    )


def test_the_files_are_private(template: Template) -> None:
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            }
        },
    )


def test_the_api_is_on_the_app_origin_and_never_cached(template: Template) -> None:
    made = config(template)
    assert made["Aliases"] == ["app.cordin.tech"]
    behaviors = {b["PathPattern"]: b for b in made["CacheBehaviors"]}
    assert set(behaviors) == set(API_PATHS)
    for behavior in behaviors.values():
        # AWS's managed CachingDisabled and AllViewerExceptHostHeader policies.
        assert behavior["CachePolicyId"] == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
        assert behavior["OriginRequestPolicyId"] == "b689b0a8-53d0-40ab-baf2-68738e2966ac"
        assert behavior["ViewerProtocolPolicy"] == "https-only"
        assert behavior["Compress"] is False
        assert "FunctionAssociations" not in behavior
        assert "ResponseHeadersPolicyId" not in behavior  # the API sends its own
    (origin,) = [o for o in made["Origins"] if o["DomainName"] == "api.cordin.tech"]
    assert origin["CustomOriginConfig"]["OriginProtocolPolicy"] == "https-only"
    assert origin["CustomOriginConfig"]["OriginReadTimeout"] == 60


def test_it_synthesizes_with_a_known_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment knows its account, which changes how security findings are named."""
    monkeypatch.setenv("CDK_DEFAULT_ACCOUNT", "1" * 12)
    app = build_app({"lambda_package": stand_in_package(), "web_site": stand_in_site()})
    app.synth()  # fails on an unacknowledged finding


def test_pages_get_security_headers(template: Template) -> None:
    template.has_resource_properties(
        "AWS::CloudFront::ResponseHeadersPolicy",
        {
            "ResponseHeadersPolicyConfig": Match.object_like(
                {
                    "SecurityHeadersConfig": Match.object_like(
                        {
                            "ContentSecurityPolicy": Match.object_like(
                                {
                                    "ContentSecurityPolicy": Match.string_like_regexp(
                                        "default-src 'self'.*frame-ancestors 'none'"
                                    )
                                }
                            )
                        }
                    )
                }
            )
        },
    )
