"""Offline adapter regressions. No endpoint, credential, reservation or live approval."""
import copy
import hashlib
import json
import sys
import threading
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from test_pullfrog_standalone_decision import request
import pullfrog_standalone_contract as contract
import pullfrog_standalone_decision as decision
import pullfrog_standalone_openai as direct


def answer():
    return dict(model=direct.MODEL, usage=dict(input_tokens=25, output_tokens=7),
                answers=[dict(type='choice', name='next_action', choice='ask_human',
                              confidence=.71, probabilities=[
                                  dict(value='ask_human', probability=.82),
                                  dict(value='no_action', probability=.18)])])


class ResponseTests(unittest.TestCase):
    def parse(self, obj):
        return direct.parse_answer(direct.decode_response(direct.encoded(obj)),
                                   name='next_action', options=['ask_human', 'no_action'])

    def test_distinct_bounded_confidence_and_probability(self):
        self.assertEqual(self.parse(answer()), 'ask_human')
        raw = answer()
        raw['answers'] = [dict(type='refusal', name='next_action')]
        self.assertIsNone(self.parse(raw))

    def test_invalid_model_usage_choices_and_scores(self):
        for path, value in [
                (('model',), 'other'), (('usage', 'input_tokens'), True),
                (('usage', 'output_tokens'), -1), (('answers',), []),
                (('answers', 0, 'choice'), 'unauthorized'),
                (('answers', 0, 'choice'), 'no_action'),
                (('answers', 0, 'name'), 'other'), (('answers', 0, 'confidence'), True),
                (('answers', 0, 'confidence'), 1.1),
                (('answers', 0, 'probabilities', 0, 'value'), 'no_action'),
                (('answers', 0, 'probabilities', 1, 'probability'), .55)]:
            raw = target = answer()
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.parse(raw)

    def test_strict_json(self):
        for raw in [b'{"a":{"b":1,"b":2}}', b'NaN', b'1e400', b'9007199254740992',
                    b'[' * 35 + b']' * 35, b' ' * 1000001]:
            with self.assertRaises(ValueError):
                direct.decode_response(raw)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.now, self.monotonic = 150, 10.0
        self.cancel = threading.Event()
        self.events = []
        self.exit = lambda: None
        self.status = 200
        self.raw = direct.encoded(answer())
        r = request()
        evidence = {'binding': contract.binding(r), 'worker': {'deadline': 175}}
        self.payload = dict(schema=decision.V2_INPUT_SCHEMA, binding=contract.binding(r),
                            evidence_digest=contract.digest(evidence), evidence=evidence,
                            request=r, rubric=decision.V2_RUBRIC,
                            rubric_version=decision.V2_RUBRIC_VERSION,
                            eligible_actions=['ask_human', 'no_action'])
        clock = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.monotonic)
        # Replace the entire optional network module. No real client can open.
        http = SimpleNamespace(AsyncClient=self.client, AsyncHTTPTransport=self.transport,
                               Timeout=float)
        for change in (patch.object(direct, 'time', clock), patch.dict(sys.modules, httpx=http)):
            change.start()
            self.addCleanup(change.stop)

    def transport(self, **kwargs):
        self.assertEqual(kwargs, dict(retries=0, trust_env=False))
        return self

    @asynccontextmanager
    async def client(self, **kwargs):
        self.assertIs(kwargs['transport'], self)
        self.assertIs(kwargs['trust_env'], False)
        self.assertIs(kwargs['follow_redirects'], False)
        yield self
        self.exit()

    @asynccontextmanager
    async def stream(self, method, endpoint, *, content, headers):
        self.events.append(('send', method, endpoint, content))
        async def chunks():
            yield self.raw
        yield SimpleNamespace(status_code=self.status, aiter_raw=chunks)

    def admit(self, manifest):
        self.events.append(('admit', manifest))
        return True

    def provider(self, **kwargs):
        return direct.OpenAIDecisions(**(dict(
            api_key='offline-only', expected_payload_digest=contract.digest(self.payload),
            deadline_monotonic=80, cancel=self.cancel, host_identity='test-only',
            pre_post=self.admit) | kwargs))

    def test_v2_roundtrip_pinned_body_admission_before_send_and_single_use(self):
        provider = self.provider()
        result = decision.evaluate_v2(self.payload['request'], self.payload['evidence'],
                                      eligible_actions=self.payload['eligible_actions'],
                                      provider=provider, now=self.now)
        self.assertEqual(result['next_action'], 'ask_human')
        self.assertEqual([e[0] for e in self.events], ['admit', 'send'])
        _, method, endpoint, body = self.events[1]
        manifest = self.events[0][1]
        self.assertEqual((method, endpoint), ('POST', direct.ENDPOINT))
        self.assertEqual(manifest['request_sha256'], hashlib.sha256(body).hexdigest())
        self.assertEqual(manifest['payload_digest'], contract.digest(self.payload))
        self.assertEqual(manifest['binding'], self.payload['binding'])
        self.assertEqual(manifest['deadline_monotonic'], 35)
        self.assertEqual(json.loads(json.loads(body)['input']), self.payload)
        self.assertNotIn('offline-only', repr((result, manifest, provider.receipt)))
        self.assertEqual(provider.receipt['cost_status'], 'unknown_reserved')
        self.assertIsNone(provider._key)
        with self.assertRaises(ValueError):
            provider(self.payload)
        self.assertEqual(len(self.events), 2)

    def test_refused_response_grants_no_action(self):
        raw = answer()
        raw['answers'] = [dict(type='refusal', name='next_action')]
        self.raw = direct.encoded(raw)
        result = self.provider()(self.payload)
        self.assertEqual(result['status'], 'refused')
        self.assertNotIn('next_action', result)

    def test_invalid_input_never_calls_admission(self):
        for mutate in ('changed_payload', 'evidence', 'expired', 'one_option'):
            provider = self.provider()
            copy_in = copy.deepcopy(self.payload)
            if mutate == 'changed_payload':
                copy_in['eligible_actions'].reverse()
            elif mutate == 'evidence':
                copy_in['evidence']['worker']['deadline'] += 1
            elif mutate == 'expired':
                provider = self.provider(deadline_monotonic=self.monotonic)
            else:
                copy_in['eligible_actions'].pop()
                provider = self.provider(expected_payload_digest=contract.digest(copy_in))
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                provider(copy_in)
            self.assertIsNone(provider._key)
        self.assertFalse(self.events)

    def test_admission_must_be_true_and_last_moment_checks_apply(self):
        for kind in ('deny', 'cancel', 'deadline', 'wall_expiry'):
            def reserve(manifest):
                if kind == 'deny':
                    return 1
                if kind == 'cancel':
                    self.cancel.set()
                if kind == 'deadline':
                    self.monotonic = manifest['deadline_monotonic']
                if kind == 'wall_expiry':
                    self.now = 175
                return True
            self.now, self.monotonic = 150, 10.0
            self.cancel.clear()
            provider = self.provider(pre_post=reserve)
            with self.subTest(kind=kind):
                self.assertNotIn('next_action', provider(self.payload))
                self.assertIs(provider.receipt['post_started'], False)
                self.assertIsNone(provider._key)
        self.assertFalse(self.events)

    def test_late_cancel_timeout_and_close_failure_discard_choice(self):
        for kind in ('cancel', 'timeout', 'close'):
            def cleanup():
                if kind == 'cancel':
                    self.cancel.set()
                elif kind == 'timeout':
                    raise TimeoutError()
                else:
                    raise OSError('private error text')
            self.exit = cleanup
            self.cancel.clear()
            provider = self.provider()
            with self.subTest(kind=kind):
                result = provider(self.payload)
                self.assertNotIn('next_action', result)
                self.assertNotEqual(result['status'], 'ok')
                self.assertNotIn('private error text', repr(provider.receipt))
                self.assertEqual(provider.receipt['cost_status'], 'unknown_reserved')

    def test_ambiguous_or_invalid_reply_never_retried(self):
        for status, raw in [(302, b''), (429, b''), (200, b'bad'), (200, b'x' * 1000001)]:
            self.events.clear()
            self.status, self.raw = status, raw
            provider = self.provider()
            with self.subTest(status=status):
                result = provider(self.payload)
                self.assertNotIn('next_action', result)
                self.assertEqual(len(self.events), 2)
                self.assertEqual(provider.receipt['cost_status'], 'unknown_reserved')
                self.assertIsNone(provider._key)
