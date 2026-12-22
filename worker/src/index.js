// 展示履歴を引くための MCP サーバー（Streamable HTTP、状態なし）と GET の API。
// 公開している静的 JSON を読むだけで、独自のデータは持たない。stdio 版は mcp_server/server.py。
const DEFAULT_BASE_URL = "https://japan-museum-exhibition-db.chakkun1121.com";
const META_TTL_MS = 5 * 60 * 1000;
const MAX_GRAMS = 8;
const MAX_CHUNKS = 30; // 無料枠のサブリクエスト上限（50）に収める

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

let metaCache = null; // { at, data }

const fold = (s) =>
  s.normalize("NFKC").toLowerCase()
    .replace(/[\s・･,、。「」『』()\[\]〈〉【】-]/g, "")
    .replace(/[ァ-ヶ]/g, (c) => String.fromCharCode(c.charCodeAt(0) - 0x60));

const clamp = (v, fallback, min, max) =>
  Math.min(max, Math.max(min, Number.isFinite(Number(v)) && v !== null && v !== undefined ? Math.trunc(Number(v)) : fallback));

async function load(env, path, version) {
  const base = env.BASE_URL || DEFAULT_BASE_URL;
  const query = version ? `?v=${version}` : "";
  const res = await fetch(`${base}/${path.split("/").map(encodeURIComponent).join("/")}${query}`, {
    headers: { "User-Agent": "japan-museum-exhibition-db-mcp/1.0" },
  });
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${path}`);
  return res.json();
}

async function getMeta(env, fresh = false) {
  if (fresh || !metaCache || Date.now() - metaCache.at > META_TTL_MS) {
    const data = await load(env, "search/meta.json", fresh ? String(Date.now()) : undefined);
    if (!data) throw new Error("検索索引がありません");
    metaCache = { at: Date.now(), data };
  }
  return metaCache.data;
}

class StaleIndex extends Error {}

async function loadIndex(env, meta, path) {
  const data = await load(env, path, meta.v);
  if (!data || data.v !== meta.v) throw new StaleIndex("検索索引の更新中です。少し待ってからもう一度試してください");
  return data;
}

function shardOf(gram, shards) {
  let h = 0x811c9dc5; // FNV-1a（コードポイント単位）。scripts/search_index.py と同じ
  for (const c of gram) h = Math.imul(h ^ c.codePointAt(0), 0x01000193) >>> 0;
  return h % shards;
}

// 前の番号との差を36進で並べた文字列を番号の配列にする
function decode(s) {
  const ids = [];
  let id = 0, n = 0;
  for (let i = 0; i <= s.length; i++) {
    const c = i < s.length ? s.charCodeAt(i) : 32;
    if (c === 32) { id += n; ids.push(id); n = 0; }
    else n = n * 36 + (c < 58 ? c - 48 : c - 87);
  }
  return ids;
}

const intersect = (a, b) => {
  const out = [];
  for (let i = 0, j = 0; i < a.length && j < b.length;) {
    if (a[i] === b[j]) { out.push(a[i]); i++; j++; }
    else if (a[i] < b[j]) i++;
    else j++;
  }
  return out;
};

async function search(env, meta, terms, limit) {
  const first = Array.from(terms[0]);
  const all = [...new Set(terms.flatMap((t) => {
    const c = Array.from(t);
    return c.length === 1 ? [t] : c.slice(1).map((x, i) => c[i] + x);
  }))];
  const grams = all.length <= MAX_GRAMS ? all
    : Array.from({ length: MAX_GRAMS }, (_, i) => all[Math.round((i * (all.length - 1)) / (MAX_GRAMS - 1))]);
  const exactKey = "=" + terms[0];
  const prefixKey = "^" + first.slice(0, 2).join("");

  const files = new Map();
  for (const g of [...grams, exactKey, prefixKey]) {
    const n = shardOf(g, meta.shards);
    if (!files.has(n)) files.set(n, loadIndex(env, meta, `search/gram/${n}.json`));
  }
  const lists = new Map();
  for (const [n, file] of files) lists.set(n, (await file).g);
  const list = (g) => lists.get(shardOf(g, meta.shards))[g];

  const strings = grams.map(list);
  if (strings.some((s) => s === undefined)) return { total: 0, works: [] };
  strings.sort((a, b) => a.length - b.length);
  const candidates = strings.map(decode).reduce(intersect);
  // 題名の完全一致、前方一致、それ以外の順。それぞれ展示の多い順
  const pick = (g) => (list(g) === undefined ? [] : intersect(decode(list(g)), candidates));
  const order = new Set([...pick(exactKey), ...pick(prefixKey), ...candidates]);

  const chunks = new Map();
  const works = [];
  let rejected = 0;
  for (const id of order) {
    if (works.length >= limit) break;
    const n = Math.floor(id / meta.chunk);
    if (!chunks.has(n)) {
      if (chunks.size >= MAX_CHUNKS) break;
      chunks.set(n, (await loadIndex(env, meta, `search/rows/${n}.json`)).r);
    }
    const [, text, [path, title, holder, artist, , exhibitions]] = chunks.get(n)[id % meta.chunk];
    if (terms.every((t) => text.includes(t))) works.push({ path, title, holder, artist, exhibitions });
    else rejected++;
  }
  // 2文字以下の語だけなら索引の積がそのまま正確な件数になる
  const exact = terms.every((t) => Array.from(t).length <= 2) && all.length <= MAX_GRAMS;
  const total = candidates.length - rejected;
  return { total, ...(exact || total <= works.length ? {} : { total_is_estimate: true }), works };
}

async function searchWorks(env, { query, limit }) {
  const terms = String(query ?? "").split(/\s+/).map(fold).filter(Boolean);
  if (!terms.length) throw new Error("query が空です");
  if (terms.length > 6) throw new Error("語は6個までにしてください");
  const n = clamp(limit, 20, 1, 100);
  try {
    return await search(env, await getMeta(env), terms, n);
  } catch (e) {
    if (!(e instanceof StaleIndex)) throw e;
    return search(env, await getMeta(env, true), terms, n); // データ更新の直後
  }
}

async function getHistory(env, { work, limit, offset }) {
  work = String(work ?? "");
  let paths = [work];
  if (work.includes(":") && !work.includes("/")) {
    const [inst, ...rest] = work.split(":");
    paths = [`by_base_id/${inst}/${rest.join(":")}.json`, `by_id/${inst}/${rest.join(":")}.json`];
  }
  if (!paths.every((p) => PATH_RE.test(p))) {
    throw new Error("work は search_works の path か、機関コード:ID の形で指定してください");
  }
  const meta = await getMeta(env);
  const from = clamp(offset, 0, 0, Number.MAX_SAFE_INTEGER);
  const count = clamp(limit, 30, 1, 200);
  let data = null, items = [], total = 0;
  for (const path of paths) {
    if (Object.hasOwn(meta.large, path)) { // 大きい履歴は分割したファイルから必要な分だけ読む
      total = meta.large[path];
      const first = Math.floor(from / meta.page);
      const last = Math.floor((Math.min(from + count, total) - 1) / meta.page);
      const pages = [];
      for (let p = first; p <= Math.max(first, last); p++) {
        pages.push(load(env, `pages/${path.slice(0, -5)}/${p}.json`, meta.v));
      }
      const loaded = (await Promise.all(pages)).filter(Boolean);
      data = loaded[0] ?? {};
      items = loaded.flatMap((d) => d.exhibitions).slice(from % meta.page, (from % meta.page) + count);
    } else {
      data = await load(env, path);
      if (!data) continue;
      total = data.exhibitions?.length ?? 0;
      items = (data.exhibitions ?? []).slice(from, from + count);
    }
    break;
  }
  if (!data) return { found: false, note: "この ID の記録はありません。search_works で探してください。" };
  return {
    found: true,
    title: data.title,
    holder: data.holder,
    today: new Date(Date.now() + 9 * 3600 * 1000).toISOString().slice(0, 10),
    total,
    offset: from,
    exhibitions: items.map((e) =>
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
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type, Accept, Authorization, Mcp-Session-Id, Mcp-Protocol-Version",
};

const json = (body, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { ...CORS, "Content-Type": "application/json" } });

// AI 以外からも使える GET の API
async function api(request, env, url) {
  if (request.method !== "GET") return json({ error: "GET で呼んでください" }, 405);
  const func = { "/api/search": searchWorks, "/api/history": getHistory }[url.pathname];
  if (!func) return json({ error: "/api/search?q= か /api/history?work= を使ってください" }, 404);
  const p = url.searchParams;
  try {
    return json(await func(env, {
      query: p.get("q"), work: p.get("work"), limit: p.get("limit"), offset: p.get("offset"),
    }));
  } catch (e) {
    return json({ error: e.message }, e instanceof StaleIndex ? 503 : 400);
  }
}

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
    const url = new URL(request.url);
    if (url.pathname.startsWith("/api/")) return api(request, env, url);
    // サーバーから通知を送らないので、GET（SSE）とセッション終了の DELETE は受けない
    if (request.method !== "POST") return new Response(null, { status: 405, headers: { ...CORS, Allow: "POST, OPTIONS" } });
    let body;
    try {
      body = await request.json();
    } catch {
      return json({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } }, 400);
    }
    const batch = Array.isArray(body);
    const replies = (await Promise.all((batch ? body.slice(0, 3) : [body]).map((m) => handle(env, m)))).filter(Boolean);
    if (!replies.length) return new Response(null, { status: 202, headers: CORS });
    return json(batch ? replies : replies[0]);
  },
};
