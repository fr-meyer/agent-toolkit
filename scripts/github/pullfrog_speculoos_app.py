"""Opt-in GitHub.com Checks writer for a trusted host. No credential discovery."""
from contextlib import closing
from dataclasses import asdict
import http.client
from pathlib import Path
import re
import sys
import time
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pullfrog_speculoos_publisher as publisher  # noqa: E402

evidence = publisher.evidence
_CHECKS = {"checks": "write"}
_ALLOWED = (_CHECKS, {**_CHECKS, "metadata": "read"})
_LIMIT = 512 * 1024


def _require(valid):
    if not valid:
        raise ValueError("app_request_blocked")


def _request(method, path, bearer, *, body=None, guard=None):
    """One direct TLS request. No retries, redirects, proxies or raw diagnostics."""
    _require(type(bearer) is str and re.fullmatch(r"[-._~+/A-Za-z0-9]+=*", bearer))
    headers = {"Authorization": "Bearer " + bearer, "User-Agent": "agent-toolkit-speculoos",
               "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10"}
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = evidence._canonical(body)
    with closing(http.client.HTTPSConnection("api.github.com", timeout=10)) as conn:
        conn.set_debuglevel(0)
        conn.connect()
        if guard:
            guard()
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        _require(response.status == {"GET": 200, "POST": 201, "DELETE": 204}[method])
        if method != "DELETE":
            raw = response.read(_LIMIT + 1)
            _require(len(raw) <= _LIMIT)
            return evidence._strict_json(raw)


def _matches(value, expected):
    return publisher._positive(value) and value == expected


class _Writer:
    def __init__(self, approval, app_jwt, current_grant):
        self.pin = approval
        self.app_jwt = app_jwt
        self.current_grant = current_grant
        self.token = self.context = None
        self.sent = False
        self.start, self.wall = time.monotonic(), time.time()

    def _now(self):
        return max(time.time(), self.wall + max(0, time.monotonic() - self.start))

    def _approve(self):
        grant = self.current_grant()
        _require(type(grant) is publisher.Approval and grant == self.pin
                 and all(type(value) is type(getattr(self.pin, key))
                         for key, value in asdict(grant).items())
                 and publisher._future(grant.expires_at, self._now()))
        if self.context:
            _require(self.context["expires_at"] > self._now())
        return grant

    def _repository(self, rows):
        _require(type(rows) is list and len(rows) == 1
                 and _matches(rows[0]["id"], self.pin.repository_id)
                 and rows[0]["full_name"] == evidence.REPO)
        return rows[0]["id"]

    def installation_context(self) -> dict:
        self._approve()
        jwt = self.app_jwt()
        app = _request("GET", "/app", jwt)
        _require(_matches(app["id"], self.pin.app_id) and app["permissions"] in _ALLOWED)
        install = _request("GET", publisher.PREFIX + "/installation", jwt)
        _require(_matches(install["id"], self.pin.installation_id)
                 and _matches(install["app_id"], app["id"]) and install["suspended_at"] is None
                 and install["repository_selection"] == "selected"
                 and install["permissions"] in _ALLOWED)
        if self.token is None:
            issued = _request("POST", f"/app/installations/{install['id']}/access_tokens", jwt,
                              body={"repository_ids": [self.pin.repository_id],
                                    "permissions": _CHECKS}, guard=self._approve)
            # Capture before validation so even an over-scoped grant is revoked.
            self.token = issued["token"]
            self.expiry = evidence._timestamp(issued["expires_at"])
            self.permissions = issued["permissions"]
            _require(0 < self.expiry - self._now() <= 3600 and self.permissions in _ALLOWED
                     and issued["repository_selection"] == "selected")
            if "repositories" in issued:
                self._repository(issued["repositories"])
        inventory = _request("GET", "/installation/repositories?per_page=2", self.token)
        _require(_matches(inventory["total_count"], 1))
        repository_id = self._repository(inventory["repositories"])
        grant = self._approve()
        _require(self.expiry > self._now())
        self.context = dict(app_id=app["id"], installation_id=install["id"],
                            operator_id=grant.operator_id, active=True, repository_ids=[repository_id],
                            permissions=self.permissions, expires_at=self.expiry)
        return self.context

    def create_check_run(self, path, payload, *, context, before_send):
        external_id = payload["external_id"]
        _require(not self.sent and self.context is not None and context == self.context
                 and path == publisher.PREFIX + "/check-runs"
                 and re.fullmatch(r"speculoos:v1:[0-9a-f]{64}", external_id)
                 and payload == dict(name=evidence.CHECK_NAME, head_sha=self.pin.head_sha,
                                     external_id=external_id, status="completed", conclusion="success"))
        self.sent = True

        def guard():
            self._approve()
            before_send(self._approve)

        return _request("POST", path, self.token, body=payload, guard=guard)

    def revoke(self):
        if self.token is not None:
            token, self.token = self.token, None
            _request("DELETE", "/installation/token", token)


def publish_with_app(reader, download, *, approval: publisher.Approval, ledger: Path,
                     app_jwt: Callable[[], str],
                     current_grant: Callable[[], publisher.Approval]) -> dict:
    """Use a host-signed App JWT and a separately authenticated live operator grant."""
    writer = _Writer(approval, app_jwt, current_grant)
    try:
        return publisher.publish_check(reader, download, writer, approval=approval, ledger=ledger)
    except Exception:
        raise evidence.EvidenceError("app_publication_unconfirmed") from None
    finally:
        try:
            writer.revoke()
        except Exception:
            raise evidence.EvidenceError("app_revocation_unconfirmed") from None
