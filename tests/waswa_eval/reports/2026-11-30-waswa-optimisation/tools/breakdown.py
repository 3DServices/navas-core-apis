"""Token breakdown of recorded model payloads: python breakdown.py <payloads.json>"""
import json, sys, collections
d = json.load(open(sys.argv[1], encoding='utf-8'))
tot = collections.Counter(); tok_total = 0; calls = 0; cached = 0
for cid, entries in d.items():
    for e in entries:
        p, u = e['payload'] or {}, e['usage'] or {}
        msgs = p.get('messages') or []
        parts = collections.Counter()
        last_user = max(i for i, m in enumerate(msgs) if m.get('role') == 'user')
        for i, m in enumerate(msgs):
            c = m.get('content') or ''
            size = len(c) + (len(json.dumps(m.get('tool_calls'))) if m.get('tool_calls') else 0)
            role = m.get('role')
            if i == 0: k = '1 stored system prompt'
            elif i == 1: k = '2 account context'
            elif role == 'system' and (c.startswith('Fleet') or '"units"' in c or 'figures:' in c or 'prefetch' in c.lower() or c.lstrip().startswith('{') or 'returned' in c[:200] and '{' in c):
                k = '4 prefetched fleet data'
            elif role == 'system': k = '3 code-added instructions'
            elif role == 'tool': k = '6 tool results'
            elif role == 'assistant' and m.get('tool_calls'): k = '5 tool calls'
            elif i < last_user: k = '7 history'
            else: k = '8 question'
            parts[k] += size
        parts['9 tool definitions'] += len(json.dumps(p.get('tools') or []))
        chars = sum(parts.values()); pt = int(u.get('prompt_tokens') or 0)
        if not pt: continue
        calls += 1; tok_total += pt
        cached += int(((u.get('prompt_tokens_details') or {}).get('cached_tokens')) or 0)
        for k, v in parts.items(): tot[k] += pt * v / chars
print('%d model calls, %d prompt tokens (avg %d per call), cached %d' % (calls, tok_total, tok_total / max(calls, 1), cached))
for k in sorted(tot): print('  %-28s %7d tok  %5.1f%%' % (k, tot[k], 100 * tot[k] / tok_total))
