"""The pre sign-up trigger: only invited emails (Task 15b, spike F129)."""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

HANDLER = Path(__file__).resolve().parents[1] / "lambda" / "pre_signup" / "handler.py"
INVITED = "friend@example.com"


class Parameters:
    def __init__(self, value: str | None) -> None:
        self.value = value

    def get_parameter(self, *, Name: str, WithDecryption: bool) -> Any:  # noqa: N803
        assert (Name, WithDecryption) == ("/cordin/test/list", True)
        if self.value is None:
            raise RuntimeError("ParameterNotFound")
        return {"Parameter": {"Value": self.value}}


@pytest.fixture
def trigger(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("pre_signup_handler", HANDLER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("ALLOWLIST_PARAMETER", "/cordin/test/list")
    monkeypatch.setattr(module, "_ssm", lambda: Parameters(f"other@example.com\n{INVITED}\n"))
    return module


def sign_up(trigger: ModuleType, source: str, **attributes: str) -> Any:
    event = {"triggerSource": source, "request": {"userAttributes": attributes}}
    return trigger.lambda_handler(event, None)


@pytest.mark.parametrize(
    ("source", "attributes"),
    [
        ("PreSignUp_SignUp", {"email": INVITED.upper()}),
        ("PreSignUp_ExternalProvider", {"custom:google_email": f" {INVITED} "}),
        ("PreSignUp_AdminCreateUser", {"email": "anyone@example.com"}),
    ],
)
def test_the_invited_and_the_administrator_get_in(
    trigger: ModuleType, source: str, attributes: dict[str, str]
) -> None:
    assert sign_up(trigger, source, **attributes)["triggerSource"] == source


@pytest.mark.parametrize(
    ("source", "attributes"),
    [
        ("PreSignUp_SignUp", {"email": "stranger@example.com"}),
        # A password sign-up can set the Google attribute to anyone's address.
        ("PreSignUp_SignUp", {"email": "stranger@example.com", "custom:google_email": INVITED}),
        ("PreSignUp_SignUp", {}),
        ("PreSignUp_ExternalProvider", {"custom:google_email": "stranger@example.com"}),
        ("PreSignUp_ExternalProvider", {"email": INVITED}),
        ("PreSignUp_SomethingNew", {"email": INVITED}),
    ],
)
def test_everyone_else_is_refused(
    trigger: ModuleType, source: str, attributes: dict[str, str]
) -> None:
    with pytest.raises(Exception, match=r"^Sign-up is by invitation only\.$"):
        sign_up(trigger, source, **attributes)


@pytest.mark.parametrize("value", [None, "\n"])
def test_without_a_list_nobody_signs_up(
    trigger: ModuleType, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    monkeypatch.setattr(trigger, "_ssm", lambda: Parameters(value))

    with pytest.raises(Exception, match="invitation only"):
        sign_up(trigger, "PreSignUp_SignUp", email=INVITED)
