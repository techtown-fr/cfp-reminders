from __future__ import annotations

import time
from datetime import UTC, datetime

import httpx

from cfp_reminders.chat import safe_link
from cfp_reminders.display import format_deadline

SOURCE = "developers.events"
AUDIENCE = "meetown-ingestion"
SUMMARY_COUNTERS = ("created", "completed", "unchanged", "closed", "setAside")
MAX_ISSUES = 5
_DAY = "%Y-%m-%d"

# A cold Cloud Run instance (scale to zero) can take tens of seconds to start and
# answer: wait for it rather than give up after a few seconds.
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 120
# Pauses before the 2nd and 3rd attempt. Only what proves the snapshot was not
# processed is retried (connection failure, 502/503/504 from the Cloud Run frontend);
# a read timeout is not, since Meetown may still be processing it (a second snapshot
# would get a 409).
RETRY_DELAYS = (5.0, 15.0)
RETRY_STATUSES = (502, 503, 504)
_TIMEOUT = httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT)


class MeetownPostError(Exception):
    """Meetown call failed. The message never contains the URL or the ID token."""


def _to_entry(cfp: dict) -> dict | None:
    conf = cfp["conf"]
    link = safe_link(cfp.get("link"))
    dates = conf.get("date")
    if not link or not dates or not conf.get("name"):
        return None
    try:
        deadline = format_deadline(cfp["untilDate"], _DAY)
        start = format_deadline(min(dates), _DAY)
        end = format_deadline(max(dates), _DAY)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return {
        "id": link,
        "name": conf["name"],
        "cfpUrl": link,
        "cfpDeadline": deadline,
        "eventUrl": safe_link(conf.get("hyperlink")),
        "eventStartDate": start,
        "eventEndDate": end if end != start else None,
        "city": conf["location"].split(" (")[0],
    }


def build_snapshot(cfps: list[dict], *, country: str) -> dict:
    """Full snapshot of the given open CFPs, in the shape of cfp-snapshot.schema.json."""
    entries: list[dict] = []
    seen: set[str] = set()
    for cfp in cfps:
        entry = _to_entry(cfp)
        if entry and entry["id"] not in seen:
            seen.add(entry["id"])
            entries.append(entry)
    return {
        "source": SOURCE,
        "generatedAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "country": country,
        "cfps": entries,
    }


def _clean(text: object, secrets: tuple[str, ...], limit: int = 200) -> str:
    """One short line from an untrusted response, with the secrets masked."""
    line = " ".join(str(text).split())
    for secret in secrets:
        line = line.replace(secret, "***")
    return line[:limit]


def _issue(issue: object) -> str:
    if isinstance(issue, dict):
        path, message = issue.get("path"), issue.get("message")
        if path and message:
            return f"{path}: {message}"
        if message:
            return str(message)
    return str(issue)


def _json(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _rejection(response: httpx.Response, secrets: tuple[str, ...]) -> str:
    """Contract violation (400): the `code` and the first `issues` of the answer."""
    body = _json(response)
    message = "Meetown rejected the snapshot (HTTP 400)"
    if body.get("code"):
        message += f", code {_clean(body['code'], secrets, 80)}"
    issues = body.get("issues")
    if isinstance(issues, list) and issues:
        shown = "; ".join(_clean(_issue(i), secrets) for i in issues[:MAX_ISSUES])
        more = len(issues) - MAX_ISSUES
        message += f": {shown}" + (f" (+{more} more)" if more > 0 else "")
    return message


def post_snapshot(
    url: str, id_token: str, snapshot: dict, invoker_token: str | None = None
) -> dict[str, int | str]:
    """POST the snapshot with a Google ID token; return Meetown's counters.

    `meetown-api` is a private Cloud Run service: Cloud Run reads a second Google
    ID token, issued for the API's own URL, in `X-Serverless-Authorization`
    (`invoker_token`) before the request reaches Meetown, which reads `id_token`
    (audience meetown-ingestion) in `Authorization`.

    Only the counters of SUMMARY_COUNTERS (and `status`) are returned, never the
    raw body. Raises MeetownPostError, whose message never has the URL or token.
    """
    url, id_token = url.strip(), id_token.strip()
    invoker_token = (invoker_token or "").strip()
    if not url.startswith("https://"):
        raise MeetownPostError("URL must use https")
    if not id_token:
        raise MeetownPostError("ID token is empty")
    secrets = tuple(secret for secret in (url, id_token, invoker_token) if secret)
    headers = {"Authorization": f"Bearer {id_token}"}
    if invoker_token:
        headers["X-Serverless-Authorization"] = f"Bearer {invoker_token}"
    response = None
    for attempt, delay in enumerate((0.0, *RETRY_DELAYS)):
        if delay:
            time.sleep(delay)
        last = attempt == len(RETRY_DELAYS)
        try:
            response = httpx.post(url, json=snapshot, headers=headers, timeout=_TIMEOUT)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            if last:
                raise MeetownPostError(
                    f"request failed ({type(e).__name__}) after {attempt + 1} attempts"
                ) from None
            continue
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
            # str(e) can embed the URL or the request headers; ValueError: non-ASCII token
            raise MeetownPostError(f"request failed ({type(e).__name__})") from None
        if response.status_code in RETRY_STATUSES and not last:
            continue
        break
    assert response is not None
    if response.status_code == 400:
        raise MeetownPostError(_rejection(response, secrets))
    if response.status_code in (401, 403):
        raise MeetownPostError(
            f"Meetown answered HTTP {response.status_code}: ID token refused "
            f"(check its audience, {AUDIENCE}, the service account, and, for "
            "an HTML answer from Cloud Run, the invoker token and the account's "
            "run.invoker role)"
        )
    if response.status_code != 202:
        raise MeetownPostError(
            f"Meetown answered HTTP {response.status_code}, expected 202"
        )
    body = _json(response)
    summary: dict[str, int | str] = {
        key: body[key]
        for key in SUMMARY_COUNTERS
        if isinstance(body.get(key), int) and not isinstance(body.get(key), bool)
    }
    if isinstance(body.get("status"), str):
        summary["status"] = _clean(body["status"], secrets, 40)
    return summary


def format_summary(summary: dict[str, int | str]) -> str:
    """`created=2, unchanged=5, status=ok`, in the order of the response keys."""
    return ", ".join(f"{key}={value}" for key, value in summary.items())
