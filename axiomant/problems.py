"""Turn provider failures into safe, actionable messages.

Provider text is only used for classification. It may quote credentials or
prompts, so it stays in the server log and is never returned to the browser.
"""
import re

BILLING = {'openai': 'https://platform.openai.com/settings/organization/billing/',
           'openrouter': 'https://openrouter.ai/settings/credits',
           'mistral': 'https://console.mistral.ai/billing'}
NAMES = {'openai': 'OpenAI', 'openrouter': 'OpenRouter', 'xai': 'xAI', 'elevenlabs': 'ElevenLabs',
         'mistral': 'Mistral'}
CREDITS = ('insufficient_quota', 'no credits', 'insufficient credit', 'credit balance', 'out of credits',
           'exceeded your current quota', 'requires more credits', 'billing_hard_limit', 'billing hard limit')
CONTEXT = ('context_length', 'context length', 'maximum context', 'context window', 'prompt is too long')
SAFETY = ('content_policy', 'content policy', 'moderation', 'safety system', 'content_filter', 'flagged')
BUSY = ('overloaded', 'server_error', 'temporarily unavailable', 'no available', 'at capacity')


def explain(provider, status=None, text='', *, kind=''):
    """Return a message for a known situation, otherwise None."""
    text = text.lower()
    name = NAMES.get(provider, provider or 'The provider')
    suffix = f' (HTTP {status})' if status else ''

    def has(markers):
        return any(m in text for m in markers)

    if status == 402 or has(CREDITS):
        link = BILLING.get(provider)
        return f'{name}: no credits left{suffix}. Top up' + (f' at {link}' if link else ' your account') + '.'
    if status == 401 or 'invalid_api_key' in text or 'authentication failed' in text:
        return f'{name} rejected the API key{suffix}. Check the key in the server environment, then restart Axiomant.'
    if has(CONTEXT):
        return f'This chat is too long for the model{suffix}. Use /compact, start a new chat or choose a larger model.'
    if has(SAFETY):
        return f'{name} declined this request under its content rules{suffix}. Rephrase it or use other images.'
    if status == 403:
        return f'{name} denied access{suffix}. This account may not be enabled for the model.'
    if status == 404:
        return f'{name} does not offer this model or endpoint{suffix}. Choose another model.'
    if status == 429 or 'rate limit' in text or 'rate_limit' in text:
        return f'{name} is limiting requests{suffix}. Wait a minute and try again, or choose another model.'
    if status == 413:
        return f'The request is too large for {name}{suffix}. Send fewer or smaller files.'
    if kind == 'timeout' or status in (408, 504):
        return f'{name} did not answer in time{suffix}. Try again. The provider may still have processed the request.'
    if kind == 'connection':
        return f'Cannot reach {name}. Check the server network or whether the local model server is running.'
    if (status and status >= 500) or has(BUSY):
        return f'{name} has a temporary problem{suffix}. Try again shortly or choose another model.'
    if status in (400, 422):
        return f'{name} did not accept the request{suffix}. Try other settings or another model. Details are in the server log.'
    return None


def from_response(provider, response, fallback):
    """Classify a failed streaming HTTP response using a bounded body."""
    body = bytearray()
    try:
        for chunk in response.iter_bytes(4096):
            body.extend(chunk)
            if len(body) >= 16384:
                break
    except Exception:  # The status alone is still useful.
        pass
    return explain(provider, response.status_code, body.decode('utf8', 'replace')) or fallback


def from_exception(exc, cfg):
    """Describe a failed chat turn, including an equivalent model if available."""
    status, texts, kind, seen = None, [], '', set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        name = type(current).__name__.lower()
        status = status or getattr(current, 'status_code', None)
        texts += [str(current), str(getattr(current, 'code', '') or '')]
        if 'timeout' in name:
            kind = 'timeout'
        elif not kind and 'connect' in name:
            kind = 'connection'
        current = current.__cause__
    text = ' '.join(texts)
    if not isinstance(status, int):
        found = re.search(r'\b(?:http|error code:|status)\s*(\d{3})\b', text, re.I)
        status = int(found[1]) if found else None
    spec = next((m for m in cfg.catalog if m.id == cfg.llm.model), None)
    provider = spec.provider if spec else 'the model endpoint'
    message = explain(provider, status, text, kind=kind)
    if message is None:
        return 'The turn failed unexpectedly. Try again. Details are in the server log.'
    if spec and ('no credits' in message or 'API key' in message or 'limiting' in message):
        tail = spec.id.split('/')[-1]
        other = next((m for m in cfg.catalog if m.enabled and m.id != spec.id and m.output == spec.output
                      and m.provider != spec.provider and m.id.split('/')[-1] == tail and m.resolve_api_key()), None)
        if other:
            message += f' Or choose “{other.label}” via {NAMES.get(other.provider, other.provider)}.'
    return message



def macos_status(checks):
    """Return advisory macOS status for the operator; never a release gate."""
    matches = [c for c in checks if c.get('name') == 'macos']
    if not matches:
        return {'status':'pending','summary':'macOS advisory test has not reported yet.'}
    current = matches[-1]
    result = current.get('conclusion') or current.get('status') or 'pending'
    summary = ('macOS advisory test passed; it does not gate this deployment.' if result == 'success'
               else f'macOS advisory test: {result}. Review the CI log for real macOS issues; it does not gate this deployment.')
    return {'status':result,'summary':summary}
