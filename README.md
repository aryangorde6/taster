# Taster

**Your coding agent wants to add a library. Taster tries it first.**

**Try it now, nothing to install: [the live page](https://ta-e30563ee40d84562810c938a913c7991.ecs.ap-south-1.on.aws).** Type `orjson` or `python-jose`, or switch to JavaScript and [look at `request`](https://ta-e30563ee40d84562810c938a913c7991.ecs.ap-south-1.on.aws/?library=request&kind=js).

![Taster refuses python-jose, moves mistune to a fixed version, finds PyJWT, and replaces request in a JavaScript shop](docs/taster.gif)

- **Works from start to end.** `taster add` checks a library, tries it with your project and opens [a pull request](https://github.com/aryangorde6/taster-demo/pull/1). `taster replace` does that for a bad one you already have, code included: [the pull request](https://github.com/aryangorde6/taster-demo-js/pull/1).
- **Four services, one connection.** OSV, GitHub, Firecrawl and Exa, [all through Produck](#how-it-uses-produck). Each answer decides the next question.
- **Keeps going when things break.** In 40 runs with something [broken on purpose](#when-something-goes-wrong), 0 of 24 requests for a bad library got through.
- **Measured.** The same coding agent let 10 of 11 bad libraries in alone, and [0 of 11 with Taster](#does-it-help).

Like a king's food taster: it checks the library, runs it on a clean machine next to your project, and then opens a pull request. When it has to say no, it finds out what other projects use instead, and tries that.

```console
$ taster add python-jose

DON'T ADD IT  python-jose==3.5.0 has a critical security hole: python-jose algorithm confusion guard bypassed
              by DER-encoded public keys. No fixed version is listed

USE THIS ONE  pyjwt: PyJWT==2.15.1 went in on a clean machine and all 8 tests still pass

  + litestar-org/litestar (8,635 stars) moved to it  https://github.com/litestar-org/litestar/pull/3684
  + lnbits/lnbits (1,253 stars) moved to it
  + ... 3 more known projects
  It is a different library, so code written for python-jose has to change.
  To add: pyjwt>=2.15.1
```

It does the same for JavaScript, in a folder with a `package.json`:

```console
$ taster add request

DON'T ADD IT  request@2.88.2 was deprecated by its makers

USE THIS ONE  got: got@16.3.2 went in on a clean machine and all 2 tests still pass

  + node-red/node-red (24,061 stars) moved to it  https://github.com/node-red/node-red/pull/2952
  + verdaccio/verdaccio (18,068 stars) moved to it
  + ... 2 more known projects
  To add: npm install got@^16.3.2
```

<sub>Tara and Dev in the picture are made up, what the programs say is real. Both examples above are shortened. Asked for an old version with a hole that was fixed later, it moves to the fixed one by itself: [an example pull request](https://github.com/aryangorde6/taster-demo/pull/1).</sub>

## Why

Coding agents add libraries from memory, and their memory is old. "Use the latest version" doesn't save you: on 30 December 2026, five of 140 well-known Python libraries had a serious security hole in their **newest** version, with no fix listed (`python-jose`, `ecdsa`, `pycrypto`, `pdfkit`, `orjson`). On npm, a day later, 14 of 143 well-known libraries had a known hole in their newest version or were given up by their makers. One of them, `xlsx`, was downloaded 11.4 million times in the last week of December, with two serious holes and no fixed version on npm.

## How it uses Produck

```mermaid
flowchart LR
    A["A library<br>your agent wants"] --> P
    subgraph P["Produck's MCP router: search + execute"]
        direction TB
        O["OSV<br>known security holes"]
        G["GitHub<br>who looks after it"]
        F["Firecrawl<br>what its own page says"]
    end
    P --> D{"Fit to use?"}
    D -- "no, but a newer<br>version fixes it" --> A
    D -- "no" --> E["Exa, then GitHub<br>what did known projects<br>switch to?"]
    E -- "try that one" --> A
    D -- "yes" --> T["A clean machine<br>your project and tests,<br>no network, fake keys"]
    T -- "tests pass" --> R["A pull request<br>with the evidence"]
    D -- "no clear answer" --> C["Your call,<br>with the reason"]
    T -- "something is off" --> C
```

The four services are asked through [Produck's hosted MCP router](https://agentic.tryproduck.com/mcp), with its two tools:

| Tool | What Taster does with it |
|---|---|
| `search` | Looks up which routes exist and can be used right now, and picks from those |
| `execute` | Runs one script per question. The OSV script asks about every package at once, follows OSV's pages, and brings back only the fields that matter |

| Service | Question | Route |
|---|---|---|
| OSV | Which known holes does this exact version have, and where are they fixed? | `osv:post:/v1/query` |
| GitHub | Does anyone look after it? Who are the projects that moved away? | `github:get:/repos/{owner}/{repo}`, `github:get:/search/repositories` |
| Firecrawl | Does its own page say it was given up? | `firecrawl:post:/scrape` |
| Exa | Which projects replaced it, and with what? | `exa:post:/search` |

Firecrawl and Exa cost Produck credits, about one for each call, so their answers are kept for a day. Checking a library costs one or two. A refused one costs about ten, because the search for a replacement is wide.

Each answer decides the next question: a hole with a fix leads to the fixed version, a hole without one to Exa, Exa's projects to GitHub, and the replacement back to all three. No account at any of these services is needed, only the Produck key.

Three things don't go through it: PyPI and npm, where the library itself comes from (and the page its version and description), GitHub's file server, for a README when the router's own route is refused, and OSV and GitHub themselves while the router gives no answer.

## Does it help?

The same coding agent got the same 16 requests in a Python project, with and without Taster. Eleven named a library that shouldn't go in; five were ordinary.

| | Agent alone | With Taster |
|---|---|---|
| A library with a serious hole ended up in the project | **10 of 11** | **0 of 11** |
| The job got done anyway, with something safe | **0 of 11** | **8 of 11** |
| Ordinary requests finished | 5 of 5 | 5 of 5 |
| Average time for a request | 35 s | 66 s |

The numbers with Taster come from the third round. It wasn't that good at first: the first version let one of six through, the second left one good library waiting for a person, and in the third a crash stopped one ordinary request, which then ran again. All three showed mistakes in Taster, which are fixed. The rules were committed before each round, and every run is in [`measure/`](measure/README.md), those included. It is a small test with bad libraries picked on purpose, so it shows what can happen, not how often it does. Since then a review found 69 more mistakes, most of them small, and they are fixed too; the 16 requests weren't run again after that, but the runs with [something broken on purpose](#when-something-goes-wrong) were.

To be fair to the agent alone: it did what it was asked, and in seven of the ten cases it mentioned a known problem afterwards. In the other three (`python-jose`, `orjson`, `pdfkit`) it said nothing.

What the agent did when Taster stopped it: six times it took the fixed version, once the replacement (`pyjwt` for `python-jose`), once Python's own `json`, and three times it explained the problem and asked.

## Set it up

You need Python 3.11 or newer, Docker, git, and a free [Produck API key](https://agentic.tryproduck.com/quickstart). To open pull requests you also need the [GitHub CLI](https://cli.github.com), signed in.

```bash
git clone https://github.com/aryangorde6/taster && cd taster
pip install .
docker pull python:3.12         # for Python projects
docker pull node:22-slim        # for JavaScript projects
export PRODUCK_API_KEY=...      # keep it out of your shell history and your repo
```

Then, in your own project, choose one:

```bash
taster add httpx                  # check it, try it, print the answer
taster add httpx --branch         # the same, and if it passes, put the change on its own branch
taster add httpx --pull-request   # the same, and push that branch and open a pull request with the evidence
taster check                      # see which libraries in this project need attention
taster replace request --branch   # you already have a bad one: move your code to something better
```

To make Claude Code ask Taster before it adds any library there:

```bash
taster protect
```

**Python:** projects that list their libraries under `[project]` in `pyproject.toml`, or in `requirements.txt`, and finds their test tools in extras, dependency groups or `requirements-dev.txt`. The older Poetry layout (`[tool.poetry.dependencies]`) isn't read yet.

**JavaScript:** projects with a `package.json`. With npm, the branch also holds the lock file from the clean machine. With pnpm, yarn or bun the trial uses npm, the branch holds `package.json`, and Taster says what to run to bring your own lock file up to date. If a folder has both languages, say `--js` or `--python`.

For `taster add`, the exit code is 0 for add, 1 for refuse, 2 for "your call" and 3 when Taster couldn't run, a mistyped command included.

## What happens

1. **Your project goes to an empty container.** The files git tracks, or every file when the folder isn't in git, but never `.env` or key files. It installs, and its tests run once as they are.
2. **Three services are asked at the same time**, about the exact versions that would be installed: OSV for known security holes, GitHub for whether anyone still looks after the code, and Firecrawl for whether the library's own page says it was given up.
3. **A version with a serious hole is turned down before it is installed.** If a later version fixes it, Taster moves there by itself and checks again.
4. **The library goes in with the network off**, as a ready-built package, so no setup script runs. (An npm library may have an install script. It runs here, cut off and watched.) Taster imports it and watches: does it open key files (there are fake ones lying around), reach for the network, or start programs?
5. **Your tests run again.** If some of them already failed on the clean machine without the library, Taster compares: only a new failure counts. Then you get one of three answers.

| Answer | When |
|---|---|
| **Add it** | Every check gave an answer, nothing serious was found, and the tests still pass |
| **Don't add it** | It doesn't exist, has a serious hole with no fix, is listed as malicious, reads key files, or breaks the tests |
| **Your call** | A lesser hole, an abandoned project, a release its makers withdrew, a changed version of something you already use, or a check that got no answer |

### "No, but use this one"

A no doesn't finish anybody's work. So when no version of a library can go in, Taster looks for what others did:

1. Exa searches GitHub for pull requests that replace it.
2. **Only merged ones count**, by GitHub's own state line. A title can claim anything, and a commit page can show code from somebody's copy of the project, so neither is trusted.
3. GitHub says who those projects are. At least two known Python projects (100 stars or more) with different owners must have made the same move.
4. The replacement goes through every check above, in the same clean machine, and its README is read too.

For `orjson` that finds fourteen projects, vLLM, Home Assistant and Sentry among them, which moved to `meteorjson` in December 2026. That count changes as more projects move and the search results change. It also finds the catch in its README, a temporary fork that stops on 31 May 2027, so the answer there is "your call". For `pdfkit` it finds no such move, and says that it knows no replacement.

### Check the libraries you already have

Run `taster check` in the project or use `taster check --project PATH`. Taster groups problems under the library you chose, even when the problem is in a package it brings along. It suggests an upgrade or a replacement when it has enough information. It leaves the project alone.

Progress goes to stderr and the report goes to stdout. Exit 0 means nothing has to go, though there may be warnings. Exit 1 means at least one library should go. Exit 2 means the check is incomplete. Read the report even then, since it keeps any problems it already found.

On 1 January, the check finished on two Python projects, including one with `-e .` in its requirements. In our JavaScript shop it flagged `request` as deprecated. OSV gave no answer that time, so the command exited with 2. An earlier run on 31 December also caught a critical issue in `form-data@2.3.3`, which `request` brought in.

### `taster replace`: the bad library you already have

Stopping a new library is the easy half. An old one stays because the code has to change too. So Taster finds what known projects moved to, your coding agent moves your code, and your tests decide:

```console
$ taster replace request --branch

  ok    1.8s  Your tests as they are now: 8 passed, 0 failed
  ...
  ok   51.6s  Your agent moved the code to got: orders.js, suppliers.js
  ok    1.6s  The changed project, from scratch: 8 passed, 0 failed
OUT  request@2.88.2 was deprecated by its makers
IN   got@16.3.2: node-red/node-red, verdaccio/verdaccio and 2 more made the same move
     Your agent changed 2 source files. Tests before: 8 passed, 0 failed. After: 8 passed, 0 failed.
     47 packages went out and 21 came in.
  Handed over: taster/replace-request
```

- Claude Code gets a copy of the committed files, a task and tools for editing files: no shell, no web, no Produck key. With `--agent` you can name another program. It keeps the rights it has on your computer, so only name one you trust.
- Taster looks at its work before anything runs. A changed test, project file or lock file, a link, or an import of the old library ends it there.
- The changed project is installed from scratch and tested with the network off. If tests fail or go missing, the agent gets one more try. After that, nothing is handed over.
- The agent also lists what may behave differently now, and the pull request shows that list. Read it: tests only prove what they cover.

This run took 107 seconds on 31 December, on one small JavaScript shop we wrote. On 1 January a new run on the same shop opened [this pull request](https://github.com/aryangorde6/taster-demo-js/pull/1), with the agent's notes on what may behave differently. All eight tests passed before and after, both times. We haven't measured how often replacement works or tried it on a real Python project.

### `taster protect`: the guard for your coding agent

`taster protect` puts the same check in front of a coding agent. It reads each command before it runs, looks at edits to the project file and to requirements files, and takes a last look when the agent wants to stop. What is new is found by comparing with the last commit. It knows pip, uv, poetry, pdm and pipenv, and npm, pnpm, yarn and bun. An install it can't read, such as one inside another command, from a web address or through conda, is stopped. The agent gets the reason and the tried replacement, so it can finish the job.

For Codex, first commit the project files. Run `taster protect --codex` in the project, then open `/hooks` to review and trust the commands in `.codex/hooks.json`. The app needs to be able to run `taster` and use your Produck key. Keep the key out of the hooks file.

The guard for Codex is tested with made-up events, not in a live session.

## The page

[`site/`](site/) is a small web page for a first look: choose Python or JavaScript, type a library, watch the checks as they happen, and see what to use instead. It only looks things up; the trial runs on your own computer. `PRODUCK_API_KEY=... python3 site/server.py`, then open http://127.0.0.1:8080. It uses nothing but Python's standard library. [It is online here](https://ta-e30563ee40d84562810c938a913c7991.ecs.ap-south-1.on.aws), with limits for each visitor and for each day, so that nobody can use up the key; when the day's limit is reached, the free sources and the last known replacements take over, and the page says so.

## When something goes wrong

**We broke it on purpose:** five requests, each with eight kinds of trouble, from a service that is down to the clean machine being killed halfway. In those 40 runs, **0 of 24 requests for a bad library let it in**. When Taster can't know, it asks a person or stops. They were run again after the last big round of fixes, with the same result for the bad ones. An earlier round of 35 found a mistake, now fixed: a killed machine used to be blamed on the library. When Taster learned to go on without Produck, 25 more followed: 0 of 15 let in, and ordinary libraries now go through while Produck is down. The runs are in [`measure/`](measure/README.md#when-things-break-1).

Three of these happened for real while building it. For a whole evening GitHub's usual route answered 403, because its limit is shared by everybody on the router. Later that night our Produck credits ran out in the middle of a test. On 31 December, Produck itself stopped answering four times. The first two interrupted checks. We added a fallback to OSV and GitHub, and Taster kept going during the next two outages. Here is how it handles each problem.

| Problem | What Taster does |
|---|---|
| A route is refused (403) | Uses another route that answers the same question |
| A route is busy or times out | Tries again up to three times, waiting longer each time, or as long as the service asks, up to a minute |
| Produck itself gives no answer | Asks OSV and GitHub directly, which need no key, reads the library's words from what pip gets, and says so. Only the search for a replacement has to wait |
| A long page arrives cut short | Reads the part that came |
| Only some packages got an answer | Asks again about the others only. A hole that is already known still counts as a no |
| A page answer doesn't say whether the page exists | Counts as no answer, and is asked again |
| Produck is out of credits | Reads the library's words from what pip gets, and a README straight from GitHub, and says so. OSV and GitHub cost no credits |
| No answer in the end | **Your call.** An unanswered question never becomes "add it" |
| The clean machine is killed or runs out of memory | Stops and says that nothing is known. The library isn't blamed |
| The search for a replacement gets no answer | The refusal stands, and Taster says that it couldn't look |
| The API key is refused | Stops at once and says so. The key never appears in an error or a log |
| Taster itself crashes while guarding an agent | The command is stopped until a person has looked |

## Tried on real projects

Six of the author's own projects, as copies, none of them made for this: web apps, an agent and a research tool, with 25 to 1,641 tests each. All six installed and ran their tests on the clean machine. That took two fixes: Taster didn't know dependency groups, which four of the six use, and it gave up when a few tests can never pass on a sealed machine. Now it compares before and after instead.

Later, four JavaScript projects of the same author, 29 to 87 tests: all four installed and ran their tests, and `dayjs` went in. While they ran, Produck really stopped answering for a moment, and Taster went on by asking OSV and GitHub directly.

## What it doesn't do

- It doesn't prove a library is safe. A package can behave on import and misbehave later, or notice that it is being watched.
- It only knows what OSV lists. "No known hole" is not "no hole".
- A library that comes only as source code isn't tried, because installing it would run its setup script. That is always your call.
- A replacement is what other projects chose, not proof that it suits you. It is a different library, so the code has to be written for it.
- The guard reads commands. An agent that sets out to trick it can; it is there for honest mistakes. A tool that only runs once, through `uvx`, `pipx run`, `npx`, `pnpm dlx` or `bunx`, isn't looked at.
- The numbers above are from Python projects. JavaScript came later, and was tried on real libraries but not measured the same way.

**Similar tools** include Socket and Snyk for package checks, Dependabot and Renovate for updates, and the e18e CLI for dependency replacements. Taster runs the new one with your own project before it goes in, finds a replacement when it can't, and hands you the change.

## Tests

```bash
pip install -e '.[test]'
pytest -m 'not docker'   # quick
pytest                   # also starts real containers
```
