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
