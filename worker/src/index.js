// 展示履歴を AI から引くための MCP サーバー（Streamable HTTP、状態なし）。
// 公開している静的 JSON を読むだけで、独自のデータは持たない。stdio 版は mcp_server/server.py。
import { Buffer } from "node:buffer";

const DEFAULT_BASE_URL = "https://japan-museum-exhibition-db.chakkun1121.com";
const INDEX_TTL_MS = 60 * 60 * 1000;
const COUNT_CAP = 1000;

const INSTRUCTIONS = `日本の博物館・美術館・寺社の展示履歴（明治以前の作品が中心）を引くサーバー。
作品の展示履歴や展示予定を聞かれたら、search_works で作品を探し、get_history で履歴を取る。
- 同じ名前の別の作品（模本・別の所蔵者）が複数出ることがある。所蔵者と作者で見分け、絞れなければ利用者に確認する。
- 開始日が今日より後のものは予定。会期や出品は変わることがある。
- 収録は完全ではない。見つからないことは「展示されていない」を意味しないと伝える。
- 回答には出典 URL（source_url）を添える。会期は展覧会全体の期間の場合があるので、raw_note も確認する。`;

const TOOLS = [
  {
    name: "search_works",
    description: "作品名・読み・所蔵者・作者で作品を探す。空白で区切ると、すべてを含むものに絞る。",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "例: 信貴山縁起 / 鳥獣戯画 高山寺 / しぎさんえんぎ" },
        limit: { type: "integer", default: 20, minimum: 1, maximum: 100 },
      },
      required: ["query"],
    },
  },
  {
    name: "get_history",
    description: "作品の展示履歴と展示予定を新しい順に返す。",
    inputSchema: {
      type: "object",
      properties: {
        work: { type: "string", description: "search_works の path。管理番号が分かるときは tnm:A-12353 の形でもよい。" },
        limit: { type: "integer", default: 30, minimum: 1, maximum: 200 },
        offset: { type: "integer", default: 0, minimum: 0 },
      },
      required: ["work"],
    },
  },
];

const PATH_RE = /^(?:(?:by_base_id|by_id)\/[a-z0-9-]+\/[^/\\]+\.json|by_ext\/[0-9a-f]{12}\.json)$/;
const HISTORY_KEYS = ["venue", "gallery", "exhibition_title", "is_special", "volume_or_part",
  "start_date", "end_date", "raw_note", "source_url"];

let indexCache = null; // { at, data: Promise<Buffer> }

const fold = (s) =>
  s.normalize("NFKC").toLowerCase()
    .replace(/[\s・･,、。「」『』()\[\]〈〉【】-]/g, "")
    .replace(/[ァ-ヶ]/g, (c) => String.fromCharCode(c.charCodeAt(0) - 0x60));

const clamp = (v, fallback, min, max) =>
  Math.min(max, Math.max(min, Number.isFinite(Number(v)) && v !== null && v !== undefined ? Math.trunc(Number(v)) : fallback));

async function load(env, path) {
  const base = env.BASE_URL || DEFAULT_BASE_URL;
  const res = await fetch(`${base}/${path.split("/").map(encodeURIComponent).join("/")}`, {
    headers: { "User-Agent": "japan-museum-exhibition-db-mcp/1.0" },
  });
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${path}`);
  return res;
}

async function searchIndex(env) {
  if (!indexCache || Date.now() - indexCache.at > INDEX_TTL_MS) {
    const data = load(env, "search.tsv").then(async (res) => {
      if (!res) throw new Error("search.tsv がありません");
      return Buffer.from(await res.arrayBuffer());
    });
    data.catch(() => { indexCache = null; });
    indexCache = { at: Date.now(), data };
  }
  return indexCache.data;
}

// 照合用の2列に全語を含む行を順に返す（行は展示の多い順）。prefix は行頭で絞るための文字列。
function* matches(buf, terms, prefix) {
  const needles = terms.map((t) => Buffer.from(t));
  const lead = prefix !== undefined
    ? Buffer.from("\n" + prefix)
    : needles.reduce((a, b) => (b.length > a.length ? b : a));
  let pos = 0;
  while ((pos = buf.indexOf(lead, pos)) !== -1) {
    const start = prefix !== undefined ? pos + 1 : buf.lastIndexOf(10, pos) + 1;
    const end = buf.indexOf(10, start);
    if (end === -1) return;
    const jsonAt = buf.indexOf(9, buf.indexOf(9, start) + 1) + 1;
    const key = buf.subarray(start, jsonAt);
    if (needles.every((n) => key.indexOf(n) !== -1)) yield { start, json: () => buf.toString("utf8", jsonAt, end) };
    pos = end; // この改行は次の行の行頭一致に使う
  }
}

async function searchWorks(env, { query, limit }) {
  const terms = String(query ?? "").split(/\s+/).map(fold).filter(Boolean);
  if (!terms.length) throw new Error("query が空です");
  const n = clamp(limit, 20, 1, 100);
  const buf = await searchIndex(env);
  const picked = new Map(); // 行の位置 -> 行。題名の完全一致、前方一致、部分一致の順
  for (const prefix of [terms[0] + "\t", terms[0]]) {
    for (const m of matches(buf, terms, prefix)) {
      if (picked.size >= n) break;
      picked.set(m.start, m);
    }
  }
  let total = 0;
  for (const m of matches(buf, terms)) {
    if (picked.size < n) picked.set(m.start, m);
    if (++total >= COUNT_CAP && picked.size >= n) break;
  }
  return {
    total,
    ...(total >= COUNT_CAP ? { note: `${COUNT_CAP} 件以上あります。語を足して絞ってください。` } : {}),
    works: [...picked.values()].map((m) => {
      const [path, title, holder, artist, , exhibitions] = JSON.parse(m.json());
      return { path, title, holder, artist, exhibitions };
    }),
  };
}

async function getHistory(env, { work, limit, offset }) {
  work = String(work ?? "");
  let paths = [work];
  if (work.includes(":") && !work.includes("/")) {
    const [inst, ...rest] = work.split(":");
    paths = [`by_base_id/${inst}/${rest.join(":")}.json`, `by_id/${inst}/${rest.join(":")}.json`];
  }
  let data = null;
  for (const path of paths) {
    if (!PATH_RE.test(path)) throw new Error("work は search_works の path か、機関コード:ID の形で指定してください");
    const res = await load(env, path);
    if (res) { data = await res.json(); break; }
  }
  if (!data) return { found: false, note: "この ID の記録はありません。search_works で探してください。" };
  const items = data.exhibitions ?? [];
  const from = clamp(offset, 0, 0, Number.MAX_SAFE_INTEGER);
  return {
    found: true,
    title: data.title,
    holder: data.holder,
    today: new Date(Date.now() + 9 * 3600 * 1000).toISOString().slice(0, 10),
    total: items.length,
    offset: from,
    exhibitions: items.slice(from, from + clamp(limit, 30, 1, 200)).map((e) =>
      Object.fromEntries(HISTORY_KEYS.filter((k) => e[k] !== null && e[k] !== undefined).map((k) => [k, e[k]]))),
  };
}

async function handle(env, msg) {
  const { id, method, params = {} } = msg ?? {};
  if (typeof method !== "string" || id === undefined) return null; // 通知と応答には返事をしない
  const reply = (result) => ({ jsonrpc: "2.0", id, result });
  switch (method) {
    case "initialize":
      return reply({
        protocolVersion: params.protocolVersion ?? "2025-06-18",
        capabilities: { tools: {} },
        serverInfo: { name: "japan-museum-exhibition-db", version: "1.0.0" },
        instructions: INSTRUCTIONS,
      });
    case "ping":
      return reply({});
    case "tools/list":
      return reply({ tools: TOOLS });
    case "tools/call": {
      const func = { search_works: searchWorks, get_history: getHistory }[params.name];
      try {
        if (!func) throw new Error(`unknown tool: ${params.name}`);
        const text = JSON.stringify(await func(env, params.arguments ?? {}));
        return reply({ content: [{ type: "text", text }] });
      } catch (e) { // ツールの失敗は結果として返す
        return reply({ content: [{ type: "text", text: String(e) }], isError: true });
      }
    }
    default:
      return { jsonrpc: "2.0", id, error: { code: -32601, message: "Method not found" } };
  }
}

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type, Accept, Authorization, Mcp-Session-Id, Mcp-Protocol-Version",
};

const json = (body, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { ...CORS, "Content-Type": "application/json" } });

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
    // サーバーから通知を送らないので、GET（SSE）とセッション終了の DELETE は受けない
    if (request.method !== "POST") return new Response(null, { status: 405, headers: { ...CORS, Allow: "POST, OPTIONS" } });
    let body;
    try {
      body = await request.json();
    } catch {
      return json({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } }, 400);
    }
    const batch = Array.isArray(body);
    const replies = (await Promise.all((batch ? body.slice(0, 20) : [body]).map((m) => handle(env, m)))).filter(Boolean);
    if (!replies.length) return new Response(null, { status: 202, headers: CORS });
    return json(batch ? replies : replies[0]);
  },
};
