"""Observe and optionally delete administrator-approved, idle Keycloak DCR clients."""

import argparse
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

UUID_PATTERN = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
IDLE_TIME = timedelta(days=30)
MAX_OBSERVATION_GAP = timedelta(hours=36)
PAGE_SIZE = 100
TIMEOUT_SECONDS = 10
ACTIVITY_EVENTS = {"LOGIN", "CODE_TO_TOKEN", "REFRESH_TOKEN", "CLIENT_LOGIN", "TOKEN_EXCHANGE"}


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Keycloak:
    def __init__(self, base_url: str, realm: str, username: str, password: str):
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("KEYCLOAK_ADMIN_URL must be an HTTP(S) origin")
        self.origin = base_url.rstrip("/")
        self.realm_path = f"/admin/realms/{quote(realm, safe='')}"
        self.path = f"{self.realm_path}/clients"
        self.opener = build_opener(NoRedirects())
        self.token = ""
        response = self.request(
            "/realms/master/protocol/openid-connect/token",
            method="POST",
            form={
                "grant_type": "password",
                "client_id": "admin-cli",
                "username": username,
                "password": password,
            },
        )
        self.token = response.get("access_token") if isinstance(response, dict) else None
        if not isinstance(self.token, str) or not self.token:
            raise RuntimeError("Keycloak returned no admin access token")

    def request(self, path: str, *, method="GET", form=None, expect=200):
        data = urlencode(form).encode() if form else None
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        request = Request(self.origin + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                if response.status != expect:
                    raise RuntimeError(f"Unexpected Keycloak HTTP {response.status} for {method}")
                return response.read() if expect == 204 else json.load(response)
        except (URLError, OSError, ValueError) as exc:
            raise RuntimeError(f"Keycloak {method} failed ({type(exc).__name__})") from exc

    def clients(self) -> list[dict]:
        clients = []
        first = 0
        while True:
            page = self.request(f"{self.path}?first={first}&max={PAGE_SIZE}")
            if not isinstance(page, list) or any(not isinstance(item, dict) for item in page):
                raise RuntimeError("Keycloak returned an invalid clients page")
            clients.extend(page)
            if len(page) < PAGE_SIZE:
                return clients
            first += len(page)

    def session_counts(self, internal_id: str) -> tuple[int, int]:
        counts = []
        for endpoint in ("session-count", "offline-session-count"):
            response = self.request(f"{self.path}/{internal_id}/{endpoint}")
            count = response.get("count") if isinstance(response, dict) else None
            if type(count) is not int or count < 0:
                raise RuntimeError(f"Keycloak returned an invalid {endpoint}")
            counts.append(count)
        return counts[0], counts[1]

    def delete_client(self, internal_id: str) -> None:
        self.request(f"{self.path}/{internal_id}", method="DELETE", expect=204)

    def activity_history_ready(self) -> bool:
        config = self.request(f"{self.realm_path}/events/config")
        if not isinstance(config, dict) or config.get("eventsEnabled") is not True:
            return False
        retention = config.get("eventsExpiration")
        event_types = config.get("enabledEventTypes")
        return (
            type(retention) is int
            and (retention == 0 or retention >= IDLE_TIME.total_seconds())
            and isinstance(event_types, list)
            and ACTIVITY_EVENTS.issubset(event_types)
        )

    def active_since(self, client_id: str, since: datetime) -> bool:
        # The Keycloak JPA event store returns the newest event first.
        query = urlencode({"client": client_id, "max": 1})
        events = self.request(f"{self.realm_path}/events?{query}")
        if not isinstance(events, list) or len(events) > 1:
            raise RuntimeError("Keycloak returned an invalid client activity response")
        if not events:
            return False
        event = events[0]
        if not isinstance(event, dict) or event.get("clientId") != client_id:
            raise RuntimeError("Keycloak returned activity for the wrong client")
        timestamp = event.get("time")
        if type(timestamp) is not int or timestamp <= 0:
            raise RuntimeError("Keycloak returned an invalid client activity timestamp")
        return timestamp >= int(since.timestamp() * 1000)


def _candidate_clients(api: Keycloak) -> dict[str, str]:
    candidates = {}
    for client in api.clients():
        internal_id, client_id = client.get("id"), client.get("clientId")
        if (
            isinstance(internal_id, str)
            and isinstance(client_id, str)
            and UUID_PATTERN.fullmatch(internal_id)
            and UUID_PATTERN.fullmatch(client_id)
        ):
            candidates[internal_id] = client_id
    return candidates


def _observe_client(api, internal_id, client_id, previous, now, apply):
    online, offline = api.session_counts(internal_id)
    if online or offline:
        return None, "active"

    since = now
    if previous and previous["client_id"] == client_id:
        last = datetime.fromisoformat(previous["checked_at"])
        if timedelta(0) <= now - last <= MAX_OBSERVATION_GAP:
            since = datetime.fromisoformat(previous["idle_since"])
    if api.active_since(client_id, since):
        return None, "active"
    observation = {
        "client_id": client_id,
        "idle_since": since.isoformat(),
        "checked_at": now.isoformat(),
    }
    if now - since < IDLE_TIME:
        return observation, "observing"
    if not apply:
        return observation, "eligible"
    online, offline = api.session_counts(internal_id)
    if online or offline or api.active_since(client_id, since):
        return None, "active"
    api.delete_client(internal_id)
    return None, "deleted"


def observe_clients(
    api: Keycloak,
    approved: set[str],
    state: dict,
    now: datetime,
    *,
    apply: bool = False,
) -> tuple[dict, list[dict]]:
    """Use consecutive successful observations and check again before deletion."""
    next_state, report = {}, []
    history_ready = not approved or api.activity_history_ready()
    for internal_id, client_id in sorted(_candidate_clients(api).items()):
        row = {"id": internal_id, "client_id": client_id, "status": "unapproved"}
        if internal_id in approved and not history_ready:
            row["status"] = "history_unavailable"
        elif internal_id in approved:
            try:
                observation, result = _observe_client(
                    api, internal_id, client_id, state.get(internal_id), now, apply
                )
                row["status"] = result
                if observation:
                    next_state[internal_id] = observation
                    row["idle_since"] = observation["idle_since"]
            except (KeyError, ValueError, RuntimeError) as exc:
                row.update(status="check_failed", error=str(exc))
        report.append(row)
    return next_state, report


def _save_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _approved_ids(path: Path) -> set[str]:
    if not path.exists():
        return set()
    approved = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        internal_id = line.partition("#")[0].strip()
        if internal_id:
            if not UUID_PATTERN.fullmatch(internal_id):
                raise ValueError(f"Invalid internal client ID in {path}")
            approved.add(internal_id)
    return approved


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("/data/mcp-gateway/dcr-cleanup"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Delete eligible clients")
    mode.add_argument("--dry-run", "-n", action="store_true", help="Only write the report (default)")
    args = parser.parse_args()

    from fcntl import LOCK_EX, LOCK_NB, flock

    os.umask(0o077)
    data_dir = args.state_dir
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    state_path = data_dir / "observations.json"
    report_path = data_dir / "report.json"
    with (data_dir / "lock").open("a", encoding="utf-8") as lock:
        flock(lock, LOCK_EX | LOCK_NB)
        now = datetime.now(UTC)
        apply = args.apply or (not args.dry_run and (data_dir / "apply").is_file())
        realm = os.getenv("KEYCLOAK_REALM", "mcp-gateway")
        origin = os.environ["KEYCLOAK_ADMIN_URL"]
        instance = {"origin": origin.rstrip("/"), "realm": realm}
        document = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        state = document["clients"] if document.get("instance") == instance else {}
        try:
            api = Keycloak(
                origin, realm, os.environ["KEYCLOAK_ADMIN"], os.environ["KEYCLOAK_ADMIN_PASSWORD"]
            )
            approved = _approved_ids(data_dir / "approved-ids.txt")
            next_state, report = observe_clients(api, approved, state, now, apply=apply)
        except (KeyError, RuntimeError, ValueError) as exc:
            _save_json(state_path, {"instance": instance, "clients": {}})
            _save_json(report_path, {"checked_at": now.isoformat(), "error": str(exc), "clients": []})
            raise SystemExit(str(exc)) from None
        _save_json(state_path, {"instance": instance, "clients": next_state})
        _save_json(report_path, {
            "checked_at": now.isoformat(),
            "mode": "apply" if apply else "report",
            "clients": report,
        })
    print(f"DCR cleanup checked {len(report)} clients. Report: {report_path}")


if __name__ == "__main__":
    main()
