"""Read-only: which conversations did today's tests create? Writes a run file for waswa_eval_cleanup.py."""
import sys, json, glob, os; sys.path.insert(0, '.')
from dotenv import load_dotenv; load_dotenv('.env')
import psycopg2
TEST_PREFIXES = ('1a1db65e', '86fe34eb', '0a53806e', 'f8e17a96', '3f20c477')
ADHOC = ['fba3cebd', 'b26f32c1', '430a021f', '513f9ad0', 'fdf549a9', '5d754001', 'c6b9e422',
         '9ac20188', 'a14864cd', 'fcb95fe1', '7df9e9f6', 'a902c816', '9d9467d6', 'b24a1916', '56baa6cd']
known = set()
for f in glob.glob('tests/waswa_eval/runs/acceptance-20261130-*.json'):
    if f.endswith('-payloads.json'): continue
    known |= set((json.load(open(f, encoding='utf-8')).get('created') or {}).get('conversations') or [])
c = psycopg2.connect(os.environ['DATABASE_URL']); c.set_session(readonly=True); cur = c.cursor()
cur.execute("""SELECT c.conversation_uid, c.account_uid, c.surface, c.status, c.started_at::date,
       (SELECT count(*) FROM dll_waswa_messages m WHERE m.conversation_uid=c.conversation_uid),
       (SELECT count(*) FROM dll_waswa_feedback f WHERE f.conversation_uid=c.conversation_uid)
  FROM dll_waswa_conversations c WHERE c.started_at::date = CURRENT_DATE""")
rows = cur.fetchall()
by_uid = {r[0]: r for r in rows}
adhoc_full = {u for u in by_uid if any(u.startswith(p) for p in ADHOC)}
wanted = known | adhoc_full
ok, refused = [], []
for uid in sorted(wanted):
    r = by_uid.get(uid)
    if r is None: refused.append((uid, 'not found today (already gone, or not today)')); continue
    if not r[1].startswith(TEST_PREFIXES): refused.append((uid, 'NOT a test account: ' + r[1][:8])); continue
    if r[6]: refused.append((uid, 'has feedback rows')); continue
    ok.append(r)
others = [r for r in rows if r[0] not in wanted]
print('today: %d conversations in the database' % len(rows))
print('to delete: %d (from %d in run files + %d one-off), %d messages' % (len(ok), len(known), len(adhoc_full), sum(r[5] for r in ok)))
from collections import Counter
print('  by account:', dict(Counter(r[1][:8] for r in ok)))
print('refused:', len(refused)); [print('  ', u[:8], why) for u, why in refused[:20]]
print('today but NOT ours (left alone): %d' % len(others)); [print('  ', r[0][:8], r[1][:8], r[2], r[5], 'msgs') for r in others]
cur.execute("SELECT message_uid FROM dll_waswa_messages WHERE conversation_uid = ANY(%s)", ([r[0] for r in ok],))
msgs = [m[0] for m in cur.fetchall()]
out = sys.argv[1]
json.dump({'started_at': 'cleanup of 2026-11-30 Waswa test conversations', 'kind': 'cleanup-manifest',
           'created': {'conversations': [r[0] for r in ok], 'messages': msgs}}, open(out, 'w', encoding='utf-8'), indent=1)
print('manifest:', out, len(msgs), 'messages')
