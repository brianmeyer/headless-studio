"""Exercise the signup route with an in-memory Supabase fake."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.routers import landing_pages


OPPORTUNITY_ID = "8a70a517-a849-48b5-85d3-15cfb75883c6"
SIGNUP_URL = f"/api/signup/{OPPORTUNITY_ID}"
EMAIL = "reader@example.com"
SAMPLES = [{"title": "Sample", "content": "Preview content"}]
INCREMENT_CALL = ("increment_opportunity_signups", {"opp_id": OPPORTUNITY_ID})


class FakeSupabase:
    def __init__(self):
        self.opportunities = {OPPORTUNITY_ID: {"title": "Preview", "samples": SAMPLES}}
        self.signups = {}
        self.logs = []
        self.signup_count = 0
        self.rpc_calls = []
        self.insert_error = None
        self.rpc_error = None
        self.log_error = None

    def table(self, name):
        return {
            "opportunities": SimpleNamespace(
                select=lambda columns: SimpleNamespace(eq=self.find_opportunity)
            ),
            "smoke_test_signups": SimpleNamespace(insert=self.insert_signup),
            "system_logs": SimpleNamespace(insert=self.insert_log),
        }[name]

    def find_opportunity(self, column, opportunity_id):
        assert column == "id"
        opportunity = self.opportunities.get(opportunity_id)
        rows = [opportunity] if opportunity is not None else []
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=rows))

    def insert_signup(self, row):
        def execute():
            if self.insert_error is not None:
                raise self.insert_error
            key = (row["opportunity_id"], row["email"].lower())
            if key in self.signups:
                raise APIError({"code": "23505", "message": "Duplicate signup"})
            self.signups[key] = row

        return SimpleNamespace(execute=execute)

    def insert_log(self, row):
        def execute():
            if self.log_error is not None:
                raise self.log_error
            self.logs.append(row)

        return SimpleNamespace(execute=execute)

    def rpc(self, name, params):
        def execute():
            self.rpc_calls.append((name, params))
            if self.rpc_error is not None:
                raise self.rpc_error
            self.signup_count += 1
            return SimpleNamespace(data=self.signup_count)

        return SimpleNamespace(execute=execute)


@pytest.fixture
def supabase(monkeypatch):
    fake = FakeSupabase()
    monkeypatch.setattr(landing_pages, "get_supabase_client", lambda: fake)
    return fake


@pytest.fixture
def client(supabase):
    app = FastAPI()
    app.include_router(landing_pages.router)
    return TestClient(app)


def test_new_signup_increments_once(client, supabase):
    response = client.post(SIGNUP_URL, data={"email": EMAIL})

    assert response.status_code == 200
    assert response.template.name == "thank_you.html"
    assert response.context["is_new"] is True
    assert response.context["samples"] == SAMPLES
    assert response.context["full_count"] == 50
    assert len(supabase.signups) == 1
    assert supabase.rpc_calls == [INCREMENT_CALL]
    assert supabase.signup_count == 1
    assert len(supabase.logs) == 1
    assert supabase.logs[0]["workflow_name"] == "signup"


def test_duplicate_signup_skips_increment_and_log(client, supabase):
    existing = {"opportunity_id": OPPORTUNITY_ID, "email": EMAIL}
    supabase.signups[(OPPORTUNITY_ID, EMAIL)] = existing
    supabase.signup_count = 1

    response = client.post(SIGNUP_URL, data={"email": EMAIL})

    assert response.status_code == 200
    assert response.template.name == "thank_you.html"
    assert response.context["is_new"] is False
    assert response.context["samples"] == SAMPLES
    assert supabase.signups == {(OPPORTUNITY_ID, EMAIL): existing}
    assert supabase.signup_count == 1
    assert supabase.rpc_calls == []
    assert supabase.logs == []


def test_mixed_case_email_maps_to_lowercase_signup(client, supabase):
    first = client.post(SIGNUP_URL, data={"email": "  Reader@Example.COM  "})
    second = client.post(SIGNUP_URL, data={"email": EMAIL})

    assert first.status_code == second.status_code == 200
    assert first.context["is_new"] is True
    assert second.context["is_new"] is False
    assert list(supabase.signups) == [(OPPORTUNITY_ID, EMAIL)]
    assert supabase.signups[(OPPORTUNITY_ID, EMAIL)]["email"] == EMAIL
    assert supabase.rpc_calls == [INCREMENT_CALL]
    assert len(supabase.logs) == 1


def test_invalid_email_returns_400(client, supabase):
    response = client.post(SIGNUP_URL, data={"email": "invalid-email"})

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid email address"}
    assert supabase.signups == {}
    assert supabase.rpc_calls == []


@pytest.mark.parametrize(
    "email",
    [
        pytest.param("a" * 249 + "@b.com", id="overlong"),
        pytest.param("a@b.com\r\nBcc:x", id="crlf"),
        pytest.param("a b@c.com", id="inner-space"),
        pytest.param("a\x7f@b.com", id="control-character"),
        pytest.param("@b.com", id="empty-local-part"),
        pytest.param("a@b@c.com", id="multiple-at-signs"),
        pytest.param("a.b@localhost", id="domain-without-dot"),
        pytest.param("a@.com", id="empty-domain-label"),
        pytest.param("a@b..com", id="consecutive-domain-dots"),
        pytest.param("a@.b.com", id="leading-domain-dot"),
        pytest.param("a@b.com.", id="trailing-domain-dot"),
    ],
)
def test_malformed_email_returns_400(client, supabase, email):
    response = client.post(SIGNUP_URL, data={"email": email})

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid email address"}
    assert supabase.signups == {}
    assert supabase.rpc_calls == []
    assert supabase.logs == []


def test_subdomain_email_is_accepted(client, supabase):
    email = "x@mail.example.co.uk"

    response = client.post(SIGNUP_URL, data={"email": email})

    assert response.status_code == 200
    assert (OPPORTUNITY_ID, email) in supabase.signups
    assert supabase.rpc_calls == [INCREMENT_CALL]


def test_missing_opportunity_returns_404(client, supabase):
    supabase.opportunities.clear()

    response = client.post(SIGNUP_URL, data={"email": EMAIL})

    assert response.status_code == 404
    assert response.json() == {"detail": "Opportunity not found"}
    assert supabase.signups == {}
    assert supabase.rpc_calls == []


def test_rpc_failure_keeps_signup_and_shows_samples(client, supabase, caplog):
    supabase.rpc_error = APIError({"code": "57014", "message": "Query canceled"})

    response = client.post(SIGNUP_URL, data={"email": EMAIL})

    assert response.status_code == 200
    assert response.template.name == "thank_you.html"
    assert response.context["is_new"] is True
    assert response.context["samples"] == SAMPLES
    assert (OPPORTUNITY_ID, EMAIL) in supabase.signups
    assert supabase.rpc_calls == [INCREMENT_CALL]
    assert supabase.signup_count == 0
    assert len(supabase.logs) == 1
    assert "Could not increment signup count" in caplog.text


def test_log_failure_keeps_signup_and_shows_samples(client, supabase, caplog):
    supabase.log_error = APIError({"code": "57014", "message": "Query canceled"})

    response = client.post(SIGNUP_URL, data={"email": EMAIL})
    repeated = client.post(SIGNUP_URL, data={"email": EMAIL})

    assert response.status_code == repeated.status_code == 200
    assert response.template.name == "thank_you.html"
    assert response.context["is_new"] is True
    assert response.context["samples"] == SAMPLES
    assert repeated.context["is_new"] is False
    assert (OPPORTUNITY_ID, EMAIL) in supabase.signups
    assert supabase.rpc_calls == [INCREMENT_CALL]
    assert supabase.signup_count == 1
    assert supabase.logs == []
    assert "Could not write signup log" in caplog.text


def test_non_duplicate_insert_error_returns_500(client, supabase):
    supabase.insert_error = APIError({"code": "42501", "message": "Permission denied"})

    response = client.post(SIGNUP_URL, data={"email": EMAIL})

    assert response.status_code == 500
    assert response.json() == {"detail": "Error processing signup"}
    assert supabase.signups == {}
    assert supabase.rpc_calls == []
    assert supabase.logs == []
