"""Offline HTTP contract tests through the real one-shot publisher."""
from dataclasses import replace
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import pullfrog_speculoos_app as app
import test_pullfrog_speculoos_publisher as fixtures

INSTALL = app.publisher.PREFIX + "/installation"
MINT = "/app/installations/555/access_tokens"
INVENTORY = "/installation/repositories?per_page=2"
CREATE = app.publisher.PREFIX + "/check-runs"
REVOKE = "/installation/token"
APP_AUTH, INSTALL_AUTH = "synthetic.app.signature", "synthetic-installation"
Error = app.evidence.EvidenceError


class Connection:
    def __init__(self, case, host, timeout):
        case.assertEqual((host, timeout), ("api.github.com", 10))
        self.case = case

    def set_debuglevel(self, level):
        self.case.assertEqual(level, 0)

    def connect(self):
        self.case.on_connect()

    def request(self, method, path, *, headers, body):
        case = self.case
        case.calls.append((method, path, json.loads(body) if body else None))
        expected = APP_AUTH if path in ("/app", INSTALL, MINT) else INSTALL_AUTH
        case.assertEqual(headers["Authorization"], "Bearer " + expected)
        self.path = path
        self.status = case.status.get(path, {"GET": 200, "POST": 201, "DELETE": 204}[method])
        if path == CREATE and self.status == 201:
            case.fixture.data[fixtures.CHECKS] = dict(total_count=1, check_runs=[case.fixture.check])
        case.after_request(path)

    def getresponse(self):
        return self

    def read(self, bound):
        return json.dumps(self.case.responses[self.path]).encode()[:bound]

    def close(self):
        self.case.closed += 1


class AppTest(unittest.TestCase):
    def setUp(self):
        self.fixture = f = fixtures.PublisherTest()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.grant = f.pin
        self.calls, self.status, self.closed = [], {}, 0
        self.on_connect = lambda: None
        self.after_request = lambda path: None
        permissions = {"checks": "write", "metadata": "read"}
        repository = dict(id=42, full_name=app.evidence.REPO)
        self.responses = {
            "/app": dict(id=444, permissions=permissions),
            INSTALL: dict(id=555, app_id=444, suspended_at=None, permissions=permissions,
                          repository_selection="selected"),
            MINT: dict(token=INSTALL_AUTH, expires_at=fixtures.iso(3600),
                       repository_selection="selected", permissions=permissions,
                       repositories=[repository]),
            INVENTORY: dict(total_count=1, repositories=[repository]),
            CREATE: f.check,
        }
        self.enterContext(patch.object(app.http.client, "HTTPSConnection",
                                      side_effect=lambda *a, **kw: Connection(self, *a, **kw)))

    def publish(self):
        return app.publish_with_app(self.fixture, lambda _: self.fixture.raw,
            approval=self.fixture.pin, ledger=self.fixture.ledger,
            app_jwt=lambda: APP_AUTH, current_grant=lambda: self.grant)

    def count(self, path):
        return sum(row[1] == path for row in self.calls)

    def test_exact_installation_and_one_check_then_revoke(self):
        receipt = self.publish()
        self.assertEqual(receipt["delivery"], "created")
        self.assertFalse(receipt["merge_allowed"])
        self.assertNotIn(INSTALL_AUTH, str(receipt))
        self.assertEqual([row for row in self.calls if row[0] != "GET"], [
            ("POST", MINT, {"repository_ids": [42], "permissions": {"checks": "write"}}),
            ("POST", CREATE, {k: v for k, v in self.fixture.check.items() if k not in ("id", "app")}),
            ("DELETE", REVOKE, None)])
        self.assertEqual(self.closed, len(self.calls))
        self.assertEqual(self.publish()["delivery"], "existing")
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (1, 2))

    def test_external_grant_is_exact_and_checked_before_authentication(self):
        for change in (dict(operator_id=98), dict(artifact_id=223), dict(run_attempt=True),
                       dict(head_sha=fixtures.MAIN), dict(expires_at=fixtures.NOW)):
            self.grant = replace(self.fixture.pin, **change)
            with self.subTest(change=change), self.assertRaises(Error):
                self.publish()
        self.assertFalse(self.calls)

    def test_bad_app_or_installation_cannot_mint(self):
        broad = {"checks": "write", "contents": "read"}
        for path, change in (("/app", dict(id=445)), ("/app", dict(permissions=broad)),
                             (INSTALL, dict(id=556)), (INSTALL, dict(app_id=True)),
                             (INSTALL, dict(suspended_at=fixtures.iso(-1))),
                             (INSTALL, dict(repository_selection="all")),
                             (INSTALL, dict(permissions=broad))):
            with self.subTest(change=change), patch.dict(self.responses[path], change), \
                    self.assertRaises(Error):
                self.publish()
        self.assertEqual(self.count(MINT), 0)

    def test_malformed_scope_or_expiry_revokes_even_before_signature(self):
        for path, change in (
            (MINT, dict(permissions={"checks": "write", "issues": "write"})),
            (MINT, dict(permissions={"checks": "read"})), (MINT, dict(repository_selection="all")),
            (MINT, dict(expires_at="invalid")), (MINT, dict(expires_at=fixtures.iso(0))),
            (MINT, dict(expires_at=fixtures.iso(7200))), (MINT, dict(repositories=[])),
            (INVENTORY, dict(total_count=True)), (INVENTORY, dict(total_count=2)),
            (INVENTORY, dict(repositories=[dict(id=43, full_name=app.evidence.REPO)])),
            (INVENTORY, dict(repositories=[dict(id=42, full_name="wrong/repository")]))):
            self.calls.clear()
            with self.subTest(change=change), patch.dict(self.responses[path], change), \
                    self.assertRaises(Error):
                self.publish()
            self.assertEqual((self.count(MINT), self.count(CREATE), self.count(REVOKE)), (1, 0, 1))
        self.fixture.signature.assert_not_called()

    def test_installation_suspension_after_verification_blocks_publication(self):
        def suspend(*args, **kwargs):
            self.responses[INSTALL]["suspended_at"] = fixtures.iso(-1)
        self.fixture.signature.side_effect = suspend
        with self.assertRaises(Error):
            self.publish()
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (0, 1))

    def test_revocation_while_opening_post_connection_blocks_send(self):
        def revoke():
            if self.count(INVENTORY) == 2:
                self.grant = None
        self.on_connect = revoke
        with self.assertRaises(Error):
            self.publish()
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (0, 1))

    def test_main_changed_during_installation_refresh_prevents_create(self):
        def drift(path):
            if path == INVENTORY and self.count(path) == 2:
                self.fixture.data[fixtures.PREFIX + "/git/ref/heads/main"]["object"]["sha"] = fixtures.HEAD
        self.after_request = drift
        with self.assertRaises(Error):
            self.publish()
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (0, 1))

    def test_main_changed_during_final_installation_refresh_invalidates_receipt(self):
        def drift(path):
            if path == INVENTORY and self.count(path) == 3:
                self.fixture.data[fixtures.PREFIX + "/git/ref/heads/main"]["object"]["sha"] = fixtures.HEAD
        self.after_request = drift
        with self.assertRaises(Error):
            self.publish()
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (1, 1))

    def test_dev_changed_while_connecting_prevents_create(self):
        def drift():
            if self.count(INVENTORY) == 2:
                self.fixture.data[fixtures.PREFIX + "/git/ref/heads/dev"]["object"]["sha"] = fixtures.HEAD
        self.on_connect = drift
        with self.assertRaises(Error):
            self.publish()
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (0, 1))

    def test_run_becoming_stale_while_connecting_prevents_create(self):
        self.fixture.data[fixtures.PREFIX + "/actions/runs/111"].update(
            created_at=fixtures.iso(-3599), run_started_at=fixtures.iso(-3598),
            updated_at=fixtures.iso(-3597))
        def elapse():
            if self.count(INVENTORY) == 2:
                self.fixture.now += 10
        self.on_connect = elapse
        with self.assertRaises(Error):
            self.publish()
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (0, 1))

    def test_artifact_expiry_during_final_grant_read_prevents_create(self):
        self.fixture.data[fixtures.PREFIX + "/actions/artifacts/222"]["expires_at"] = fixtures.iso(3)
        def grant():
            if self.fixture.reads[fixtures.PREFIX + "/pulls/108"] == 3:
                self.fixture.now += 10
            return self.grant
        with self.assertRaises(Error):
            app.publish_with_app(self.fixture, lambda _: self.fixture.raw,
                approval=self.fixture.pin, ledger=self.fixture.ledger,
                app_jwt=lambda: APP_AUTH, current_grant=grant)
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (0, 1))

    def test_late_existing_check_is_reconciled_without_duplicate(self):
        def observed():
            if self.count(INVENTORY) == 2:
                self.fixture.data[fixtures.CHECKS] = dict(total_count=1, check_runs=[self.fixture.check])
        self.on_connect = observed
        self.assertEqual(self.publish()["delivery"], "reconciled")
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (0, 1))

    def test_lost_create_response_reconciles_without_second_attempt(self):
        def lose(path):
            if path == CREATE:
                raise TimeoutError(INSTALL_AUTH)
        self.after_request = lose
        self.assertEqual(self.publish()["delivery"], "reconciled")
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (1, 1))

    def test_redirect_never_followed_or_retried(self):
        self.status[CREATE] = 307
        for _ in range(2):
            with self.assertRaises(Error):
                self.publish()
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (1, 2))
        self.assertTrue(all(path in self.responses or path == REVOKE for _, path, _ in self.calls))

    def test_error_body_and_transport_exception_are_redacted(self):
        def fail(path):
            if path == INVENTORY:
                raise Error(INSTALL_AUTH)
        self.after_request = fail
        with self.assertRaises(Error) as error:
            self.publish()
        self.assertEqual(str(error.exception), "app_publication_unconfirmed")
        self.assertEqual(self.count(REVOKE), 1)

    def test_failed_revoke_cannot_report_success(self):
        self.status[REVOKE] = 403
        with self.assertRaisesRegex(Error, "^app_revocation_unconfirmed$"):
            self.publish()
        self.assertEqual((self.count(CREATE), self.count(REVOKE)), (1, 1))


if __name__ == "__main__":
    unittest.main()
