from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy.dialects import postgresql

from app.services import billing


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _DB:
    def __init__(self, client):
        self.client = client
        self.statement = None

    def execute(self, statement):
        self.statement = statement
        return _Result(self.client)


def test_call_admission_locks_organization_row(monkeypatch):
    client = SimpleNamespace(
        id="org-1",
        is_active=True,
        credit_balance=Decimal("10"),
    )
    db = _DB(client)
    monkeypatch.setattr(billing.settings, "MIN_CREDITS_TO_CALL", Decimal("0"))

    result = billing.ensure_can_call(db, "org-1")

    assert result is client
    sql = str(db.statement.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in sql.upper()
