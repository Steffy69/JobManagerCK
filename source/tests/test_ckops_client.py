"""Tests for ``source/ckops_client.CkopsClient``.

A fake session stands in for ``requests.Session``: no network call is
made. Every response row of the Phase E contract has a test, and the API
key must never appear in the log.
"""

from __future__ import annotations

import http.server
import json
import logging
import threading

import pytest

import ckops_client
from ckops_client import CkopsClient, SendResult

URL = "https://ckops.example.test/"
KEY = "sekret-key-123456"


class FakeResponse:
    def __init__(self, status_code, body=None, bad_json=False, raw=None):
        self.status_code = status_code
        if raw is None:
            raw = b"not json" if bad_json else json.dumps(body).encode("utf-8")
        self._raw = raw
        self.closed = False

    def iter_content(self, chunk_size=1):
        for start in range(0, len(self._raw), chunk_size):
            yield self._raw[start:start + chunk_size]

    def close(self):
        self.closed = True


class FakeSession:
    """Records every post and returns queued responses or raises."""

    def __init__(self, *responses):
        self._responses = list(responses)
        self.calls = []

    def post(
        self, url, json=None, headers=None, timeout=None, allow_redirects=True,
        stream=False,
    ):
        self.calls.append(
            {
                "url": url,
                "json": json,
                "headers": headers,
                "timeout": timeout,
                "allow_redirects": allow_redirects,
                "stream": stream,
            }
        )
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def ev(n):
    return {"event_id": f"id-{n}", "jmck_ref": f"job/{n}", "stage": "labels_printed"}


def results(*pairs):
    return {
        "results": [
            {"event_id": i, "status": s, "detail": d} for i, s, d in pairs
        ]
    }


# ---------------------------------------------------------------------------
# request shape
# ---------------------------------------------------------------------------


def test_request_shape_url_header_timeout():
    session = FakeSession(FakeResponse(200, results(("id-1", "applied", ""))))
    client = CkopsClient(URL, KEY, session=session)

    client.send([ev(1)])

    call = session.calls[0]
    assert call["url"] == "https://ckops.example.test/api/ingest/jobmanagerck/events"
    assert call["headers"]["X-CKOPS-Key"] == KEY and "X-Client-Version" not in call["headers"]
    assert len(call["headers"]["X-Request-ID"]) == 32
    assert call["timeout"] == ckops_client.REQUEST_TIMEOUT
    assert call["json"] == {"events": [ev(1)]}
    assert call["allow_redirects"] is False
    assert call["stream"] is True


def test_send_names_the_client_version_when_given() -> None:
    session = FakeSession(FakeResponse(200, results(("id-1", "applied", ""))))
    CkopsClient(URL, KEY, session=session, client_version="2.5.0").send([ev(1)])
    headers = session.calls[0]["headers"]
    assert headers["X-Client-Version"] == "jobmanagerck/2.5.0" and set(headers) == {"X-CKOPS-Key", "X-Client-Version", "X-Request-ID"}


def test_empty_batch_makes_no_request():
    session = FakeSession()
    result = CkopsClient(URL, KEY, session=session).send([])
    assert result.outcome == ckops_client.OUTCOME_OK
    assert session.calls == []


def test_batch_over_100_is_refused():
    client = CkopsClient(URL, KEY, session=FakeSession())
    with pytest.raises(ValueError):
        client.send([ev(i) for i in range(101)])


@pytest.mark.parametrize("url,key", [("", KEY), (URL, "")])
def test_empty_url_or_key_is_refused(url, key):
    with pytest.raises(ValueError):
        CkopsClient(url, key, session=FakeSession())


def test_repr_hides_key():
    assert KEY not in repr(CkopsClient(URL, KEY, session=FakeSession()))


# ---------------------------------------------------------------------------
# 200 rows
# ---------------------------------------------------------------------------


def test_200_applied_and_duplicate_are_removed():
    body = results(("id-1", "applied", ""), ("id-2", "duplicate", "seen"))
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(200, body)))

    result = client.send([ev(1), ev(2)])

    assert result.outcome == ckops_client.OUTCOME_OK
    assert result.is_success
    assert result.remove_ids == frozenset({"id-1", "id-2"})
    assert result.applied_ids == frozenset({"id-1"})
    assert result.parked == ()
    assert result.status_code == 200


def test_200_rejected_is_parked_with_detail():
    body = results(("id-1", "applied", ""), ("id-2", "rejected", "unknown job"))
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(200, body)))

    result = client.send([ev(1), ev(2)])

    assert result.outcome == ckops_client.OUTCOME_OK
    assert result.remove_ids == frozenset({"id-1"})
    assert result.parked == (("id-2", "unknown job"),)


def test_200_missing_event_id_is_kept():
    body = results(("id-1", "applied", ""))
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(200, body)))

    result = client.send([ev(1), ev(2)])

    assert result.remove_ids == frozenset({"id-1"})
    assert "id-2" not in result.remove_ids
    assert all(p[0] != "id-2" for p in result.parked)


def test_200_unknown_status_and_foreign_ids_are_kept():
    body = results(("id-1", "weird", ""), ("other", "applied", ""))
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(200, body)))

    result = client.send([ev(1)])

    assert result.remove_ids == frozenset()
    assert result.parked == ()


@pytest.mark.parametrize(
    "response",
    [FakeResponse(200, bad_json=True), FakeResponse(200, {"nope": 1}), FakeResponse(200, [])],
)
def test_200_bad_body_is_retry(response):
    client = CkopsClient(URL, KEY, session=FakeSession(response))
    result = client.send([ev(1)])
    assert result.outcome == ckops_client.OUTCOME_RETRY
    assert result.remove_ids == frozenset()


# ---------------------------------------------------------------------------
# error rows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403])
def test_auth_error_keeps_all(status):
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(status)))
    result = client.send([ev(1), ev(2)])
    assert result.outcome == ckops_client.OUTCOME_AUTH_ERROR
    assert result.remove_ids == frozenset()
    assert result.parked == ()
    assert result.status_code == status


@pytest.mark.parametrize("status", [400, 413, 422])
def test_bad_request_batch_splits(status):
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(status)))
    result = client.send([ev(1), ev(2)])
    assert result.outcome == ckops_client.OUTCOME_SPLIT
    assert result.remove_ids == frozenset()
    assert result.parked == ()


@pytest.mark.parametrize("status", [400, 413, 422])
def test_bad_request_single_is_parked(status):
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(status)))
    result = client.send([ev(7)])
    assert result.outcome == ckops_client.OUTCOME_REJECTED
    assert result.parked == (("id-7", f"HTTP {status}"),)


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, 404, 302])
def test_transient_status_is_retry(status):
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(status)))
    result = client.send([ev(1), ev(2)])
    assert result.outcome == ckops_client.OUTCOME_RETRY
    assert result.remove_ids == frozenset()
    assert result.parked == ()


@pytest.mark.parametrize(
    "exc", [ConnectionError("down"), TimeoutError("slow"), OSError("dns")]
)
def test_network_error_is_retry(exc):
    client = CkopsClient(URL, KEY, session=FakeSession(exc))
    result = client.send([ev(1)])
    assert result.outcome == ckops_client.OUTCOME_RETRY
    assert result.status_code is None


def test_requests_exception_is_retry():
    requests = pytest.importorskip("requests")
    exc = requests.ConnectionError("refused")
    client = CkopsClient(URL, KEY, session=FakeSession(exc))
    assert client.send([ev(1)]).outcome == ckops_client.OUTCOME_RETRY


# ---------------------------------------------------------------------------
# key never logged
# ---------------------------------------------------------------------------


def test_key_never_in_log(caplog):
    caplog.set_level(logging.DEBUG)
    exc = ConnectionError(f"failed with headers X-CKOPS-Key: {KEY}")
    session = FakeSession(
        FakeResponse(200, results(("id-1", "rejected", "bad"), ("id-2", "weird", ""))),
        FakeResponse(401),
        FakeResponse(422),
        FakeResponse(422),
        FakeResponse(503),
        FakeResponse(200, bad_json=True),
        exc,
    )
    client = CkopsClient(URL, KEY, session=session)
    client.send([ev(1), ev(2), ev(3)])
    client.send([ev(1)])
    client.send([ev(1), ev(2)])
    client.send([ev(1)])
    client.send([ev(1)])
    client.send([ev(1)])
    client.send([ev(1)])
    client.close()

    assert caplog.records, "expected some log output"
    assert KEY not in caplog.text
    for record in caplog.records:
        assert KEY not in record.getMessage()
        assert KEY not in str(record.args)


def test_send_result_is_frozen():
    result = SendResult(outcome="ok")
    with pytest.raises(Exception):
        result.outcome = "retry"  # type: ignore[misc]


def test_default_session_is_requests_session(monkeypatch):
    requests = pytest.importorskip("requests")
    created = []

    class Dummy:
        def post(self, *a, **k):
            return FakeResponse(503)

        def close(self):
            created.append("closed")

    monkeypatch.setattr(requests, "Session", lambda: created.append("made") or Dummy())
    client = CkopsClient(URL, KEY)
    assert client.send([ev(1)]).outcome == ckops_client.OUTCOME_RETRY
    client.close()
    assert created == ["made", "closed"]


# ---------------------------------------------------------------------------
# redirects: the key must never follow a 3xx to another host
# ---------------------------------------------------------------------------


def _start_server(handler_cls):
    server = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def test_redirect_is_not_followed_and_key_not_resent(caplog):
    pytest.importorskip("requests")
    second_hits = []

    class Second(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server API
            second_hits.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    second = _start_server(Second)
    target = f"http://127.0.0.1:{second.server_address[1]}/steal"

    class First(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server API
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(307)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    first = _start_server(First)
    client = CkopsClient(f"http://127.0.0.1:{first.server_address[1]}", KEY)
    try:
        with caplog.at_level(logging.DEBUG):
            result = client.send([ev(1)])
    finally:
        client.close()
        first.shutdown()
        second.shutdown()

    assert second_hits == []
    assert result.outcome == ckops_client.OUTCOME_RETRY
    assert result.status_code == 307
    assert not result.remove_ids and not result.parked
    assert "redirect" in caplog.text
    assert KEY not in caplog.text
    assert "/steal" not in caplog.text


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_3xx_keeps_all_and_logs_redirect(status, caplog):
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(status)))
    with caplog.at_level(logging.WARNING):
        result = client.send([ev(1), ev(2)])
    assert result.outcome == ckops_client.OUTCOME_RETRY
    assert result.status_code == status
    assert not result.remove_ids and not result.parked
    assert "redirect" in caplog.text


# ---------------------------------------------------------------------------
# server batch budget for new materials (audit r4-1)
# ---------------------------------------------------------------------------


BUDGET = ckops_client.DETAIL_BATCH_BUDGET


def test_budget_rejection_in_batch_is_kept_and_splits():
    body = results(
        ("id-1", "applied", ""),
        ("id-2", "rejected", BUDGET),
        ("id-3", "rejected", "unknown job"),
    )
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(200, body)))

    result = client.send([ev(1), ev(2), ev(3)])

    assert result.outcome == ckops_client.OUTCOME_SPLIT
    assert result.remove_ids == frozenset({"id-1"})
    assert result.parked == (("id-3", "unknown job"),)


def test_budget_rejection_of_single_event_is_rejected():
    body = results(("id-1", "rejected", BUDGET))
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(200, body)))

    result = client.send([ev(1)])

    assert result.outcome == ckops_client.OUTCOME_REJECTED
    assert result.parked == (("id-1", BUDGET),)
    assert result.detail == BUDGET


def test_budget_detail_matches_ck_ops_backend():
    """Contract: the detail string must match the CK OPS ingest API."""
    import os
    import re

    assert BUDGET == "too many new materials in one batch"
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ingest = os.environ.get("CKOPS_INGEST_PY") or os.path.join(
        os.path.dirname(repo), "CK OPS", "Continental-Kitchens",
        "backend", "app", "api", "ingest.py",
    )
    if not os.path.exists(ingest):
        pytest.skip("CK OPS backend not checked out next to JobManagerCK")
    with open(ingest, encoding="utf-8") as fh:
        match = re.search(
            r"^DETAIL_TOO_MANY_MATERIALS\s*=\s*['\"](.+?)['\"]", fh.read(), re.M
        )
    assert match and match.group(1) == BUDGET


# ---------------------------------------------------------------------------
# read timeout (audit r5-1)
# ---------------------------------------------------------------------------


def test_read_timeout_is_its_own_outcome():
    requests = pytest.importorskip("requests")
    client = CkopsClient(URL, KEY, session=FakeSession(requests.ReadTimeout("slow")))
    result = client.send([ev(1)])
    assert result.outcome == ckops_client.OUTCOME_TIMEOUT
    assert result.status_code is None


def test_connect_timeout_stays_retry():
    requests = pytest.importorskip("requests")
    client = CkopsClient(URL, KEY, session=FakeSession(requests.ConnectTimeout("no")))
    assert client.send([ev(1)]).outcome == ckops_client.OUTCOME_RETRY


def test_read_timeout_covers_slow_large_singles():
    assert ckops_client.REQUEST_TIMEOUT[1] >= 30


# ---------------------------------------------------------------------------
# answer size cap and safe detail text (audit r5-3)
# ---------------------------------------------------------------------------


def test_huge_answer_is_retry_and_not_parsed():
    body = results(("id-1", "applied", "x" * 5_000_000))
    response = FakeResponse(200, body)
    client = CkopsClient(URL, KEY, session=FakeSession(response))
    result = client.send([ev(1)])
    assert result.outcome == ckops_client.OUTCOME_RETRY
    assert result.detail == "answer too large"
    assert result.remove_ids == frozenset()
    assert response.closed


def test_answer_past_deadline_is_retry(monkeypatch):
    monkeypatch.setattr(ckops_client, "ANSWER_DEADLINE_S", -1)
    response = FakeResponse(200, results(("id-1", "applied", "")))
    client = CkopsClient(URL, KEY, session=FakeSession(response))
    result = client.send([ev(1)])
    assert result.outcome == ckops_client.OUTCOME_RETRY
    assert response.closed


class TrickleResponse:
    """A 200 answer that sends one byte, then blocks until it is shut down
    (like a server that sends 1 byte every 25 s)."""

    def __init__(self):
        self.status_code = 200
        self.stopped = threading.Event()
        self.closed = False
        self.raw = self

    def shutdown(self):
        self.stopped.set()

    def iter_content(self, chunk_size=1):
        yield b"{"
        if not self.stopped.wait(10):
            yield b'"late": true}'
            return
        raise OSError("socket shut down")

    def close(self):
        self.closed = True


def _send_in_thread(client, events):
    out = []
    worker = threading.Thread(target=lambda: out.append(client.send(events)))
    worker.start()
    worker.join(5)
    return out


def test_slow_answer_is_cut_at_the_deadline(monkeypatch):
    monkeypatch.setattr(ckops_client, "ANSWER_DEADLINE_S", 0.2)
    response = TrickleResponse()
    client = CkopsClient(URL, KEY, session=FakeSession(response))

    out = _send_in_thread(client, [ev(1)])

    assert out, "send() blocked past the answer deadline"
    assert response.stopped.is_set()
    assert out[0].outcome == ckops_client.OUTCOME_RETRY
    assert out[0].remove_ids == frozenset()
    assert response.closed


def test_trickling_server_is_cut_at_the_deadline(monkeypatch):
    pytest.importorskip("requests")
    monkeypatch.setattr(ckops_client, "ANSWER_DEADLINE_S", 0.5)
    done = threading.Event()

    class Trickle(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server API
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            try:
                while not done.wait(0.1):
                    self.wfile.write(b" ")
                    self.wfile.flush()
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = _start_server(Trickle)
    client = CkopsClient(f"http://127.0.0.1:{server.server_address[1]}", KEY)
    try:
        out = _send_in_thread(client, [ev(1)])
    finally:
        done.set()
        client.close()
        server.shutdown()

    assert out, "send() blocked past the answer deadline"
    assert out[0].outcome == ckops_client.OUTCOME_RETRY
    assert out[0].remove_ids == frozenset()


class NoShutdownResponse:
    """An old urllib3 answer (no ``raw.shutdown``) that is slow but ends."""

    def __init__(self, delay):
        self.status_code = 200
        self.raw = object()
        self.delay = delay
        self.close_threads = []

    def iter_content(self, chunk_size=1):
        yield b'{"results": '
        threading.Event().wait(self.delay)
        yield b"[]}"

    def close(self):
        self.close_threads.append(threading.current_thread())


def test_deadline_without_shutdown_never_closes_from_the_timer(monkeypatch):
    monkeypatch.setattr(ckops_client, "ANSWER_DEADLINE_S", 0.05)
    response = NoShutdownResponse(delay=0.3)
    client = CkopsClient(URL, KEY, session=FakeSession(response))

    result = client.send([ev(1)])

    assert result.outcome == ckops_client.OUTCOME_RETRY
    assert response.close_threads == [threading.current_thread()]


def test_requirements_pin_urllib3_with_shutdown():
    import os
    import re

    path = os.path.join(os.path.dirname(ckops_client.__file__), "requirements.txt")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    match = re.search(r"^urllib3>=(\d+)\.(\d+)", text, re.MULTILINE)
    assert match and (int(match[1]), int(match[2])) >= (2, 3)


def test_error_answer_is_closed():
    response = FakeResponse(503)
    CkopsClient(URL, KEY, session=FakeSession(response)).send([ev(1)])
    assert response.closed


def test_hostile_detail_is_one_short_line(caplog):
    caplog.set_level(logging.WARNING)
    detail = "bad\r\nFAKE LOG LINE \x1b[31mred\u202e\u2028" + "y" * 900_000
    body = results(("id-1", "rejected", detail))
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(200, body)))
    result = client.send([ev(1)])
    ((_event_id, parked_detail),) = result.parked
    assert len(parked_detail) <= 200
    assert parked_detail.startswith("bad FAKE LOG LINE [31mred")
    for text in (parked_detail, caplog.text):
        for bad in ("\r", "\x1b", "\u202e", "\u2028"):
            assert bad not in text
    assert all(len(r.getMessage()) < 400 for r in caplog.records)


def test_hostile_unknown_status_is_logged_short(caplog):
    caplog.set_level(logging.WARNING)
    body = {"results": [{"event_id": "id-1", "status": "\n" * 10 + "z" * 100_000}]}
    client = CkopsClient(URL, KEY, session=FakeSession(FakeResponse(200, body)))
    client.send([ev(1)])
    assert all(len(r.getMessage()) < 400 for r in caplog.records)
    assert "\n" not in caplog.records[-1].getMessage()


def test_safe_text():
    assert ckops_client.safe_text("a\r\n\tb\u200b c") == "a b c"
    assert len(ckops_client.safe_text("x" * 1000)) == 200


def test_send_diagnostics_posts_to_its_route_and_drops_on_failure() -> None:
    session = FakeSession(FakeResponse(200, {}), FakeResponse(404, {}))
    client = CkopsClient(URL, KEY, session=session, client_version="2.6.0")
    assert client.send_diagnostics([{"app": "jobmanagerck"}] * 25) is True
    call = session.calls[0]
    assert call["url"] == "https://ckops.example.test/api/ingest/jobmanagerck/diagnostics"
    assert len(call["json"]["events"]) == ckops_client.MAX_DIAG_BATCH
    assert call["allow_redirects"] is False and call["timeout"] == ckops_client.DIAG_TIMEOUT
    assert client.send_diagnostics([{"app": "jobmanagerck"}]) is False  # 404 from an older CK OPS


def test_send_diagnostics_never_raises_or_logs_the_key(caplog) -> None:
    class Boom:
        def post(self, *a, **k):
            raise ConnectionError(f"failed with headers X-CKOPS-Key: {KEY}")

    caplog.set_level(logging.DEBUG)
    assert CkopsClient(URL, KEY, session=Boom()).send_diagnostics([{"a": 1}]) is False
    assert KEY not in caplog.text
