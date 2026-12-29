"""
Django management command ``wait_for_database``
"""

import shlex
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from time import sleep, time

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.utils import OperationalError


def _check_connection(connection):
    connection.ensure_connection()
    if not connection.is_usable():
        raise OperationalError("Database connection not usable")


def _check_alias(alias):
    # Django connections are thread-local. Open and close them in the worker.
    try:
        with closing(connections[alias]) as connection:
            _check_connection(connection)
    except OperationalError as err:
        message = f"{alias}: {err}"
        raise OperationalError(message) from err


def _check_all_databases():
    # An unused "default" database may be an empty entry in DATABASES.
    aliases = [
        alias
        for alias, config in connections.settings.items()
        if config["ENGINE"] != "django.db.backends.dummy"
    ]
    if not aliases:
        raise CommandError("No databases configured.")

    with ThreadPoolExecutor() as pool:
        list(pool.map(_check_alias, aliases))


def wait_for_database(**opts):
    """
    The main loop waiting for the database connection to come up.
    """
    wait_for_db_seconds = opts["wait_when_down"]
    alive_check_delay = opts["wait_when_alive"]
    stable_for_seconds = opts["stable"]
    timeout_seconds = opts["timeout"]
    all_databases = opts.get("all_databases", False)
    db_alias = opts.get("database") or DEFAULT_DB_ALIAS

    conn_alive_start = None
    start = time()

    while True:
        # loop until we have a database connection or we run into a timeout
        while True:
            try:
                if all_databases:
                    _check_all_databases()
                else:
                    _check_connection(connections[db_alias])
                if not conn_alive_start:
                    conn_alive_start = time()
                break
            except OperationalError as err:
                conn_alive_start = None

                elapsed_time = int(time() - start)
                if elapsed_time >= timeout_seconds:
                    message = "Could not establish database connection."
                    if all_databases:
                        message += f" {err}"
                    raise TimeoutError(message) from err

                err_message = str(err).strip()
                print(
                    f"Waiting for database (cause: {err_message}) ... {elapsed_time}s",
                    file=sys.stderr,
                    flush=True,
                )
                sleep(wait_for_db_seconds)

        uptime = int(time() - conn_alive_start)
        print(f"Connection alive for > {uptime}s", flush=True)

        if uptime >= stable_for_seconds:
            break

        sleep(alive_check_delay)


class Command(BaseCommand):
    """
    A readiness probe you can use for Kubernetes.

    If the database is ready, i.e. willing to accept connections
    and handling requests, then this call will exit successfully. Otherwise
    the command exits with an error status after reaching a timeout.
    """

    help = "Probes for database availability"
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--timeout",
            "-t",
            type=int,
            default=180,
            metavar="SECONDS",
            action="store",
            help="how long to wait for the database before "
            "timing out (seconds), default: 180",
        )
        parser.add_argument(
            "--stable",
            "-s",
            type=int,
            default=5,
            metavar="SECONDS",
            action="store",
            help="how long to observe whether connection "
            "is stable (seconds), default: 5",
        )
        parser.add_argument(
            "--wait-when-down",
            "-d",
            type=int,
            default=2,
            metavar="SECONDS",
            action="store",
            help="delay between checks when database is down (seconds), default: 2",
        )
        parser.add_argument(
            "--wait-when-alive",
            "-a",
            type=int,
            default=1,
            metavar="SECONDS",
            action="store",
            help="delay between checks when database is up (seconds), default: 1",
        )
        databases = parser.add_mutually_exclusive_group()
        databases.add_argument(
            "--database",
            action="store",
            dest="database",
            help="which database of `settings.DATABASES` "
            'to wait for. Defaults to the "default" '
            "database.",
        )
        databases.add_argument(
            "--all-databases",
            action="store_true",
            help="wait for all configured databases in parallel.",
        )
        parser.add_argument(
            "--command",
            "-c",
            default=[],
            action="append",
            dest="command",
            help=(
                "execute this management command when database is up"
                " (can be repeated multiple times)."
            ),
        )

    def handle(self, *args, **options):
        """
        Wait for a database connection to come up. Exit with error
        status when a timeout threshold is surpassed.
        """
        # call_command can pass keyword options without argparse validation.
        if options["all_databases"] and options["database"] is not None:
            raise CommandError("Cannot combine --all-databases with --database.")
        commands = options.pop("command", [])
        try:
            wait_for_database(**options)
        except TimeoutError as err:
            raise CommandError(err) from err
        for command in commands:
            parts = shlex.split(command)
            executable, params = parts[0], parts[1:]
            call_command(executable, *params)
