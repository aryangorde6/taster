# Taster page

Run `python3 site/server.py` with `PRODUCK_API_KEY` set. Open `http://127.0.0.1:8080` or use the port in `PORT`. Visitors need only a browser. Live checks look up one release. The clean-machine trial runs on the user's computer.

## What I checked

I ran all four examples live in Chromium at both widths, reviewed screenshots of each result and both recordings, and repeated the lookups from cache. Eight fresh lookups in total, timed from click to verdict.

| Example | 1440 px | 375 px | Answer |
|---|---:|---:|---|
| python-jose | 5.81 s | 5.81 s | Don't add it |
| mistune==2.0.2 | 6.73 s | 5.04 s | Don't add it |
| rich | 5.08 s | 5.93 s | No known problem |
| no-such-quack | 0.54 s | 0.39 s | Don't add it |

The requested non-Docker pytest run passed 133 tests and excluded six. The 14 site tests cover streaming, missing releases, outages, deadlines, hostile text, key redaction, headers, file access, limits and caching. In Chromium I checked keyboard controls, focus return, accessible names, reduced motion and a simulated “Use this one” answer. Hostile markup stayed text and unsafe links stayed inactive.

## Limits and source issues

- Each process allows 10 new lookups per visitor IP and 60 overall per hour, four at once, with a 20-second deadline. Answers last an hour. Visitors behind one proxy can share a limit.
- Mistune has 13 timed steps but an empty `handed_over` field. The pull request link comes from the README. Quackpad has three findings and no times. Playback discloses this and uses display pauses only.
- **UNVERIFIED** with a physical phone, spoken screen reader, live replacement service, public GitHub access or a built image. No build, deployment or push.
- Account, database, upload, webhook and cookie checks don't apply. There are no third-party runtime packages to audit. A scan of added lines found no apparent credentials.
