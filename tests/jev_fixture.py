"""Load the real standard Jev client for offline tests; tests pass recorded answers as its transport.

CI downloads the pinned coding-policy client and names it in FACTORY_TEST_JEV_CLIENT. A local run uses the
copy ACR realizes in this checkout. A missing client fails the tests rather than skipping them.
"""

import importlib.util
import os
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATH = Path(os.environ.get("FACTORY_TEST_JEV_CLIENT")
            or ROOT / ".claude/skills/acr__jbaruch__coding-policy__jev/jev-client.py")
_spec = importlib.util.spec_from_file_location("jev_client", PATH)
if _spec is None or _spec.loader is None or not PATH.is_file():
    raise FileNotFoundError(f"Install coding-policy's jev-client.py for the tests: {PATH}")
JEV = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(JEV)


def network(url, body, headers, timeout):
    """The default transport: a test that reaches it without replacing it fails instead of calling Jev live."""
    raise AssertionError("A test reached Jev without a recorded transport")


# What Factory's loader returns in tests: the real client, asked with the transport a test sets on NETWORK.
CLIENT = types.SimpleNamespace(
    JevUnavailable=JEV.JevUnavailable,
    ask=lambda state, questions, **options: JEV.ask(state, questions, transport=lambda *call: NETWORK(*call),
                                                    **options),
)
NETWORK = network


def ok(body):
    """A transport reply carrying a 200 response body."""
    return 200, body
