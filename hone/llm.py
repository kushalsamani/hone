"""LLM backends. A backend is a callable: prompt -> (reply_text, cost_usd or None).

It raises LimitReached when the account's quota is gone (the run stops cleanly and resumes next time),
and LLMError for anything else.

Backends:
  claude  (default)  the local `claude` CLI in print mode, no tools, no customizations loaded
  cmd                any command that reads the prompt on stdin and prints the reply: HONE_LLM_CMD="..."
"""
import json
import os
import re
import shlex
import subprocess
import time

from . import logs

LOG = logs.get('llm')
TIMEOUT = int(os.environ.get('HONE_LLM_TIMEOUT', '600'))
LIMIT_MARKERS = ('reached your', 'usage limit', 'rate limit', 'limit reached', 'switch to another model')


class LLMError(Exception):
    pass


class LimitReached(LLMError):
    pass


class BadReply(LLMError):
    """The model answered, but not with the JSON asked for. The message quotes the start of the reply for the person
    at the terminal; `logged` leaves the model's words out of the log."""

    def __init__(self, what, reply):
        super().__init__('%s: %r' % (what, (reply or '')[:200]))
        self.logged = '%s (%d chars)' % (what, len(reply or ''))


def _limit_hit(msg):
    m = (msg or '').lower()
    return any(k in m for k in LIMIT_MARKERS)


def logged(call, step, model):
    """Wrap a backend so each call leaves one 'llm' record: step, model, time, sizes, tokens, cost and outcome.
    `call` returns (reply, cost, usage); the wrapper returns (reply, cost) like every backend."""
    def wrapped(prompt):
        t0 = time.monotonic()
        try:
            reply, cost, usage = call(prompt)
        except Exception as e:
            LOG.warn('call', step=step, model=model, ok=False, limited=isinstance(e, LimitReached), ms=logs.ms(t0),
                     prompt_chars=len(prompt), **logs.err(e))
            raise
        usage = usage if isinstance(usage, dict) else {}
        LOG.info('call', step=step, model=model, ok=True, ms=logs.ms(t0), prompt_chars=len(prompt),
                 reply_chars=len(reply or ''), input_tokens=usage.get('input_tokens'),
                 output_tokens=usage.get('output_tokens'), cache_read_tokens=usage.get('cache_read_input_tokens'),
                 cache_creation_tokens=usage.get('cache_creation_input_tokens'), cost_usd=cost)
        return reply, cost
    return wrapped


def claude_cli(model, step=None):
    """Call `claude -p`. --safe-mode keeps CLAUDE.md, hooks, skills and plugins out, so the call pays only for
    its own prompt and cannot recurse into hone's own hooks."""
    def call(prompt):
        cmd = ['claude', '-p', '--safe-mode', '--tools', '', '--model', model,
               '--output-format', 'json', '--no-session-persistence']
        try:
            r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=TIMEOUT, cwd='/')
        except FileNotFoundError:
            raise LLMError('the `claude` CLI is not on PATH; install Claude Code or set HONE_LLM=cmd')
        except subprocess.TimeoutExpired:
            raise LLMError('claude timed out after %ss' % TIMEOUT)
        out = None
        try:
            out = json.loads(r.stdout)
        except ValueError:
            pass
        if r.returncode != 0 or out is None or out.get('is_error'):
            msg = str(out.get('result')) if isinstance(out, dict) else (r.stdout.strip() or r.stderr.strip())
            if _limit_hit(msg):
                raise LimitReached(msg[:300])
            raise LLMError('claude rc=%s: %s' % (r.returncode, msg[:300]))
        return out.get('result', ''), out.get('total_cost_usd'), out.get('usage')
    return logged(call, step, model)


def command(cmdline, step=None):
    argv = shlex.split(cmdline)
    if not argv:
        raise LLMError('HONE_LLM_CMD is empty')

    def call(prompt):
        try:
            r = subprocess.run(argv, input=prompt, capture_output=True, text=True, timeout=TIMEOUT)
        except FileNotFoundError:
            raise LLMError('command not found: %s' % argv[0])
        except subprocess.TimeoutExpired:
            raise LLMError('%s timed out after %ss' % (argv[0], TIMEOUT))
        if r.returncode != 0:
            msg = r.stderr.strip() or r.stdout.strip()
            if _limit_hit(msg):
                raise LimitReached(msg[:300])
            raise LLMError('%s rc=%s: %s' % (argv[0], r.returncode, msg[:300]))
        return r.stdout, None, None
    return logged(call, step, argv[0])


def backend(model=None, step=None):
    """`step` (consolidate, dedup, audit, outcomes, promote, validate) labels the backend's calls in the log."""
    kind = os.environ.get('HONE_LLM', 'claude')
    if kind == 'claude':
        return claude_cli(model or os.environ.get('HONE_MODEL', 'sonnet'), step)
    if kind == 'cmd':
        return command(os.environ.get('HONE_LLM_CMD', ''), step)
    raise LLMError('unknown HONE_LLM=%r (use claude or cmd)' % kind)


def extract_json(text):
    """First JSON object in a reply; tolerates ``` fences and a sentence of preamble."""
    if not text:
        return None
    cands = []
    m = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.S)
    if m:
        cands.append(m.group(1))
    i, j = text.find('{'), text.rfind('}')
    if i != -1 and j > i:
        cands.append(text[i:j + 1])
    for c in cands:
        try:
            return json.loads(c)
        except ValueError:
            continue
    return None
