# Postmortem: two real-model scoring runs left no score

- **Dates:** 16 and 17 November 2026
- **Impact:** the language-model backend still has no measured
  score against a real model. Nothing was published, nothing
  wrong was published, and no user-facing system was affected.
- **Status:** cause of the first failure unknown; the second
  failure was rate limits and busy responses. The fix for "no
  evidence" is in ROADMAP M4.2. Whether and how to rerun is
  Abraham's choice (ROADMAP M4.1).
- **Written:** 12 December 2026, from the facts recorded in
  `docs/progress.md` at the time. Blameless: this is about the
  runner, not about who scheduled it.

## What happened

| When (Pacific) | What |
| --- | --- |
| 16 Nov, 00:50 | A scheduled job launched the Gemini scoring run (model `gemini-3.8-flash`) just after the free key's daily quota reset. About 70 seconds later it was checked: the process was alive and its first call was in flight. |
| 16 Nov, ~01:05 | The next check found no runner process, an empty log (0 bytes) and no results file. A full run takes 1.5 to 2 hours, so it had died some time after its first minute, without writing anything. |
| 17 Nov, 00:50 | A relaunch, this time writing its log as it went and keeping a launch record. |
| 17 Nov, 01:19 | The log was last written. It holds fourteen failed calls: seven usage-limit (429), six service-busy (503) and one helper error. |
| 17 Nov, 03:50 | A watchdog check found the process gone and no results file. It restarted nothing, as it was told. |
| 17 Nov, 08:50 | The collect step read the log, found no results file, published nothing and closed the attempt with no score. |

## Why

1. **The runner wrote nothing until the end.** On 16 November all
   results were held in memory and written in one go at the
   finish, so a run that died after a minute left no clue why.
   This is the failure that matters most: a scoring run is
   evidence, and evidence that only exists if everything goes
   well is not evidence.
2. **The free tier could not carry the run.** The 17 November log
   shows the key hitting its usage limit and the service answering
   busy, over and over, until the run gave up. Eighteen scenarios
   plus the injection set is more calls than the free tier allowed
   in that window.
3. **"Alive at one minute" was read as "running".** The first
   check after launch looked only at the first minute. The run had
   to be found dead by a later check.

## What changed

- **M4.2 (this pull request):** `score_backend` and
  `score_backends` take a `partial_path`. Each scenario, the
  regression verdict and the injection result are appended to that
  file as one JSON line the moment they are scored, and a last
  `finished` line marks a run that reached the end. A run that
  dies leaves every step it finished on disk. The lines hold
  scores and ids only: no prompt, no model reply, no key.
- The checks after a launch look for the process itself, and an
  empty log with no process means the run died, never that it is
  still running (written down in `docs/progress.md`, 16 November).

## What is still open

- **M4.1, Abraham's choice:** rerun on the free tier after the
  midnight Pacific reset, or use a paid key. Until a real run
  finishes and is read back, the docs keep saying that the
  language-model backend's published scores come from a scripted
  test double, not a real model.
