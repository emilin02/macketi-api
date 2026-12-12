import pytest


@pytest.fixture
def integration_db_guard():
    from app.db.session import engine

    database = engine.url.database

    if database != "macketi_test":
        pytest.fail(
            "Integration tests require macketi_test. "
            f"Current database: {database}",
            pytrace=False,
        )