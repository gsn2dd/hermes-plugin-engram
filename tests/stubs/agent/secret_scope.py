"""Stand-in for hermes-agent agent/secret_scope.get_secret: reads os.environ."""
import os


def get_secret(name, default=None):
    return os.environ.get(name, default)
