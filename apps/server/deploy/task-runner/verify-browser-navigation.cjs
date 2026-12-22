// Run in a disposable Linux task runner with the interactive console installed.
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { randomBytes } = require("node:crypto");
const { once } = require("node:events");
const { mkdtempSync } = require("node:fs");
const http = require("node:http");
const { tmpdir } = require("node:os");
const { join } = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");
const WebSocket = require("ws");

async function until(test, what, attempts = 100) {
  for (let i = 0; i < attempts; i++) {
    if (await test()) return;
    await delay(100);
  }
  throw Error("Timeout awaiting " + what);
}

async function test() {
  const events = [];
  const site = http.createServer((req, res) => {
    res.setHeader("Content-Type", "text/html");
    if (req.url === "/next") {
      events.push("next");
      return res.end("<body>Web navigation succeeded</body>");
    }
    if (req.url !== "/") {
      if (/^\/(opened|clicked|loaded)$/.test(req.url)) events.push(req.url.slice(1));
      return res.end();
    }
    res.end(`<!doctype html><body style="margin:0">
      <iframe name="handoff" hidden></iframe>
      <a style="display:block;height:50vh" target="handoff" href="qa-external-launch://open/"
         onclick="fetch('/opened')">External app</a>
      <button style="width:100%;height:50vh" onclick="fetch('/clicked').then(() => location.href='/next')">Continue</button>
      <script>fetch('/loaded')</script>`);
  });
  site.listen(0, "127.0.0.1");
  await once(site, "listening");
  const token = randomBytes(32).toString("hex");
  const url = "http://127.0.0.1:" + site.address().port;
  const port = 20200 + Math.floor(Math.random() * 10000);
  const child = spawn("openagent-browser-session", [
    "--url", url, "--listen", "127.0.0.1:" + port, "--timeout", "60"
  ], { env: { ...process.env, OPENAGENT_BROWSER_LIVE_TOKEN: token,
    OPENAGENT_CHROME_PROFILE_DIR: mkdtempSync(join(tmpdir(), "live-policy-")),
    OPENAGENT_CHROME_CDP_PORT: String(port + 1), OPENAGENT_CHROME_HEADLESS: "false"
  }, stdio: "ignore" });
  let ws;
  const done = once(child, "exit");
  try {
    await until(async () => events.includes("loaded") &&
      await fetch("http://127.0.0.1:" + port + "/health").then(r => r.ok, () => false), "start", 200);
    let frame = 0;
    let view;
    ws = new WebSocket("ws://127.0.0.1:" + port + "/live", {
      headers: { Authorization: "Bearer " + token }
    });
    const send = msg => ws.send(JSON.stringify(msg));
    ws.on("message", (raw, binary) => {
      if (binary) {
        frame++;
        send({ type: "frame_ack" });
      } else {
        const message = JSON.parse(raw.toString());
        if (message.type === "frame_target") view = message.view;
      }
    });
    await once(ws, "open");
    await until(() => frame > 0, "first frame");
    const click = y => {
      for (const action of ["move", "press", "release"])
        send({ type: "mouse", action, view, x: 0.5, y, button: "left" });
    };
    click(0.25);
    await until(() => events.includes("opened"), "external navigation");
    await delay(1300);
    click(0.75);
    await until(() => events.includes("next"), "ordinary web navigation after external handoff", 40);
    console.log("Page events", events.join(", "));
    assert.deepEqual(events, ["loaded", "opened", "clicked", "next"]);
  } finally {
    if (ws?.readyState === WebSocket.OPEN) ws.send('{"type":"done"}');
    else if (child.exitCode == null) child.kill();
    if (child.exitCode == null) await done;
    site.close();
  }
}
test().catch(error => { console.error(error.message); process.exitCode = 1; });
