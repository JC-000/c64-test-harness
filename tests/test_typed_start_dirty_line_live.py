"""Live: a typed ``SYS`` starts its UCI routine on a dirty cursor line (#658).

Typed keys are appended to whatever is already on the BASIC cursor line.  A
character left there without RETURN (the input-route tests tap keys) made
the harness's ``SYS49152`` read ``XSYS49152``: ``?SYNTAX  ERROR``, the
routine never ran, and the harness waited out its 10 s sentinel timeout.
The routine's typed start now begins with SHIFT+RETURN.

Each case: Command Interface Enabled, reset, READY., settle, one stray
string typed through the device's keyboard buffer with no RETURN, then a UCI
routine (``uci_probe``: reads the identifier ``$C9``).  The stray string is
a single character, a lone quote (the editor's quote mode) and text with a
quote inside.

Config: enables the Command Interface and restores it to the value read
first (#268), through ``live_fixture_teardown``.

Usage::

    TYPED_START_LIVE=1 U64_ALLOW_MUTATE=1 U64_HOST=<device> \\
    ~/.local/share/c64-test-harness/venv/bin/pytest \\
        tests/test_typed_start_dirty_line_live.py -xvs
"""
from __future__ import annotations

import os
import sys
import time

import pytest

U64_HOST = os.environ.get("U64_HOST")
pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("TYPED_START_LIVE"),
        reason="TYPED_START_LIVE not set -- live typed-start test disabled",
    ),
    pytest.mark.skipif(
        not U64_HOST, reason="U64_HOST not set -- live Ultimate 64 tests disabled"
    ),
    pytest.mark.skipif(
        not os.environ.get("U64_ALLOW_MUTATE"),
        reason="U64_ALLOW_MUTATE not set -- enables the Command Interface",
    ),
]
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from c64_test_harness.backends.ultimate64 import Ultimate64Transport  # noqa: E402
from c64_test_harness.backends.ultimate64_client import Ultimate64Client  # noqa: E402
from c64_test_harness.screen import wait_for_text  # noqa: E402
from c64_test_harness.uci_network import (  # noqa: E402
    disable_uci,
    enable_uci,
    get_uci_enabled,
    uci_probe,
)
from live_fixture_teardown import (  # noqa: E402
    attempt_steps,
    raise_teardown_failures,
)

_SETTLE_SECONDS = 3.0


@pytest.fixture
def uci_client():
    """A client with ``Command Interface`` enabled; the prior value restored."""
    client = Ultimate64Client(host=U64_HOST, timeout=30.0)
    prior = get_uci_enabled(client)
    failures: list = []
    try:
        enable_uci(client)
        yield client
    finally:
        # The conftest guard holds the DeviceLock and releases it itself.
        failures = attempt_steps(
            [
                ("restore Command Interface",
                 lambda: (enable_uci if prior else disable_uci)(client)),
                ("close", client.close),
            ]
        )
    raise_teardown_failures("typed-start fixture", failures)


@pytest.mark.parametrize(
    "stray",
    [
        pytest.param("X", id="one-character"),
        pytest.param('"', id="open-quote"),
        pytest.param('A"B', id="text-then-quote"),
    ],
)
def test_uci_routine_starts_after_stray_text_on_the_cursor_line(
    uci_client: Ultimate64Client, stray: str
) -> None:
    transport = Ultimate64Transport(host=U64_HOST, client=uci_client)
    uci_client.reset()
    assert wait_for_text(
        transport, "READY.", timeout=25.0, poll_interval=0.5, verbose=False
    ), "BASIC did not come up after the reset"
    time.sleep(_SETTLE_SECONDS)
    uci_client.send_text(stray, finish_with_return=False)
    time.sleep(1.5)
    assert uci_probe(transport, timeout=10.0) == 0xC9
