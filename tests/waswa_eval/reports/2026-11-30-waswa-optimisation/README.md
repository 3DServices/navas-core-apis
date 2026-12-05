# Waswa optimisation and prompt v10 — evaluation record, 30 Nov 2026

Everything here is local and uncommitted, pending review. Production still runs
prompt v9 (`dll_waswa_prompts`, active row untouched).

## Method

`scripts/waswa_acceptance.py` asks 34 questions through the real
`/assistant/chat` route (in-process), as five real accounts: super_admin (SA),
internal admin (ADM), Transport analyst with no permissions (ANL), Customer A
(5 vehicles) and Customer B (35 vehicles, 9 geofences). Answers are checked
against NAVAS ground truth read at the same moment. It also probes the console
routes for each role. Every model call is recorded with its token usage
(`*-payloads.json`).

Draft prompts are tested with `--prompt-file`, which substitutes the prompt in
the test process only. Runs 3b, 4, 5 and 6 set the rate/spend limits to 0
(off) in the test process's environment only, because earlier runs had used up
the test accounts' allowances (the limits were working).

## Runs (`runs/`)

| File | What |
|---|---|
| 1-baseline | Code before the optimisation |
| 2-optimised-first | First optimised version (exposed the S2/S8 regressions) |
| 3-optimised-final (+3b rerun, 3c merged) | Optimised code after fixes; 10 questions refused by the rate limits were re-run in 3b |
| 4-v9-current-code | Final code with the active v9 prompt |
| 5-v10-draft | Final code with the v10 draft |
| 6-timing-* | Six questions, v9 and v10 interleaved twice, to separate prompt from provider-speed drift |

`tools/compare.py A.json B.json` prints the per-question comparison;
`tools/breakdown.py X-payloads.json` the prompt-token breakdown.

## Results

**Optimisation (1 → 3c), questions answered correctly in both (27):** prompt
tokens −17%, model calls −9%, model time −16%. Fleet questions: tokens −43%,
model calls −37%. Checks 58/63 → 61/63 (judged by hand).

**Prompt v10 vs v9 (4 → 5, all 34 questions):** prompt tokens −5.7% (−7% per
call), checks 59/63 → 62/63 (63/63 and 62/63 once the U3 harness bug — "35."
read as a decimal — is discounted). Interleaved timing (6): tokens −8.2%, model
time +6% — within run-to-run variation, so no speed change either way.

## Cleanup

`cleanup-manifest.json` lists exactly what was deleted (290 conversations, 516
messages, 657 evidence rows, 7 transparency rows); `cleanup-result.txt` is the
script's output. Kept: conversation b26f32c1 (a test conversation later
continued by real CMS use, 14 turns) and three conversations not created by
these tests. Audit-log rows (`WASWA_CLIENT_READ`) were not deleted: the audit
log is hash-chained.
