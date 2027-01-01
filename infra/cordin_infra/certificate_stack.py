"""CertificateStack: the TLS certificate of the hosted API's address (Task 15b, ADR-0017).

The domain's DNS is at its registrar, not Route 53, so the owner adds the validation record
by hand: this stack's first deployment waits until AWS sees it. It is separate so that
nothing else waits with it. ACM certificates cost nothing and renew themselves while the
record stays.
"""

from typing import Any

import aws_cdk as cdk
from aws_cdk import aws_certificatemanager as acm
from constructs import Construct

from cordin_infra.config import StageConfig


class CertificateStack(cdk.Stack):
    def __init__(
        self,
        scope: Construct,
        cid: str,
        *,
        stage: StageConfig,
        host: str | None = None,
        **kwargs: Any,
    ) -> None:
        """A certificate for `host`, or for the API's address without it."""
        super().__init__(scope, cid, **kwargs)
        host = host or stage.public_host
        if host is None:
            raise ValueError("this stage has no public address")
        self.certificate = acm.Certificate(
            self,
            "Certificate",
            domain_name=host,
            validation=acm.CertificateValidation.from_dns(),
        )
        cdk.CfnOutput(self, "CertificateFor", value=host)
