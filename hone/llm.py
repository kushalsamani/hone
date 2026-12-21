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

TIMEOUT = int(os.environ.get('HONE_LLM_TIMEOUT', '600'))
LIMIT_MARKERS = ('reached your', 'usage limit', 'rate limit', 'limit reached', 'switch to another model')


class LLMError(Exception):
    pass


class LimitReached(LLMError):
    pass


def _limit_hit(msg):
    m = (msg or '').lower()
    return any(k in m for k in LIMIT_MARKERS)


def claude_cli(model):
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
        return out.get('result', ''), out.get('total_cost_usd')
    return call


def command(cmdline):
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
        return r.stdout, None
    return call


def backend(model=None):
    kind = os.environ.get('HONE_LLM', 'claude')
    if kind == 'claude':
        return claude_cli(model or os.environ.get('HONE_MODEL', 'sonnet'))
    if kind == 'cmd':
        return command(os.environ.get('HONE_LLM_CMD', ''))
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
