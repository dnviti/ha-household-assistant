/* Internet for OMP. Loaded with --trusted-extension: if it does not load, OMP does not start.
 *
 * `read` and `web_search` stay those of OMP, but before every use the server is asked for permission and the result goes through it.
 * Every other internal tool of OMP is forbidden. The rules are in internet.py: nothing is decided here, and if the server does not
 * answer the tool does not start. */

const SERVER = "http://household.internal";
const LIMIT_S = 40;
const MAX_HTML = 5 * 1024 * 1024;
const download = globalThis.fetch;
const html = new Map(); // the pages OMP has just downloaded: whole, to recognise recipes
let reading = 0;

globalThis.fetch = Object.assign(async (request, options) => {
  const response = await download(request, options);
  if (reading && response.ok && /html/i.test(response.headers.get("content-type") ?? "")) {
    const copy = response.clone().arrayBuffer().catch(() => null);
    html.set(response.url || String(request?.url ?? request), copy);
  }
  return response;
}, download);

async function ask(path, body) {
  const response = await download(SERVER + path, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(15_000),
  });
  if (!response.ok) throw new Error("The internet cannot be used now.");
  return response.json();
}

async function wholePage(address) {
  const bytes = await html.get(address);
  return bytes && bytes.byteLength <= MAX_HTML ? Buffer.from(bytes).toString("base64") : null;
}

const TOOLS = {
  read: {
    description:
      "Opens a web page, a PDF or an image from the internet and gives its text. Only addresses written by the person, found with " +
      "web_search or present in a page already opened. To go on with a long page add the lines indicated to the address, for example " +
      "https://example.org/page:120-",
    parameters: { path: { type: "string", description: "Full address, with https://" } },
    required: "path",
  },
  web_search: {
    description:
      "Searches the internet. Returns titles, addresses and a few lines: for the details open the page with read. Never personal or " +
      "household data in the search.",
    parameters: {
      query: { type: "string", description: "Words to search" },
      recency: { type: "string", enum: ["day", "week", "month", "year"], description: "Only recent results" },
    },
    required: "query",
  },
};

export default function internet(pi) {
  for (const [name, { description, parameters, required }] of Object.entries(TOOLS)) {
    pi.registerTool({
      name,
      label: name,
      description,
      parameters: { type: "object", properties: parameters, required: [required], additionalProperties: false },
      async execute(_id, args, signal, _onUpdate, context) {
        const permit = await ask("/permit", { tool: name, arguments: args });
        if (permit.refusal || !permit.id) throw new Error(permit.refusal ?? "Not allowed.");
        const result = { id: permit.id };
        let images = [];
        reading++;
        try {
          const limit = AbortSignal.timeout(LIMIT_S * 1000);
          const r = await context.invokeTool(permit.arguments, {
            signal: signal ? AbortSignal.any([signal, limit]) : limit,
          });
          const d = r.details ?? {};
          images = r.content.filter(c => c.type === "image");
          result.text = r.content.filter(c => c.type === "text").map(c => c.text).join("\n");
          result.final = d.finalUrl;
          result.method = d.method;
          result.notes = d.notes;
          result.sources = d.response?.sources?.map(s => s.url);
          result.error = r.isError ? result.text : d.error;
          if (d.finalUrl) result.html = await wholePage(d.finalUrl);
        } catch (error) {
          result.error = String(error?.message ?? error);
        } finally {
          if (--reading === 0) html.clear();
        }
        // After an error too: the server must know that the page is no longer needed.
        const answer = await ask("/result", result);
        if (answer.error) throw new Error(answer.error);
        return { content: [{ type: "text", text: answer.text }, ...images] };
      },
    });
  }
  pi.on("tool_call", async event => {
    if (event.toolName in TOOLS) return undefined; // the permission is asked above
    const { refusal } = await ask("/permit", { tool: event.toolName });
    return refusal ? { block: true, reason: refusal } : undefined;
  });
}
