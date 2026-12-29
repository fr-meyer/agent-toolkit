"""Single-use direct Decisions adapter. Owner supplies credential, original aggregate
monotonic deadline, cancellation Event, payload pin and durable pre-POST admission.
No credential discovery, retry, fallback or cost inference. Receipts are private.
"""
import asyncio
import copy
import hashlib
import json
import math
import threading
import time
import pullfrog_standalone_contract as contract
import pullfrog_standalone_decision as decision

ENDPOINT = 'https://api.openai.com/v1/decisions'
MODEL = 'gpt-6-luna'

def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()

def validate_payload(p):
    decision._bounded(p, 150000)
    if set(p) != {'schema','binding','evidence_digest','rubric_version','rubric','request','evidence','eligible_actions'}:
        raise ValueError('payload keys')
    captured = []
    decision.evaluate_v2(p['request'], p['evidence'], eligible_actions=p['eligible_actions'],
        now=int(time.time()), provider=lambda value: captured.append(value))
    if not captured or encoded(captured[0]) != encoded(p):
        raise ValueError('payload contract')
    return copy.deepcopy(p)

def validate_response(value):
    nodes = 0
    def visit(v, depth=0):
        nonlocal nodes
        nodes += 1
        if nodes > 20000 or depth > 32:
            raise ValueError('response structure bound')
        if v is None or type(v) is bool:
            return
        if type(v) is int:
            if abs(v) > 9007199254740991:
                raise ValueError('unsafe response integer')
        elif type(v) is float:
            if not math.isfinite(v):
                raise ValueError('nonfinite response number')
        elif type(v) is str:
            if len(v.encode()) > 1000000:
                raise ValueError('response string bound')
        elif type(v) in (dict, list):
            if type(v) is dict:
                if any(type(k) is not str for k in v):
                    raise ValueError('response key')
                children = v.values()
            else:
                children = v
            for child in children:
                visit(child, depth+1)
        else:
            raise ValueError('response type')
    visit(value)


def decode_response(data):
    if type(data) is not bytes or len(data) > 1000000:
        raise ValueError('response bytes bound')
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate response key')
            result[key] = value
        return result
    def constant(value):
        raise ValueError('nonfinite JSON constant')
    value = json.loads(data, object_pairs_hook=pairs, parse_constant=constant)
    validate_response(value)
    return value


def parse_answer(raw, *, name, options):
    """Validate real choice response. Usable offline with retained actual bytes."""
    validate_response(raw)
    if type(raw) is not dict or raw.get('model') != MODEL:
        raise ValueError('model')
    usage = raw.get('usage')
    if type(usage) is not dict or any(type(usage.get(k)) is not int or usage[k] < 0 for k in ('input_tokens','output_tokens')):
        raise ValueError('unknown usage')
    answers = raw.get('answers')
    if type(answers) is not list or len(answers) != 1:
        raise ValueError('answers')
    a = answers[0]
    if type(a) is not dict or a.get('name') != name:
        raise ValueError('question')
    if a.get('type') == 'refusal' and set(a) == {'type','name'}:
        return None
    if set(a) != {'type','name','choice','confidence','probabilities'} or a['type'] != 'choice':
        raise ValueError('answer type')
    def probability(v):
        return type(v) in (float,int) and math.isfinite(v) and 0 <= v <= 1
    if type(a['choice']) is not str or a['choice'] not in options or not probability(a['confidence']):
        raise ValueError('choice')
    ps = a['probabilities']
    if type(ps) is not list or len(ps) != len(options):
        raise ValueError('probabilities')
    values = {}
    for p in ps:
        if (type(p) is not dict or set(p) != {'value','probability'} or type(p['value']) is not str
                or p['value'] not in options or p['value'] in values or not probability(p['probability'])):
            raise ValueError('probability entry')
        values[p['value']] = p['probability']
    # Confidence is a separate API field, not the selected option probability.
    # Keep both bounded and retain normalized option/argmax consistency checks.
    if (abs(sum(values.values())-1) > .001
            or values[a['choice']] < max(values.values())):
        raise ValueError('probability consistency')
    return a['choice']

class OpenAIDecisions:
    """Injected synchronous callable. One invocation, at most one POST.

    pre_post(manifest) returns EXACT True only after host/destination/provider,
    original binding/deadline and finite attempt/cost reservation checks plus
    durable side-effect intent. No automatic replay. Parent reconciles all
    post_started receipts, including rejection/cancel/timeout, as unknown cost.
    """
    def __init__(self, *, api_key, expected_payload_digest, deadline_monotonic,
                 cancel, host_identity, pre_post):
        if (type(api_key) is not str or not api_key or any(ord(c)<32 for c in api_key)
                or type(expected_payload_digest) is not str or len(expected_payload_digest)!=64
                or not callable(pre_post) or type(host_identity) is not str or not host_identity
                or not callable(getattr(cancel,'is_set',None))
                or type(deadline_monotonic) not in (float,int) or not math.isfinite(deadline_monotonic)):
            raise ValueError('explicit runtime inputs required')
        self._key, self._expected, self._deadline = api_key, expected_payload_digest, deadline_monotonic
        self._cancel, self._host, self._admit = cancel, host_identity, pre_post
        self._claim = threading.Lock()
        self._used = False
        self.receipt = None

    def __call__(self, payload):
        with self._claim:
            if self._used:
                raise ValueError('single use; reconcile intent before another attempt')
            self._used = True
        self.receipt = dict(post_started=False, cost_status='not_sent')
        try:
            return self._invoke(payload)
        except Exception as exc:
            self.receipt['failure'] = type(exc).__name__
            raise
        finally:
            self._key = None

    def _invoke(self, payload):
        p = validate_payload(payload)
        digest = contract.digest(p)
        if digest != self._expected:
            raise ValueError('original payload mismatch')
        wall, mono = time.time(), time.monotonic()
        worker = p['evidence'].get('worker')
        worker_deadline = worker.get('deadline') if type(worker) is dict else None
        if type(worker_deadline) is not int or not 0 < worker_deadline <= 9007199254740991:
            raise ValueError('invalid original worker deadline')
        deadline = min(self._deadline, mono+p['request']['expires_at']-wall,
                       mono+worker_deadline-wall)
        self.receipt.update(deadline_monotonic=deadline,
            original_deadline_monotonic=self._deadline,
            original_worker_deadline=worker_deadline,
            original_request_expires_at=p['request']['expires_at'])
        if deadline <= mono:
            raise ValueError('expired original deadline')
        body = encoded(dict(model=MODEL, input=encoded(p).decode(), questions=[dict(
            type='choice', name='next_action', instructions=p['rubric'],
            choices=[dict(value=a) for a in p['eligible_actions']])]))
        if len(p['eligible_actions'])<2 or len(body)>500000:
            raise ValueError('at least two eligible choices required; no invented options')
        result = dict(schema=decision.V2_PROVIDER_SCHEMA, status='unavailable', binding=p['binding'],
            evidence_digest=p['evidence_digest'], rubric_version=decision.V2_RUBRIC_VERSION,
            provenance=dict(provider='openai',model=MODEL))
        self.receipt = dict(payload_digest=digest, request_sha256=hashlib.sha256(body).hexdigest(),
            endpoint=ENDPOINT, model=MODEL, host_identity=self._host, deadline_monotonic=deadline,
            original_deadline_monotonic=self._deadline, original_worker_deadline=worker_deadline,
            original_request_expires_at=p['request']['expires_at'],
            post_started=False,cost_status='not_sent')
        def check_active():
            if self._cancel.is_set():
                raise asyncio.CancelledError()
            remaining = min(deadline - time.monotonic(),
                            min(worker_deadline, p['request']['expires_at']) - time.time())
            if not math.isfinite(remaining) or remaining <= 0:
                raise TimeoutError()
            return remaining

        async def run():
            remaining = check_active()
            import httpx
            async with asyncio.timeout(remaining):
                async with httpx.AsyncClient(trust_env=False,follow_redirects=False,
                    transport=httpx.AsyncHTTPTransport(retries=0,trust_env=False),
                    timeout=httpx.Timeout(min(30,remaining))) as client:
                    manifest = dict(self.receipt,binding=p['binding'],request_budget=p['request']['budget'],
                        provider='openai',request_bytes=len(body),response_cap=1000000)
                    check_active()
                    if self._admit(copy.deepcopy(manifest)) is not True:
                        raise ValueError('admission denied')
                    check_active()
                    self.receipt.update(post_started=True,cost_status='unknown_reserved')
                    async with client.stream('POST',ENDPOINT,content=body,headers={
                        'Authorization':'Bearer '+self._key,'Content-Type':'application/json',
                        'Accept-Encoding':'identity'}) as response:
                        self.receipt['http_status'] = response.status_code
                        data = bytearray()
                        async for chunk in response.aiter_raw():
                            check_active()
                            if len(data)+len(chunk)>1000000:
                                raise ValueError('response cap')
                            data.extend(chunk)
                        self.receipt['response_bytes'] = bytes(data)
                        self.receipt['response_sha256'] = hashlib.sha256(data).hexdigest()
                        if response.status_code!=200:
                            return
                        raw = decode_response(bytes(data))
                        self.receipt['raw_response'] = raw
                        self.receipt['usage'] = raw.get('usage') if type(raw) is dict else None
                        action = parse_answer(raw,name='next_action',options=p['eligible_actions'])
                        # Wait for both context managers and cancellation cleanup
                        # before exposing any recommendation to the controller.
                        return {'status': 'refused'} if action is None else {
                            'status': 'ok', 'next_action': action}
        async def guarded():
            task = asyncio.create_task(run())
            try:
                while not task.done():
                    if self._cancel.is_set():
                        task.cancel()
                    await asyncio.wait({task},timeout=.02)
                return await task
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        try:
            outcome = asyncio.run(guarded())
            check_active()
            if outcome is not None:
                result.update(outcome)
        except asyncio.CancelledError:
            result['status'] = 'cancelled'
            self.receipt['failure'] = 'cancelled'
        except TimeoutError:
            self.receipt['failure'] = 'deadline'
        except Exception as exc:
            result['status'] = 'error'
            self.receipt['failure'] = type(exc).__name__
        finally:
            self._key = None
        return result
