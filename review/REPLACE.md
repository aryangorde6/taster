# Replace, check and protect

## 1. Replace

README suggestion — Run `taster replace request` in a committed project to see a diff. Use `--with got` to choose a candidate, `--branch` to keep it, or `--pull-request` to push and open a PR. Use `--project PATH` and, for mixed projects, `--js` or `--python`. The default editor needs to be installed and signed in. Only use `--agent COMMAND` with an editor you trust. It reads instructions from stdin.

The 595 existing quick tests and 37 new ones passed. Real output from the retry test with a **fake** registry, services, machine and editor, and a real temporary Git repository follows. The names and counts are fixtures.

```text
OUT  request@2.88.2 was deprecated by its makers: web page
IN   got@16.3.2: a/app, b/app made the same move
     Your agent changed 1 source file. Tests before: 8 passed, 0 failed. After: 8 passed, 0 failed.
     1 package went out and 1 came in.
     May behave differently: one  note  ## two    link (where)
  Handed over: taster/replace-request
```

- The editor gets a copy of committed files without Git metadata, secrets filtered by Taster, or project hook settings. Only checked source edits go to a separate detached worktree. Custom commands run with the user's OS permissions. The file checks are not an OS sandbox.
- The project's normal manifest wins if it has both Python files. An existing direct replacement is refused. Optional groups are included for the requested package. Unusual requirement syntax can stop an edit. npm gets the fresh lock even if it had none. Other managers keep their lock. Package counts use distinct names and versions.
- Tests run offline. A drop in passed plus known failing tests stops the change. Equal totals cannot reveal a renamed test, and runners without counts allow only a command result comparison.
- UNVERIFIED offline — Docker, real registry and service replies, real editor permissions and sign-in, pushing and opening a PR. Nine Docker tests excluded. No dependencies added. No live audit or public release scan. The web, account, database, upload and deployment checklist items do not apply to these local CLI changes.
