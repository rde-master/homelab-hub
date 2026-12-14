import pytest

from app import attention, dashboards, discover, github, kpis, models, progress, selftest, settings, update_status, widgets


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("DOMAINHUB_DB_PATH", str(db_file))
    monkeypatch.setenv("SECRET_KEY", "test-only-secret-key-not-a-real-address")
    settings._fernet.cache_clear()
    models.init_db()
    update_status.reset()
    discover.reset()
    github.reset()
    monkeypatch.setattr(github, "_client", _no_github)   # kein Test fragt das echte GitHub
    attention.reset()
    kpis.reset()
    progress.reset()
    widgets.reset()
    selftest._last.update(at=None, sections=[])
    dashboards._sessions.clear()
    yield
    settings._fernet.cache_clear()


def _no_github():
    raise github.GitHubError("GitHub ist in Tests nicht erreichbar (github._client ersetzen)")


def make_target(kind, label="t", url="http://target.invalid", username="admin", secret="pw", enabled=1):
    tid = models.create_target(
        kind=kind, label=label, url=url,
        username=username if kind == "npm" else None,
        secret=settings.encrypt_secret(secret), enabled=enabled,
    )
    return models.get_target(tid)


def make_entry(**overrides):
    fields = dict(
        type="service", name="app.int.example.invalid", enabled=1, explicit_dns=0,
        target_address="10.0.0.10", target_port=8080, scheme="http",
        options=None, note=None,
    )
    fields.update(overrides)
    eid = models.create_entry(**fields)
    return models.get_entry(eid)
