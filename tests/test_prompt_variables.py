import uuid
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.api.v1.sessions import (
    CreateSessionRequest,
    _template_variables,
    render_template,
)


def test_render_supports_single_and_double_braces_case_insensitively():
    assert render_template(
        "Hi {caller_name}; welcome {{ COMPANY_NAME }}.",
        {"caller_name": "Asha", "company_name": "Agni"},
    ) == "Hi Asha; welcome Agni."


def test_unknown_placeholders_are_removed_without_breaking_text():
    assert render_template("Hello {missing} and {{unknown_key}}!", {}) == "Hello  and !"


def test_json_object_braces_are_preserved():
    source = 'Return JSON: {"name": "Asha", "count": 2}'
    assert render_template(source, {}) == source


def test_saved_agent_variables_are_available_and_builtins_are_protected():
    agent = SimpleNamespace(name="Agent One", prompt_variables={
        "campaign_name": "Winter", "Agent_Name": "spoofed",
        "invalid-key": "ignored", "non_string": 123,
    })
    org = SimpleNamespace(name="Agni")
    variables = _template_variables(
        agent=agent, org=org, caller_name="Asha",
        caller_number="+911234567890", language="english",
    )
    assert variables["campaign_name"] == "Winter"
    assert variables["agent_name"] == "Agent One"
    assert variables["company_name"] == "Agni"
    assert "invalid-key" not in variables
    assert "non_string" not in variables


def test_request_variables_are_validated_and_normalized():
    request = CreateSessionRequest(agent_id=uuid.uuid4(), variables={"  Customer_Type ": "Premium"})
    assert request.variables == {"customer_type": "Premium"}


@pytest.mark.parametrize("key", ["bad-key", "1invalid", "has space", "{{bad}}"])
def test_request_rejects_invalid_variable_names(key):
    with pytest.raises(ValidationError):
        CreateSessionRequest(agent_id=uuid.uuid4(), variables={key: "value"})


def test_request_rejects_oversized_variable_value():
    with pytest.raises(ValidationError):
        CreateSessionRequest(agent_id=uuid.uuid4(), variables={"description": "x" * 4001})
