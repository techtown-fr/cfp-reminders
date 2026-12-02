import json
import time
from pathlib import Path

import httpx
import jsonschema
import pytest

from cfp_reminders.display import DAY_SECONDS
from cfp_reminders.meetown import (
    MeetownPostError,
    build_snapshot,
    format_summary,
    post_snapshot,
)

SCHEMA = json.loads(
    (Path(__file__).parent.parent / "schemas" / "cfp-snapshot.schema.json").read_text()
)
URL = "https://meetown.example/api/cfps?trace=SECRETURL"
TOKEN = "SECRETTOKEN"
OK = {
    "created": 2,
    "completed": 1,
    "unchanged": 5,
    "closed": 0,
    "setAside": 1,
    "status": "ok",
}


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    """No real wait between attempts; the pauses asked for are recorded."""
    recorded: list[float] = []
    monkeypatch.setattr("cfp_reminders.meetown.time.sleep", recorded.append)
    return recorded


def _ms(in_days: float) -> int:
    return int((time.time() + in_days * DAY_SECONDS) * 1000)


def _cfp(name: str, *, event_days: tuple[float, ...] = (40,)) -> dict:
    return {
        "link": f"https://cfp.example/{name}",
        "untilDate": _ms(10),
        "conf": {
            "name": name,
            "date": [_ms(d) for d in event_days],
            "hyperlink": f"https://{name.lower()}.example",
            "location": "Nantes (France)",
        },
    }


def _validate(snapshot: dict) -> None:
    jsonschema.Draft202012Validator(
        SCHEMA, format_checker=jsonschema.FormatChecker()
    ).validate(snapshot)


def test_snapshot_matches_schema():
    multi_day = _cfp("DevFest", event_days=(40, 41, 42))
    no_site = _cfp("NoSite")
    no_site["conf"].pop("hyperlink")
    snapshot = build_snapshot([multi_day, no_site], country="France")
    _validate(snapshot)
    first, second = snapshot["cfps"]
    assert first["id"] == first["cfpUrl"] == "https://cfp.example/DevFest"
    assert first["city"] == "Nantes"
    assert first["eventEndDate"] > first["eventStartDate"]
    assert second["eventUrl"] is None


def test_one_day_event_has_null_end_date():
    same_day = _cfp("SameDay", event_days=(40, 40))
    snapshot = build_snapshot([_cfp("OneDay"), same_day], country="France")
    assert [c["eventEndDate"] for c in snapshot["cfps"]] == [None, None]


def test_skips_entries_without_event_date_or_safe_link():
    no_date = _cfp("NoDate")
    no_date["conf"]["date"] = []
    bad_date = _cfp("BadDate")
    bad_date["conf"]["date"] = ["soon"]
    no_link = _cfp("NoLink")
    no_link.pop("link")
    ftp = _cfp("Ftp")
    ftp["link"] = "ftp://cfp.example/x"
    pipe = _cfp("Pipe")
    pipe["link"] = "https://cfp.example/a|b"
    cfps = [no_date, bad_date, no_link, ftp, pipe, _cfp("Kept")]
    snapshot = build_snapshot(cfps, country="France")
    _validate(snapshot)
    assert [c["name"] for c in snapshot["cfps"]] == ["Kept"]


def test_deduplicates_on_cfp_url():
    snapshot = build_snapshot([_cfp("Twice"), _cfp("Twice")], country="France")
    assert len(snapshot["cfps"]) == 1


def test_empty_snapshot_is_still_valid():
    snapshot = build_snapshot([], country="France")
    _validate(snapshot)
    assert snapshot["cfps"] == []


def test_post_sends_bearer_token_and_json(httpx_mock):
    httpx_mock.add_response(
        url=URL,
        method="POST",
        match_headers={"Authorization": f"Bearer {TOKEN}"},
        status_code=202,
        json=OK,
    )
    snapshot = build_snapshot([_cfp("A")], country="France")
    post_summary = post_snapshot(URL, TOKEN, snapshot)
    assert json.loads(httpx_mock.get_request().read()) == snapshot
    assert post_summary == OK


def test_post_sends_invoker_token_for_cloud_run(httpx_mock):
    httpx_mock.add_response(
        url=URL,
        method="POST",
        match_headers={
            "Authorization": f"Bearer {TOKEN}",
            "X-Serverless-Authorization": "Bearer SECRETINVOKER",
        },
        status_code=202,
        json=OK,
    )
    post_snapshot(URL, TOKEN, {}, invoker_token="SECRETINVOKER")


def test_post_without_invoker_token_sends_no_serverless_header(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", status_code=202, json=OK)
    post_snapshot(URL, TOKEN, {})
    assert "X-Serverless-Authorization" not in httpx_mock.get_request().headers


def test_invoker_token_never_appears_in_errors(httpx_mock):
    httpx_mock.add_response(
        url=URL, method="POST", status_code=403, text="bad SECRETINVOKER"
    )
    with pytest.raises(MeetownPostError) as exc:
        post_snapshot(URL, TOKEN, {}, invoker_token="SECRETINVOKER")
    assert "SECRETINVOKER" not in str(exc.value)
    assert "run.invoker" in str(exc.value)


@pytest.mark.parametrize("status", [200, 204, 302, 404, 500])
def test_other_statuses_are_an_error_without_secrets(httpx_mock, status):
    httpx_mock.add_response(url=URL, method="POST", status_code=status)
    with pytest.raises(MeetownPostError) as exc:
        post_snapshot(URL, TOKEN, {})
    assert f"HTTP {status}, expected 202" in str(exc.value)
    assert "SECRET" not in str(exc.value)


@pytest.mark.parametrize("status", [401, 403])
def test_refused_id_token_points_at_audience_and_service_account(httpx_mock, status):
    httpx_mock.add_response(
        url=URL, method="POST", status_code=status, text=f"bad {TOKEN} at {URL}"
    )
    with pytest.raises(MeetownPostError) as exc:
        post_snapshot(URL, TOKEN, {})
    assert f"HTTP {status}" in str(exc.value)
    assert "meetown-ingestion" in str(exc.value)
    assert "SECRET" not in str(exc.value)


def test_400_shows_code_and_first_issues(httpx_mock):
    issues = [{"path": f"cfps.{n}.city", "message": "required"} for n in range(7)]
    httpx_mock.add_response(
        url=URL,
        method="POST",
        status_code=400,
        json={"code": "INVALID_SNAPSHOT", "issues": issues},
    )
    with pytest.raises(MeetownPostError) as exc:
        post_snapshot(URL, TOKEN, {})
    message = str(exc.value)
    assert "HTTP 400" in message
    assert "INVALID_SNAPSHOT" in message
    assert "cfps.0.city: required" in message
    assert "cfps.4.city: required" in message
    assert "cfps.5.city" not in message
    assert "(+2 more)" in message


def test_400_accepts_string_issues_and_message_only_issues(httpx_mock):
    httpx_mock.add_response(
        url=URL,
        method="POST",
        status_code=400,
        json={"code": "X", "issues": ["bad id", {"message": "no date"}, {"a": 1}]},
    )
    with pytest.raises(MeetownPostError) as exc:
        post_snapshot(URL, TOKEN, {})
    assert "bad id; no date; {'a': 1}" in str(exc.value)
    assert "more" not in str(exc.value)


def test_400_masks_secrets_and_bounds_the_output(httpx_mock):
    httpx_mock.add_response(
        url=URL,
        method="POST",
        status_code=400,
        json={
            "code": "C",
            "issues": [f"echo {TOKEN} {URL}\n" + "x" * 500],
        },
    )
    with pytest.raises(MeetownPostError) as exc:
        post_snapshot(URL, TOKEN, {})
    assert "SECRET" not in str(exc.value)
    assert "***" in str(exc.value)
    assert len(str(exc.value)) < 400


@pytest.mark.parametrize("body", ["<html>nope</html>", "[1, 2]", "{}"])
def test_400_without_usable_body_is_still_a_clear_error(httpx_mock, body):
    httpx_mock.add_response(url=URL, method="POST", status_code=400, text=body)
    with pytest.raises(MeetownPostError) as exc:
        post_snapshot(URL, TOKEN, {})
    assert str(exc.value) == "Meetown rejected the snapshot (HTTP 400)"


def test_202_keeps_only_known_counters(httpx_mock):
    httpx_mock.add_response(
        url=URL,
        method="POST",
        status_code=202,
        json={
            "created": 3,
            "closed": True,
            "unchanged": "7",
            "status": "ok" + TOKEN,
            "details": {"email": "someone@example.com"},
        },
    )
    summary = post_snapshot(URL, TOKEN, {})
    assert summary == {"created": 3, "status": "ok***"}


@pytest.mark.parametrize("body", ["accepted", "[1]", ""])
def test_202_without_json_object_is_accepted_with_no_counters(httpx_mock, body):
    httpx_mock.add_response(url=URL, method="POST", status_code=202, text=body)
    assert post_snapshot(URL, TOKEN, {}) == {}


def test_format_summary_lists_counters_in_order():
    assert format_summary(OK) == (
        "created=2, completed=1, unchanged=5, closed=0, setAside=1, status=ok"
    )


def test_empty_id_token_is_refused():
    with pytest.raises(MeetownPostError, match="empty"):
        post_snapshot(URL, "  \n", {})


def test_network_error_hides_url_and_token(httpx_mock):
    for _ in range(3):
        httpx_mock.add_exception(httpx.ConnectError(f"cannot reach {URL} with {TOKEN}"))
    with pytest.raises(MeetownPostError) as exc:
        post_snapshot(URL, TOKEN, {})
    assert "SECRET" not in str(exc.value)
    assert "3 attempts" in str(exc.value)


def test_cold_start_503_is_retried_then_succeeds(httpx_mock, pauses):
    httpx_mock.add_response(url=URL, method="POST", status_code=503, text="starting")
    httpx_mock.add_response(url=URL, method="POST", status_code=504)
    httpx_mock.add_response(url=URL, method="POST", status_code=202, json=OK)
    assert post_snapshot(URL, TOKEN, {})["status"] == "ok"
    assert pauses == [5.0, 15.0]


def test_connect_timeout_is_retried(httpx_mock):
    httpx_mock.add_exception(httpx.ConnectTimeout("slow"))
    httpx_mock.add_response(url=URL, method="POST", status_code=202, json=OK)
    assert post_snapshot(URL, TOKEN, {})["created"] == 2


def test_persistent_503_ends_in_an_error_after_three_attempts(httpx_mock):
    for _ in range(3):
        httpx_mock.add_response(url=URL, method="POST", status_code=503)
    with pytest.raises(MeetownPostError, match="HTTP 503"):
        post_snapshot(URL, TOKEN, {})
    assert len(httpx_mock.get_requests()) == 3


def test_read_timeout_is_not_retried(httpx_mock):
    # Meetown may still be processing: a second snapshot would get a 409
    httpx_mock.add_exception(httpx.ReadTimeout("slow"))
    with pytest.raises(MeetownPostError, match="ReadTimeout"):
        post_snapshot(URL, TOKEN, {})
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("status", [400, 401, 403, 409, 500])
def test_other_refusals_are_not_retried(httpx_mock, status):
    httpx_mock.add_response(url=URL, method="POST", status_code=status)
    with pytest.raises(MeetownPostError):
        post_snapshot(URL, TOKEN, {})
    assert len(httpx_mock.get_requests()) == 1


def test_timeout_leaves_time_for_a_cold_cloud_run():
    from cfp_reminders.meetown import _TIMEOUT

    assert _TIMEOUT.read >= 60
    assert _TIMEOUT.connect <= 15


def test_refuses_plain_http_before_sending_the_token():
    with pytest.raises(MeetownPostError, match="https"):
        post_snapshot("http://meetown.example/api", TOKEN, {})


def test_bad_until_date_skips_the_entry():
    broken = _cfp("Broken")
    broken["untilDate"] = 10**20
    snapshot = build_snapshot([broken, _cfp("Kept")], country="France")
    assert [c["name"] for c in snapshot["cfps"]] == ["Kept"]


def test_strips_whitespace_from_url_and_token(httpx_mock):
    httpx_mock.add_response(
        url=URL,
        method="POST",
        status_code=202,
        match_headers={"Authorization": f"Bearer {TOKEN}"},
    )
    post_snapshot(f"  {URL}\n", f"{TOKEN}\n", {})


def test_non_ascii_token_is_wrapped_without_secret():
    with pytest.raises(MeetownPostError) as exc:
        post_snapshot(URL, "SECRETtoké", {})
    assert "SECRET" not in str(exc.value)
