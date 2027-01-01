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
    # Secrets Manager secret holding {"client_id", "client_secret"} of the GitHub OAuth
    # App behind the GitHub catalog connector (Task 10b; the owner stores it with
    # backend/scripts/set_github_secret.py). None: no GitHub credential provider yet.
    github_secret_name: str | None = None
    # The per-user tool gateway's ID, known after its first deploy. The Consent Portal's
    # URL is built from it (Task 10b F45), and the portal's Cognito client needs that URL
    # as its callback. It cannot be a reference: the gateway already depends on the
    # client. scripts/sync_client_secrets.py checks it against the live portal.
    user_tools_gateway_id: str | None = None
    # The IAM user the backend runs as until Task 15 gives it a role. BackendStack
    # attaches its denies to it (Task 10d). None: nothing is attached.
    backend_user: str | None = None
    # The hosted API's address (Task 15b). Its DNS records are added by hand at the
    # registrar. None: the stage is not hosted.
    public_host: str | None = None
    # The browser app's address, served by CloudFront in front of the API. Sign-in happens
    # there, so the session cookie belongs to it. None: no app.
    app_host: str | None = None


DEV = StageConfig(
    name="dev",
    callback_urls=(
        "http://localhost:8000/auth/callback",
        "https://app.cordin.tech/auth/callback",
    ),
    logout_urls=("http://localhost:8000/", "https://app.cordin.tech/"),
    domain_prefix="cordin-dev-auth",
    protect_user_pool=False,
    google_secret_name="cordin/dev/google-oauth",  # noqa: S106 (a secret's name)
    github_secret_name="cordin/dev/github-oauth",  # noqa: S106 (a secret's name)
    user_tools_gateway_id="cordin-dev-user-tools-8pfltlpgmk",
    backend_user="cordin-dev",
    public_host="api.cordin.tech",
    app_host="app.cordin.tech",
)

STAGES = {s.name: s for s in (DEV,)}
