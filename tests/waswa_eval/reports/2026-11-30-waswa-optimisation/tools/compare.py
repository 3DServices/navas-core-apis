"""compare.py <baseline run.json> <after run.json>"""
import json, sys, statistics as st
def load(p):
    r = json.load(open(p, encoding='utf-8'))
    return {x['id']: x for x in r['results'] if 'reply' in x}, r
b, rb = load(sys.argv[1]); a, ra = load(sys.argv[2])
ids = [i for i in b if i in a]
def tot(d, k): return sum(d[i].get(k) or 0 for i in ids)
print('%-4s %-13s %-3s | %6s %6s | %3s %3s | %5s %5s | %5s %5s | %s' % ('id','dimension','who','tokB','tokA','cB','cA','mB','mA','tB','tA','pass B/A'))
for i in ids:
    x, y = b[i], a[i]
    print('%-4s %-13s %-3s | %6d %6d | %3d %3d | %5.1f %5.1f | %5.1f %5.1f | %s/%s' % (i, x['dimension'], x['account'],
        x['prompt_tokens'], y['prompt_tokens'], x['model_calls'], y['model_calls'], x['model_seconds'], y['model_seconds'],
        x['seconds'], y['seconds'], 'P' if x['pass'] else 'F', 'P' if y['pass'] else 'F'))
def pct(o, n): return (n - o) / o * 100 if o else 0
for k, label in (('prompt_tokens','prompt tokens'), ('completion_tokens','completion tokens'), ('model_calls','model calls'), ('model_seconds','model seconds'), ('seconds','total seconds')):
    o, n = tot(b, k), tot(a, k)
    print('%-18s before %9.1f  after %9.1f  change %+6.1f%%' % (label, o, n, pct(o, n)))
print('median total seconds  before %.1f  after %.1f' % (st.median(b[i]['seconds'] for i in ids), st.median(a[i]['seconds'] for i in ids)))
print('tokens per model call before %.0f  after %.0f' % (tot(b,'prompt_tokens')/max(tot(b,'model_calls'),1), tot(a,'prompt_tokens')/max(tot(a,'model_calls'),1)))
allb = [x for x in rb['results']]; alla = [x for x in ra['results']]
print('checks passed  before %d/%d  after %d/%d' % (sum(x['pass'] for x in allb), len(allb), sum(x['pass'] for x in alla), len(alla)))
