"""Per-stage settings. Values here are not secret; nothing here names the AWS account."""

from dataclasses import dataclass

REGION = "us-east-1"
PROJECT_TAG = "cordin-ai"


@dataclass(frozen=True, slots=True)
class StageConfig:
    name: str
    # The BFF's own URLs. Cognito redirects here after sign-in and sign-out.
    callback_urls: tuple[str, ...]
    logout_urls: tuple[str, ...]
    # Globally unique Cognito domain prefix: https://<prefix>.auth.<region>.amazoncognito.com
    domain_prefix: str
    # dev may be torn down; anything holding real users is protected.
    protect_user_pool: bool
    # Secrets Manager secret holding {"client_id", "client_secret"} of the Google OAuth
    # client (the owner stores it with backend/scripts/set_google_secret.py). None: no
    # Google sign-in. CloudFormation resolves it at deploy time; it is never in a template.
    google_secret_name: str | None = None


DEV = StageConfig(
    name="dev",
    callback_urls=("http://localhost:8000/auth/callback",),
    logout_urls=("http://localhost:8000/",),
    domain_prefix="cordin-dev-auth",
    protect_user_pool=False,
    google_secret_name="cordin/dev/google-oauth",  # noqa: S106 (a secret's name)
)

STAGES = {s.name: s for s in (DEV,)}
