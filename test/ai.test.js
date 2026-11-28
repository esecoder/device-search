// The AI settings step, tested where it is actually used.
//
// WHY A SECOND HARNESS
//
// `setup.test.js` stubs `window.AI` as a no-op, because it is about the folder step
// and reaching into the model step made those tests fail for unrelated reasons. The
// consequence was that **the AI panel had no test at all** - and a real bug lived in
// it: connecting cleared the write-only key field and showed no message, so saving a
// key looked like the input had been thrown away.
//
// This file loads `ui/ai.js` for real and drives it the way a user does: pick a
// provider, type a key, press the button, read what the panel says.

const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

const AI_JS = fs.readFileSync(path.join(__dirname, "..", "ui", "ai.js"), "utf8");

let passed = 0;
let failed = 0;
function check(name, ok, detail = "") {
  if (ok) { passed++; console.log(` PASS  ${name}`); }
  else { failed++; console.log(` FAIL  ${name}${detail ? `  — ${detail}` : ""}`); }
}
const tick = () => new Promise((r) => setTimeout(r, 0));

function makeEnv(opts = {}) {
  const dom = new JSDOM("<!doctype html><html><body></body></html>",
                        { url: "http://localhost/", runScripts: "outside-only" });
  const { window } = dom;
  const calls = [];

  window.api = async (p, o = {}) => {
    calls.push({ path: p, method: o.method || "GET", body: o.body });
    if (p === "/api/llm/providers") {
      return {
        ok: true,
        base_url: opts.base_url || "https://api.deepseek.com",
        model: opts.model || "",
        configured: !!opts.configured,
        providers: [
          { id: "deepseek", label: "DeepSeek", base_url: "https://api.deepseek.com",
            model: "deepseek-chat", needs_key: true, local: false, available: true, models: [] },
          { id: "ollama", label: "Ollama", base_url: "http://127.0.0.1:11434/v1",
            model: "llama3", needs_key: false, local: true,
            available: !!opts.ollamaUp, models: ["llama3"] },
          // The real server always offers "Something else"; without it the panel has
          // no matching provider and draws nothing below the title.
          { id: "custom", label: "Something else", base_url: "", model: "",
            needs_key: true, local: false, available: true, models: [] },
        ],
      };
    }
    if (p === "/api/llm" && o.method === "POST") {
      if (opts.saveFails) return { ok: false, error: "engine said no" };
      return { ok: true, saved: true, configured: true };
    }
    if (p === "/api/llm/test") {
      if (opts.testFails) {
        return { ok: false, reason: "HTTP 401", detail: "invalid api key" };
      }
      return { ok: true, model: "deepseek-chat" };
    }
    return { ok: true };
  };

  window.eval(AI_JS + "\n;window.AI = AI;");
  return { dom, window, doc: window.document, calls };
}

async function render(env) {
  const box = env.doc.createElement("div");
  env.doc.body.appendChild(box);
  env.window.AI.renderInto(box);
  await tick(); await tick();
  return box;
}

(async () => {
  // ------------------------------------------------------------------ 1
  {
    const env = makeEnv();
    await render(env);
    check("the provider list renders", env.doc.querySelectorAll(".ai-prov").length === 3);
    check("a cloud provider says it needs a key",
          /needs an API key/.test(env.doc.body.textContent));
    check("a local provider that is down says so",
          /not running/.test(env.doc.body.textContent));

    const key = env.doc.querySelector("#ai-key");
    check("there is a key field", !!key);
    check("and it is a password field", key && key.type === "password");
  }

  // ------------------------------------------------------------------ 2
  {
    const env = makeEnv();
    await render(env);
    const key = env.doc.querySelector("#ai-key");
    key.value = "sk-test-123";
    env.doc.querySelector(".setup-foot .primary").click();
    await tick(); await tick(); await tick();

    const msg = env.doc.querySelector("#ai-msg");
    check("connecting REPORTS success instead of going quiet",
          !!msg && /Connected/.test(msg.textContent), msg ? msg.textContent : "no message");
    check("the key was sent", env.calls.some((c) => c.path === "/api/llm"
                                             && c.body && c.body.api_key === "sk-test-123"));
    check("and it was tested after saving",
          env.calls.some((c) => c.path === "/api/llm/test"));
    check("the field is emptied afterwards, because it is write-only",
          env.doc.querySelector("#ai-key").value === "");
  }

  // ------------------------------------------------------------------ 3
  {
    const env = makeEnv({ testFails: true });
    await render(env);
    env.doc.querySelector("#ai-key").value = "sk-bad";
    env.doc.querySelector(".setup-foot .primary").click();
    await tick(); await tick(); await tick();
    const msg = env.doc.querySelector("#ai-msg");
    check("a failed connection SAYS WHY",
          !!msg && /connection failed/.test(msg.textContent) && /401/.test(msg.textContent),
          msg ? msg.textContent : "no message");
  }

  // ------------------------------------------------------------------ 4
  {
    const env = makeEnv({ saveFails: true });
    await render(env);
    env.doc.querySelector("#ai-key").value = "sk-x";
    env.doc.querySelector(".setup-foot .primary").click();
    await tick(); await tick(); await tick();
    const msg = env.doc.querySelector("#ai-msg");
    check("a failed SAVE says so too", !!msg && /Could not save/.test(msg.textContent),
          msg ? msg.textContent : "no message");
  }

  // ------------------------------------------------------------------ 5
  {
    const env = makeEnv({ configured: true, base_url: "https://api.deepseek.com",
                          model: "deepseek-chat" });
    await render(env);
    const off = [...env.doc.querySelectorAll(".setup-foot button")]
      .find((b) => /Turn off/.test(b.textContent));
    check("a configured panel offers Turn off", !!off);
    if (off) {
      check("and it is visible", off.style.display !== "none");
      off.click();
      await tick(); await tick();
      check("turning off sends the clear signal",
            env.calls.some((c) => c.path === "/api/llm" && c.body && c.body.api_key === "-"));
    }
  }

  // ------------------------------------------------------------------ 6
  {
    const env = makeEnv();
    await render(env);
    const off = [...env.doc.querySelectorAll(".setup-foot button")]
      .find((b) => /Turn off/.test(b.textContent));
    check("an unconfigured panel HIDES Turn off", !!off && off.style.display === "none");
  }

  console.log(`\n ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})();
