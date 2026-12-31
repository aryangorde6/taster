"use strict";

const byId = id => document.getElementById(id);
const form = byId("check");
const input = byId("library");
const output = byId("output");
const announce = byId("announce");
const steps = byId("steps");
const trial = byId("trial");

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function link(label, href) {
  if (!/^https:\/\/(osv\.dev|github\.com|pypi\.org)(\/[^\s\\]*)?$/.test(href)) {
    return element("strong", label);
  }
  const anchor = element("a", label);
  anchor.href = href;
  anchor.target = "_blank";
  anchor.rel = "noopener noreferrer";
  return anchor;
}

function lid(mood) {
  const mouths = {
    calm: "M136 176q24 14 48 0", look: "M146 178q14 6 28 0",
    no: "M136 186q24 -20 48 0", good: "M128 170q32 34 64 0", ask: "M144 180h32"
  };
  const labels = { calm: "smiling", look: "checking", no: "frowning", good: "smiling", ask: "unsure" };
  byId("lid").dataset.mood = mood;
  byId("lid").setAttribute("aria-label", "Taster, " + labels[mood]);
  byId("mouth").setAttribute("d", mouths[mood]);
}

function duration(seconds) {
  return element("span", seconds < 0.01 ? "<0.01 s" : seconds.toFixed(2) + " s", "seconds");
}

function showStep(step) {
  const item = element("li", "");
  const [first, ...others] = step.findings;
  item.dataset.summary = !step.ok ? "No answer" : {
    PyPI: first.level === "block" ? "Release not found" : "Withdrawn by its makers", GitHub: "Needs review", Firecrawl: "Needs review",
    OSV: step.findings.length === 1 ? "One advisory" : step.findings.length + " advisories"
  }[step.source];
  if (step.about && !steps.querySelector(".about")) steps.append(element("li", "Then the same checks for " + step.about, "about"));
  const title = element("div", "", "step-title");
  title.append(link(step.source + " ↗", first.link), element("span", step.what), duration(step.seconds));
  item.append(title, element("p", first.text, first.level));
  if (others.length) {
    const more = element("details", "");
    more.append(element("summary", "Show " + others.length + " more"));
    for (const finding of others) {
      const row = element("p", finding.text + " ", finding.level);
      row.append(link("Source ↗", finding.link));
      more.append(row);
    }
    item.append(more);
  }
  steps.append(item);
  announce.textContent = step.source + ". " + first.text;
}

function result(title, reason, mood) {
  const verdict = byId("verdict");
  verdict.textContent = title;
  verdict.dataset.result = mood;
  byId("reason").textContent = reason;
  announce.textContent = title + ". " + reason;
  lid(mood);
}

function showAnswer(answer) {
  byId("pin").textContent = answer.library + (answer.version ? "==" + answer.version : "");
  const titles = {
    refuse: ["Don't add it", "no"], ask: ["Your call", "ask"],
    "no known problem": ["No known problem", "good"]
  };
  const [title, mood] = titles[answer.verdict];
  result(title, answer.headline, mood);
  // Keep the source and timing, without repeating the whole reason below it.
  for (const detail of steps.querySelectorAll("li > p")) {
    if (detail.textContent === answer.headline) {
      detail.textContent = detail.parentElement.dataset.summary || detail.textContent;
    }
  }
  const box = byId("instead");
  box.hidden = true;
  if (answer.type === "verdict") {
    box.replaceChildren(element("p", "Looking for one that is better…"));
    box.hidden = false;
  }
  if (answer.instead) {
    const {library, version, why, link: href, sure, projects} = answer.instead;
    const name = library + (version ? "==" + version : "");
    const title = sure === false ? "Maybe this one" : "Use this one";
    box.replaceChildren(element("strong", title), link(name, href), element("p", why));
    if (projects?.length) {
      const movers = element("p", "Moved to it: ");
      projects.forEach((project, i) => movers.append(i ? ", " : "", link(project.name, project.link)));
      box.append(movers);
    }
    box.hidden = false;
    announce.textContent += " " + title + ". " + name + ". " + why;
  }
}

// Read the SSE stream once. A disconnect must not start another paid lookup.
let current;
async function run(value) {
  current?.abort();
  const controller = new AbortController();
  current = controller;
  const timeout = setTimeout(() => controller.abort(), 60000);
  steps.replaceChildren();
  output.hidden = false;
  output.querySelector(".answer").prepend(byId("lid"));
  byId("cache").hidden = byId("instead").hidden = true;
  byId("pin").textContent = value;
  let decided = false;
  result("Checking…", "Looking up the release on PyPI and asking three services through Produck.", "look");
  form.scrollIntoView({block: "nearest"});
  try {
    const response = await fetch("/api/check?" + new URLSearchParams({library: value}), {
      signal: controller.signal, headers: {Accept: "text/event-stream"}
    });
    if (controller !== current) return;
    if (!response.ok) {
      const messages = {
        400: "Enter a Python library name, with an optional version like mistune==2.0.2.",
        429: "The hourly limit has been reached. Try a recorded trial or check back later.",
        503: "Four checks are already running. Try again in a moment."
      };
      result("Your call", messages[response.status] || "The check couldn’t start. Please try again.", "ask");
      return;
    }
    byId("cache").hidden = !response.headers.has("X-Taster-Cache");
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    while (true) {
      const chunk = await reader.read();
      if (controller !== current) return;
      if (chunk.done) break;
      buffer += chunk.value;
      const messages = buffer.split("\n\n");
      buffer = messages.pop();
      for (const message of messages) {
        if (!message.startsWith("data:")) continue;
        const event = JSON.parse(message.slice(5));
        if (event.type === "step") showStep(event);
        if (event.type === "verdict") {
          showAnswer(event);
          decided = true;
        }
        if (event.type === "answer") {
          showAnswer(event);
          return;
        }
      }
    }
    throw new Error("Incomplete check");
  } catch {
    if (controller !== current) return;
    if (decided) {  // the refusal stands; only the search for a replacement was cut off
      byId("instead").hidden = true;
      byId("reason").textContent += " The search for a replacement stopped before it was done.";
    } else {
      result("Your call", "The check didn’t finish. Please try again.", "ask");
    }
  } finally {
    clearTimeout(timeout);
    if (controller === current) current = null;
  }
}

form.addEventListener("submit", event => {
  event.preventDefault();
  run(input.value);
});
for (const example of document.querySelectorAll(".examples button")) {
  example.addEventListener("click", () => {
    input.value = example.textContent;
    form.requestSubmit();
  });
}
input.addEventListener("input", () => {
  current?.abort();
  current = null;
  output.hidden = true;
  byId("question").before(byId("lid"));
  announce.textContent = "";
  lid("calm");
});

// The recorded service checks started together in each round. Their durations
// are relative to that shared start, while the machine steps ran in sequence.
function mistuneSteps(data) {
  let previous = 0;
  let secondRound = false;
  return data.events.map(event => {
    const service = /\((GitHub|OSV|Firecrawl)\)$/.exec(event.what)?.[1];
    const delay = Math.max(0, event.seconds - previous);
    previous = service ? event.seconds : 0;
    let detail = event.detail;
    let level;
    if (service === "OSV" && !secondRound) {
      detail = data.skipped[0];
      level = "block";
    }
    if (service && secondRound) {
      detail = data.findings.find(f => f.source === service).text;
    }
    if (event.what.startsWith("Import ")) {
      detail = data.findings.find(f => f.source === "Clean machine").text;
    }
    if (service === "Firecrawl") {
      previous = 0;
      secondRound = true;
    }
    return {...event, delay, detail, level};
  });
}

const transcript = byId("transcript");
const events = byId("events");
const outcome = byId("outcome");
const pause = byId("pause");
const finish = byId("finish");
const progress = byId("progress");
const choices = document.querySelectorAll("[data-trial]");
let recording;

function reveal() {
  const step = recording.steps[recording.index++];
  const row = element("li", "");
  const title = element("div", "", "step-title");
  title.append(element("strong", step.what, step.level));
  if (step.seconds != null) title.append(duration(step.seconds));
  row.append(title);
  if (step.detail) row.append(element("p", step.detail, step.level || "details"));
  events.append(row);
  progress.textContent = "Step " + recording.index + " of " + recording.steps.length;
  progress.append(element("span", ". " + step.what + ". " + (step.detail || ""), "sr"));
}

function complete() {
  const {name, data} = recording;
  if (name === "mistune") {
    // The JSON ends before handoff. The README documents the demo pull request.
    outcome.replaceChildren(element("strong", "Moved to mistune 3.4.0", "note"),
      element("p", data.headline + "."), link("Pull request #1 opened ↗", "https://github.com/aryangorde6/taster-demo/pull/1"));
  } else {
    outcome.replaceChildren(element("strong", "Caught on import", "block"),
      element("p", "Taster refused the test package because it opened a decoy key file."));
  }
  outcome.hidden = false;
  progress.textContent = recording.steps.length + " steps complete";
  progress.append(element("span", ". " + Array.from(outcome.children, node => node.textContent).join(". "), "sr"));
  finish.hidden = true;
  pause.textContent = "Replay";
  if (document.activeElement === finish || document.activeElement === document.body) pause.focus();
  transcript.scrollTop = transcript.scrollHeight;
}

function schedule() {
  const run = recording;
  if (run.index === run.steps.length) return complete();
  run.due = performance.now() + run.remaining;
  run.timer = setTimeout(() => {
    reveal();
    transcript.scrollTop = transcript.scrollHeight;
    run.remaining = run.steps[run.index]?.delay * 1000;
    schedule();
  }, run.remaining);
}

async function play(name) {
  clearTimeout(recording?.timer);
  const run = recording = {name, index: 0, paused: false};
  for (const choice of choices) choice.setAttribute("aria-pressed", String(choice.dataset.trial === name));
  byId("description").textContent = name === "mistune"
    ? "mistune==2.0.2 · Watch Taster check a newer release and rerun the project’s tests in real time."
    : "quackpad is a test package. These three findings are shown in order. No times were recorded.";
  events.replaceChildren();
  outcome.hidden = true;
  pause.disabled = finish.disabled = true;
  finish.hidden = false;
  pause.textContent = "Pause";
  progress.textContent = "Loading…";
  try {
    const response = await fetch("/recorded/" + name + ".json");
    run.data = await response.json();
    if (run !== recording) return;
    run.steps = name === "mistune" ? mistuneSteps(run.data) : run.data.findings.map(f => ({
      what: f.text, level: f.level, delay: 1.35
    }));
    run.remaining = run.steps[0].delay * 1000;
    pause.disabled = finish.disabled = false;
    if (document.activeElement === document.body) pause.focus();
    progress.textContent = "Starting trial…";
    schedule();
  } catch {
    if (run === recording) progress.textContent = "Recording unavailable. Please reopen the trial.";
  }
}

byId("watch").addEventListener("click", () => {
  trial.showModal();
  play("mistune");
});
byId("close").addEventListener("click", () => trial.close());
trial.addEventListener("close", () => {
  clearTimeout(recording?.timer);
  recording = null;
});
for (const choice of choices) choice.addEventListener("click", () => play(choice.dataset.trial));
pause.addEventListener("click", () => {
  const run = recording;
  if (run.index === run.steps.length) return play(run.name);
  run.paused = !run.paused;
  pause.textContent = run.paused ? "Resume" : "Pause";
  if (run.paused) {
    clearTimeout(run.timer);
    run.remaining = Math.max(0, run.due - performance.now());
  } else schedule();
});
finish.addEventListener("click", () => {
  clearTimeout(recording.timer);
  while (recording.index < recording.steps.length) reveal();
  complete();
  pause.focus();
});
