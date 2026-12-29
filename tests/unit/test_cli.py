"""
Verify that ``python manage.py wait_for_database`` works fine.
"""

from threading import Barrier
from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command
from django.db import OperationalError
from django.db.backends.signals import connection_created
from django.db.utils import ConnectionHandler

from django_probes.management.commands.wait_for_database import wait_for_database

CLI_PARAMS = {
    "wait_when_down": 1,
    "wait_when_alive": 1,
    "stable": 3,
    "timeout": 1,
    "database": "default",
}


@patch("django.db.connection.is_usable", return_value=True)
@patch("django.db.connection.ensure_connection")
def test_loops_stable_times(mock_ensure_conn, mock_is_usable):
    """
    Database connection must be stable some consecutive times in a row.
    """
    wait_for_database(**CLI_PARAMS)

    assert mock_ensure_conn.call_count == CLI_PARAMS["stable"] + 1
    assert mock_is_usable.call_count == CLI_PARAMS["stable"] + 1


@patch("django.db.connection.is_usable", return_value=True)
@patch("django.db.connection.ensure_connection")
def test_can_call_through_management(mock_ensure_conn, mock_is_usable):
    """
    Executing the management command works (w/o operational errors).
    """
    call_command("wait_for_database", stable=0, timeout=0)

    assert mock_ensure_conn.called
    assert mock_is_usable.called


@patch("django.db.connection.is_usable")
@patch("django.db.connection.ensure_connection", side_effect=OperationalError())
def test_exception_caught_when_connection_absent(mock_ensure_conn, mock_is_usable):
    """
    When database connection is absent related errors are caught.
    """
    with pytest.raises(TimeoutError):
        wait_for_database(**CLI_PARAMS)

    assert mock_ensure_conn.called
    assert not mock_is_usable.called


@patch("django.db.connection.is_usable", return_value=False)
@patch("django.db.connection.ensure_connection")
def test_exception_caught_when_unusable(mock_ensure_conn, mock_is_usable):
    """
    When database connection unusable related errors are caught.
    """
    with pytest.raises(TimeoutError):
        wait_for_database(**CLI_PARAMS)

    assert mock_ensure_conn.called
    assert mock_is_usable.called


@patch("django.db.connection.ensure_connection", side_effect=OperationalError())
def test_command_error_raised_when_connection_absent(mock_ensure_conn):
    """
    When database connection is absent the management command aborts.
    """
    with pytest.raises(CommandError):
        call_command("wait_for_database", stable=0, timeout=0)

    assert mock_ensure_conn.called


@pytest.fixture
def databases(tmp_path, django_db_blocker):
    handler = ConnectionHandler(
        {
            alias: {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": tmp_path / f"{alias}.sqlite",
            }
            for alias in ("default", "other")
        },
    )
    with (
        django_db_blocker.unblock(),
        patch(
            "django_probes.management.commands.wait_for_database.connections",
            handler,
        ),
    ):
        yield handler
        handler.close_all()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], {"default"}),
        (["--database=other"], {"other"}),
        (["--all-databases"], {"default", "other"}),
    ],
)
@pytest.mark.usefixtures("databases")
def test_can_call_through_management_with_commands(tmp_path, args, expected):
    # Exclusive creation also checks that each command runs only once.
    call_command(
        "wait_for_database",
        *args,
        "--stable=0",
        "--timeout=0",
        "-c",
        f'shell -c \'open("{tmp_path.as_posix()}/0", "x").close()\'',
        "-c",
        f'shell -c \'open("{tmp_path.as_posix()}/1", "x").close()\'',
    )
    assert {p.stem for p in tmp_path.glob("*.sqlite")} == expected
    assert (tmp_path / "0").exists()
    assert (tmp_path / "1").exists()


@pytest.mark.usefixtures("databases")
def test_all_databases_are_checked_concurrently():
    # Neither connection can finish opening until both have started.
    barrier = Barrier(2, timeout=5)
    opened = []

    def on_connect(connection, **_kwargs):
        opened.append(connection)
        barrier.wait()

    connection_created.connect(on_connect)
    try:
        call_command("wait_for_database", all_databases=True, stable=0, timeout=0)
    finally:
        connection_created.disconnect(on_connect)

    assert {conn.alias for conn in opened} == {"default", "other"}
    assert all(conn.connection is None for conn in opened)


def test_unavailable_database_prevents_follow_up_commands(databases, tmp_path):
    databases.settings["other"]["NAME"] = tmp_path / "missing" / "other.sqlite"
    with pytest.raises(CommandError, match="other"):
        call_command(
            "wait_for_database",
            "--all-databases",
            "--stable=0",
            "--timeout=0",
            "-c",
            f'shell -c \'open("{tmp_path.as_posix()}/marker", "x").close()\'',
        )
    assert not (tmp_path / "marker").exists()


def test_all_databases_excludes_single_database():
    with pytest.raises(CommandError, match="--database"):
        call_command("wait_for_database", "--database=other", "--all-databases")
    with pytest.raises(CommandError, match="--database"):
        call_command("wait_for_database", database="default", all_databases=True)


def test_all_databases_skips_empty_default(databases, tmp_path):
    databases.settings["default"]["ENGINE"] = "django.db.backends.dummy"
    call_command("wait_for_database", all_databases=True, stable=0, timeout=0)
    assert (tmp_path / "other.sqlite").exists()
    assert not (tmp_path / "default.sqlite").exists()


def test_all_databases_requires_a_configured_database(databases):
    for config in databases.settings.values():
        config["ENGINE"] = "django.db.backends.dummy"
    with pytest.raises(CommandError, match="No databases configured"):
        call_command("wait_for_database", "--all-databases", stable=0, timeout=0)
