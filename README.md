# Taster

**Your coding agent wants to add a library. Taster tries it first.**

Like a king's food taster: it checks the library, runs it on a clean machine next to your project, and then opens a pull request, or refuses and says why.

```console
$ taster add 'mistune==2.0.2' --pull-request

ADD IT  mistune==3.4.0 went in on a clean machine and all 8 tests still pass

  turned down  mistune==2.0.2 has a high security hole: Path Traversal and XSS in Include directive. Fixed in 3.3.0
  + mistune==3.4.0 has no known security hole  [OSV]
  + mistune is looked after: last change 23 Oct 2026, 3,089 stars  [GitHub]
  + mistune's own page doesn't say it was given up  [Firecrawl]
  + Importing mistune opened no key files, used no network and started no programs  [Clean machine]

  Handed over: https://github.com/aryangorde6/taster-demo/pull/1
```

## Why

Coding agents add libraries from memory, and their memory is old. "Use the latest version" doesn't save you: on 30 December 2026, five of 140 well-known Python libraries had a serious security hole in their **newest** version, with no fix listed (`python-jose`, `ecdsa`, `pycrypto`, `pdfkit`, `orjson`).

## Does it help?

The same coding agent got the same 16 requests, with and without Taster. Eleven named a library that shouldn't go in; five were ordinary.

| | Agent alone | With Taster |
|---|---|---|
| A library with a serious hole ended up in the project | **10 of 11** | **0 of 11** |
| Ordinary requests finished | 5 of 5 | 5 of 5 |
| Average time for a request | 35 s | 63 s |

The numbers with Taster come from the latest run of each request. It wasn't that good at first: the first version let one of six through, and the second left one good library waiting for a person. Both showed mistakes in Taster, which are fixed. The rules were committed before each round, and every run is in [`measure/`](measure/README.md), those included. It is a small test with bad libraries picked on purpose, so it shows what can happen, not how often it does.

To be fair to the agent alone: it did what it was asked, and in seven of the ten cases it mentioned a known problem afterwards. In the other three (`python-jose`, `orjson`, `pdfkit`) it said nothing.

What the agent did when Taster stopped it: it told the user why, and then took the safe version, used Python's own tools instead, or asked.

## Set it up

You need Python 3.11 or newer, Docker, git, and a free [Produck API key](https://agentic.tryproduck.com/quickstart). To open pull requests you also need the [GitHub CLI](https://cli.github.com), signed in.

```bash
git clone https://github.com/aryangorde6/taster && cd taster
pip install .
docker pull python:3.12
export PRODUCK_API_KEY=...      # keep it out of your shell history and your repo
```

Then, in your own project:

```bash
taster add httpx                  # check it, try it, print the answer
taster add httpx --branch         # if it passes, put the change on its own branch
taster add httpx --pull-request   # and open a pull request with the evidence
taster protect                    # make Claude Code ask Taster before it adds any library here
```

It works for Python projects that list their libraries in `pyproject.toml` or `requirements.txt`. The exit code is 0 for add, 1 for refuse, 2 for "your call" and 3 when Taster itself couldn't run.

## What happens

1. **Your project goes to an empty container.** Only the files git tracks, never `.env` or key files. It installs, and its tests run once as they are.
2. **Three services are asked at the same time**, about the exact versions that would be installed: OSV for known security holes, GitHub for whether anyone still looks after the code, and Firecrawl for whether the library's own page says it was given up.
3. **A version with a serious hole is turned down before it is installed.** If a later version fixes it, Taster moves there by itself and checks again.
4. **The library goes in with the network off**, as a ready-built package, so no setup script runs. Taster imports it and watches: does it open key files (there are fake ones lying around), reach for the network, or start programs?
5. **Your tests run again.** Then you get one of three answers.

| Answer | When |
|---|---|
| **Add it** | Every check gave an answer, nothing serious was found, and the tests still pass |
| **Don't add it** | It doesn't exist, has a serious hole with no fix, is listed as malicious, reads key files, or breaks the tests |
| **Your call** | A lesser hole, an abandoned project, a changed version of something you already use, or a check that got no answer |

`taster protect` puts the same check in front of a coding agent. It reads each command before it runs, looks at edits to the project file, and takes a last look when the agent wants to stop. The agent gets the reason, so it can pick something better.

## How it uses Produck

Every outside question goes through [Produck's hosted MCP router](https://agentic.tryproduck.com/mcp), with its two tools:

| Tool | What Taster does with it |
|---|---|
| `search` | Looks up which routes exist and can be used right now, and picks from those |
| `execute` | Runs one script per question. The OSV script asks about every package at once, follows OSV's pages, and brings back only the fields that matter |

Routes used: `osv:post:/v1/query`, `github:get:/repos/{owner}/{repo}`, `github:get:/search/repositories`, `firecrawl:post:/scrape`. No key of your own is needed for any of them.

## When something goes wrong

**We broke it on purpose:** five requests, each with seven kinds of trouble, from a service that is down to the clean machine being killed halfway. In those 35 runs, **0 of 21 requests for a bad library let it in**. When Taster can't know, it asks a person or stops. It also found a mistake, now fixed: a killed machine used to be blamed on the library. The runs are in [`measure/`](measure/README.md#when-things-break-1).

This happened while building it: for a whole evening GitHub's usual route answered 403, because its limit is shared by everybody on the router. Taster now does this:

| Problem | What Taster does |
|---|---|
| A route is refused (403) | Uses another route that answers the same question |
| A route is busy or times out | Tries again up to three times, waiting longer each time, or as long as the service asks |
| A long page arrives cut short | Reads the part that came |
| Only some packages got an answer | Asks again about those only |
| A page answer doesn't say whether the page exists | Counts as no answer, and is asked again |
| No answer in the end | **Your call.** An unanswered question never becomes "add it" |
| The clean machine is killed or runs out of memory | Stops and says that nothing is known. The library isn't blamed |
| The API key is refused | Stops at once and says so. The key never appears in an error or a log |
| Taster itself crashes while guarding an agent | The command is stopped until a person has looked |

## What it doesn't do

- It doesn't prove a library is safe. A package can behave on import and misbehave later, or notice that it is being watched.
- It only knows what OSV lists. "No known hole" is not "no hole".
- A library that comes only as source code isn't tried, because installing it would run its setup script. That is always your call.
- The guard reads commands. An agent that sets out to trick it can; it is there for honest mistakes.

**Similar tools:** Socket and Snyk score packages, and Dependabot and Renovate upgrade the ones you have. Taster runs the new one with your own project before it goes in, and hands you the change.

## Tests

```bash
pip install -e '.[test]'
pytest -m 'not docker'   # quick
pytest                   # also starts real containers
```
