"""Stream starts retry the firmware's "Network Host Resolve Error" 404 (#693).

``urllib.request.urlopen`` is faked, so the client's own status mapping and
retry run; the retry sleep is patched, so nothing really waits.
"""
from __future__ import annotations

import io
import logging
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from c64_test_harness.backends.ultimate64_client import (
    Ultimate64Client,
    Ultimate64Error,
)

_MODULE = "c64_test_harness.backends.ultimate64_client"
_RESOLVE_BODY = b'{"errors": ["Network Host Resolve Error"]}'
_DEST = "192.0.2.10:11000"


def _fail(status: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://h", status, "x", {}, io.BytesIO(body))


def _ok() -> MagicMock:
    resp = MagicMock()
    resp.status = 200
    resp.read.return_value = b'{"errors": []}'
    resp.__enter__.return_value = resp
    return resp


def _run(method: str, outcomes: list, **kwargs):
    """Call *method* against *outcomes*; return (requests, sleeps, error)."""
    client = Ultimate64Client("h")
    urlopen = MagicMock(side_effect=outcomes)
    error = None
    with patch("urllib.request.urlopen", urlopen), patch(
        f"{_MODULE}._stream_retry_sleep", create=True
    ) as sleep:
        try:
            getattr(client, method)(_DEST, **kwargs)
        except Ultimate64Error as exc:
            error = exc
    requests = [c.args[0] for c in urlopen.call_args_list]
    return requests, [c.args[0] for c in sleep.call_args_list], error


@pytest.mark.parametrize("kind", ["video", "audio", "debug"])
def test_resolve_error_then_success(kind, caplog) -> None:
    with caplog.at_level(logging.WARNING, logger=_MODULE):
        requests, sleeps, error = _run(
            f"stream_{kind}_start", [_fail(404, _RESOLVE_BODY), _ok()]
        )
    assert error is None
    assert len(requests) == 2
    for req in requests:
        assert req.get_method() == "PUT"
        assert f"/v1/streams/{kind}:start?ip=" in req.full_url
        assert req.data is None
    assert sleeps == [2.0]
    retries = [r.getMessage() for r in caplog.records if "retry" in r.getMessage()]
    assert len(retries) == 1
    assert kind in retries[0] and "2 of 3" in retries[0]
    assert "192.0.2.10" not in retries[0]


def test_resolve_error_every_time_raises_the_last_answer() -> None:
    requests, sleeps, error = _run(
        "stream_video_start", [_fail(404, _RESOLVE_BODY) for _ in range(4)]
    )
    assert len(requests) == 3
    assert sleeps == [2.0, 2.0]
    assert type(error) is Ultimate64Error
    assert error.status == 404
    assert error.body == _RESOLVE_BODY.decode()


@pytest.mark.parametrize(
    "status,body",
    [
        (404, b'{"errors": ["Some Other Error"]}'),
        (404, b""),
        (500, b'{"errors": ["No Operational Network Interface"]}'),
        (500, _RESOLVE_BODY),
    ],
)
def test_other_answers_raise_at_once(status, body) -> None:
    requests, sleeps, error = _run("stream_video_start", [_fail(status, body), _ok()])
    assert len(requests) == 1
    assert sleeps == []
    assert error is not None and error.status == status
    assert error.body == body.decode()


def test_attempts_and_delay_are_overridable() -> None:
    requests, sleeps, error = _run(
        "stream_audio_start",
        [_fail(404, _RESOLVE_BODY) for _ in range(6)],
        attempts=5,
        retry_delay=0.5,
    )
    assert len(requests) == 5
    assert sleeps == [0.5] * 4
    assert error is not None


def test_one_attempt_means_no_retry() -> None:
    requests, sleeps, error = _run(
        "stream_debug_start", [_fail(404, _RESOLVE_BODY), _ok()], attempts=1
    )
    assert len(requests) == 1
    assert sleeps == []
    assert error is not None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"attempts": 0},
        {"attempts": True},
        {"attempts": 2.5},
        {"attempts": "3"},
        {"retry_delay": -1.0},
        {"retry_delay": float("nan")},
        {"retry_delay": float("inf")},
        {"retry_delay": True},
        {"retry_delay": "2"},
    ],
)
def test_bad_retry_arguments_are_refused_before_any_request(kwargs) -> None:
    client = Ultimate64Client("h")
    urlopen = MagicMock(side_effect=[_fail(404, _RESOLVE_BODY), _ok()])
    with patch("urllib.request.urlopen", urlopen), patch(
        f"{_MODULE}._stream_retry_sleep"
    ):
        with pytest.raises(ValueError):
            client.stream_video_start(_DEST, **kwargs)
    urlopen.assert_not_called()


@pytest.mark.parametrize("destination", ["", None])
def test_empty_destination_is_refused_before_any_request(destination) -> None:
    client = Ultimate64Client("h")
    urlopen = MagicMock(side_effect=[_ok()])
    with patch("urllib.request.urlopen", urlopen):
        with pytest.raises(ValueError):
            client.stream_video_start(destination)
    urlopen.assert_not_called()
