# Finish check and the guard

## 2. Check

README suggestion — Run `taster check` in a project. Use `--project PATH` or select `--python` or `--js` in a mixed folder. Progress goes to stderr. The report lists concerns first and gives an upgrade or replacement command. Exit 0 means nothing has to go, 1 means something does, and 2 means a check is incomplete, even if another finding is confirmed.

Actual stdout from `test_check_example` with made-up services, lock and machine follows.

```text
3 libraries looked at, 1 should go, 2 with no concerns found
  request (should go)  request@2.88.2 was deprecated by its makers: retired. It brings shared@1.0.0, which has a critical security hole: bad input. No fixed version is listed
    To replace it: taster replace request
```

- One OSV batch for distinct releases. Only OSV and GitHub routes are requested. npm metadata and GitHub checks cover direct libraries. Hoisted releases count once, separate workspace installations count separately.
- Python reads both lists, local editable installs and relative includes within the project. Unknown options and hashes get a file and line number. Check tries readable requirements without those options, so resolution may differ. Replace requires all lists to be readable and committed, and edits every occurrence. A local Git test exercised this with a scripted editor.
- 666 quick tests passed, 9 Docker tests excluded. After a wording change the 33 focused tests passed again. UNVERIFIED here — live cost, registries, Docker, real editors, service answers and remote handoff. No new dependencies. No live dependency audit or public release scan. Web, database, upload, account and deployment checks do not apply to these CLI changes.

## 3. Project guard

README suggestion — Run `taster protect --codex` in the project, then open `/hooks` in Codex to review and trust the hooks once. A changed definition may require another review. The default `taster protect` still uses the previous settings location.

The new mode keeps other settings in `.codex/hooks.json` and checks Bash and apply_patch before and after use, plus Stop. A pre-tool decision that needs a person becomes a denial with instructions to ask. Patches are read in memory, including multiple lists, moves and local text includes. The reader is conservative about paths outside the working folder, links, repeated edits to a path and unmatched context. These can require separate edits.

Actual CLI reply to a sample malformed package.json patch follows.

```json
{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "Taster couldn't read this patch safely. Check the paths, file contents and patch context."}}
```

UNVERIFIED — live hook registration, trust prompts and real session behavior. Only temporary configurations and simulated events were used.

## Python shop

The requested external location was outside the permitted folder. The sample is in `review/python-shop`. It labels synthetic token headers for support reports and never makes access decisions. The offline test uses a scripted editor, fake package interfaces and services, and a real temporary Git repository. All eight shop tests ran at each of three stages. Actual output excerpt follows.

```text
OUT  python-jose==3.5.0 was selected for replacement by hand
IN   PyJWT==2.0: chosen with --with
     Your agent changed 1 source file. Tests before: 8 passed, 0 failed. After: 8 passed, 0 failed.
     1 package went out and 1 came in.
```

UNVERIFIED — these results say nothing about real release compatibility. The example versions are fixtures. Use `taster replace python-jose --with pyjwt` in a separate committed copy for a live trial.

## Final verification

The last check also covers Python test and development lists and a missing npm record. The full offline run reported `692 passed, 9 deselected in 11.35s`. The nine exclusions require Docker. No external requests, downloads, live credentials or push.
