from contextlib import contextmanager
from copy import deepcopy
from uuid import uuid4

from django.db import connection, connections


@contextmanager
def temporary_database():
    """Create an isolated database on the configured test server."""
    config = deepcopy(connection.settings_dict)
    name = "patch_check_" + uuid4().hex
    identifier = connection.ops.quote_name(name)
    with connection.cursor() as admin:
        admin.execute(f"CREATE DATABASE {identifier} TEMPLATE template0")
        try:
            config["NAME"] = name
            connections.databases[name] = config
            yield connections[name]
        finally:
            if name in connections.databases:
                connections[name].close()
                del connections[name]
                connections.databases.pop(name)
            admin.execute(f"DROP DATABASE {identifier}")
