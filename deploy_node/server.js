#!/usr/bin/env node
'use strict';
/*
 * 文声 · Node.js 版服务端（用于公网 FunctionWeb 部署）
 * 接口与 sonic_server.py 保持一致；Key 来自运行环境变量，不写进任何源码。
 * 环境变量：QNAI_API_KEY / QNAI_BASE / QNAI_MODEL / QNAI_THINK
 *           SUNO_API_KEY / SUNO_BASE / SUNO_MODEL / PORT
 */
const http = require('http');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const HERE = __dirname;
const prompts = JSON.parse(fs.readFileSync(path.join(HERE, 'prompts.json'), 'utf8'));
const SYSTEM = prompts.system;
const ASK_SYSTEM = prompts.ask_system;
const PROMPT_VER = prompts.prompt_ver;
const PALETTES = prompts.palettes || ['piano', 'guitar', 'strings', 'synth', 'folk', 'daily'];

const BASE0 = (process.env.QNAI_BASE || 'https://api.qnaigc.com/bypass/openai/v1').replace(/\/+$/, '');
const MODEL0 = process.env.QNAI_MODEL || 'deepseek/deepseek-v4-flash';
const SUNO_BASE0 = (process.env.SUNO_BASE || 'https://www.suno-api.io/api').replace(/\/+$/, '');
const SUNO_MODEL = process.env.SUNO_MODEL || 'suno-v6.1';
const PORT = parseInt(process.env.PORT || '8000', 10);

let DB = null;
try { DB = JSON.parse(fs.readFileSync(path.join(HERE, 'emotion_db.json'), 'utf8')); } catch (e) { DB = null; }

function makeCtx(headers) {
  const h = headers || {};
  const own = String(h['x-own-key'] || '').trim() === '1';
  const userLlm = String(h['x-llm-key'] || '').trim();
  const userSuno = String(h['x-suno-key'] || '').trim();
  const llmKey = userLlm || (own ? '' : String(process.env.QNAI_API_KEY || '').trim());
  const sunoKey = userSuno || (own ? '' : String(process.env.SUNO_API_KEY || '').trim());
  return {
    llmKey,
    llmBase: (String(h['x-llm-base'] || '').trim() || BASE0).replace(/\/+$/, ''),
    llmModel: String(h['x-llm-model'] || '').trim().slice(0, 80) || MODEL0,
    sunoKey,
    own,
    llmFromUser: !!userLlm,   // 请求里自带 Key：不受公网体验配额限制
    sunoFromUser: !!userSuno, // 站点的 Suno Key 只给主人自己用，游客必须自填
  };
}

/* ---------------- 公网免 Key 体验配额 ----------------
   站点自带的大模型 Key 只用于「少量体验」：同一 IP 每天 8 次、全天 400 次。
   计数在内存里，多实例/重启会各自重置，只用于挡住脚本刷额度，不是精确计费。 */
const QUOTA = { aiPerIp: 8, aiTotal: 400 };
let quota = { day: '', aiByIp: new Map(), aiTotal: 0 };
function todayStr() {
  const d = new Date(Date.now() + 8 * 3600 * 1000); // 按北京时间切日
  return d.toISOString().slice(0, 10);
}
function rollQuota() {
  const d = todayStr();
  if (quota.day !== d) quota = { day: d, aiByIp: new Map(), aiTotal: 0 };
}
function clientIp(req) {
  const xf = String((req.headers && req.headers['x-forwarded-for']) || '').split(',')[0].trim();
  return xf || (req.socket && req.socket.remoteAddress) || 'unknown';
}
/* 返回 { ok:true } 或 { ok:false, message }；缓存命中不调用它，因此不扣次数 */
function takeAiQuota(ip) {
  rollQuota();
  const used = quota.aiByIp.get(ip) || 0;
  if (used >= QUOTA.aiPerIp) {
    return { ok: false, message: '今天的免 Key AI 体验次数已用完（每人每天 ' + QUOTA.aiPerIp + ' 次）。点右上角「API Key 设置」填入自己的 Key 可继续，本地词典模式不受影响。' };
  }
  if (quota.aiTotal >= QUOTA.aiTotal) {
    return { ok: false, message: '站点今天的公共体验额度已用完。点右上角「API Key 设置」填入自己的 Key 可继续，本地词典模式不受影响。' };
  }
  quota.aiByIp.set(ip, used + 1);
  quota.aiTotal++;
  return { ok: true };
}
function numOf(x, d) {
  if (x === null || x === undefined || x === '') return d;
  const n = Number(x);
  return Number.isFinite(n) ? n : d;
}
function r3(x) { return Math.round(x * 1000) / 1000; }
function clamp01(x) { return Math.max(0, Math.min(1, x)); }
function squash(x, n) { return String(x == null ? '' : x).replace(/\s+/g, ' ').trim().slice(0, n); }

function parseJSON(text) {
  let t = String(text || '').trim();
  t = t.replace(/^```(?:json)?\s*/, '').replace(/\s*```$/, '');
  const i = t.indexOf('{'), j = t.lastIndexOf('}');
  if (i < 0 || j <= i) throw new Error('响应里没有 JSON');
  return JSON.parse(t.slice(i, j + 1));
}

function normWord(w, dv = 0.5, da = 0.5) {
  if (!w || typeof w !== 'object') return null;
  const word = String(w.word == null ? '' : w.word).replace(/\s+/g, '').slice(0, 8);
  if (!word) return null;
  const weight = clamp01(numOf(w.weight, 0.5));
  const v = clamp01(numOf(w.v, 50) / 100);
  const a = clamp01(numOf(w.a, 50) / 100);
  return { word, weight: r3(weight), v: r3(v * 2 - 1), a: r3(a) };
}

function normPalette(x) {
  let s = String(x == null ? '' : x).trim().toLowerCase();
  const alias = {
    pianos: 'piano', guitars: 'guitar', string: 'strings', synths: 'synth',
    electronic: 'synth', electric: 'synth', orchestral: 'strings', 弦乐: 'strings',
    钢琴: 'piano', 吉他: 'guitar', 电子: 'synth', 律动电子: 'synth',
    民乐: 'folk', 古风: 'folk', guzheng: 'folk', traditional: 'folk', chinese: 'folk',
    轻快: 'daily', 日常: 'daily', 轻快日常: 'daily', 轻快流行: 'daily',
    pop: 'daily', ukulele: 'daily', funk: 'daily', groove: 'daily', acoustic: 'daily',
  };
  s = alias[s] || s;
  return PALETTES.includes(s) ? s : '';
}

async function callLLM(ctx, system, user, maxTokens = 3600, temperature = 0.2) {
  if (!ctx.llmKey) throw new Error('缺少 API key：请设置环境变量 QNAI_API_KEY');
  const model = ctx.llmModel || MODEL0;
  const body = {
    model,
    messages: [
      { role: 'system', content: system },
      { role: 'user', content: user },
    ],
    max_tokens: maxTokens,
    temperature,
    stream: false,
  };
  if (model.toLowerCase().includes('deepseek') && process.env.QNAI_THINK !== '1') {
    body.thinking = { type: 'disabled' };
  }
  const res = await fetch(ctx.llmBase + '/chat/completions', {
    method: 'POST',
    headers: { Authorization: 'Bearer ' + ctx.llmKey, 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(300000),
  });
  const text = await res.text();
  if (!res.ok) throw new Error('上游 ' + res.status + ': ' + text.slice(0, 300));
  const data = JSON.parse(text);
  return String(data.choices[0].message.content || '');
}

const CACHE = new Map();
let LAST = { text: '', result: null };

async function analyze(ctx, text, req) {
  const ck = crypto.createHash('sha1').update(PROMPT_VER + '\n' + (ctx.llmModel || MODEL0) + '\n' + text).digest('hex');
  if (CACHE.has(ck)) {
    const res = CACHE.get(ck);
    LAST = { text, result: res };
    return { res, cached: true };
  }
  // 只有真正要调用站点自带 Key 时才扣体验次数；命中缓存和自带 Key 都不扣
  if (!ctx.llmFromUser) {
    const q = takeAiQuota(clientIp(req));
    if (!q.ok) {
      const err = new Error(q.message);
      err.quota = true;
      throw err;
    }
  }
  let lastErr = null;
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const raw = await callLLM(ctx, SYSTEM, '文章如下：\n\n' + text, 6000);
      const obj = parseJSON(raw);
      const segs = Array.isArray(obj.segments) ? obj.segments : [];
      const out = [];
      for (const s of segs) {
        if (!s || typeof s !== 'object') continue;
        const t = String(s.text == null ? '' : s.text).trim();
        if (!t) continue;
        const v = clamp01(numOf(s.valence, 50) / 100);
        const a = clamp01(numOf(s.arousal, 50) / 100);
        const primary = normWord(s.primary, v, a);
        const secondary = [];
        for (const w of (Array.isArray(s.secondary) ? s.secondary : []).slice(0, 3)) {
          const nw = normWord(w);
          if (nw) secondary.push(nw);
        }
        out.push({
          text: t,
          v: r3(v * 2 - 1),
          a: r3(a),
          music: squash(s.music, 400),
          primary,
          secondary,
          surface: squash(s.surface, 60),
          subtext: squash(s.subtext, 60),
          function: squash(s.function, 10),
          imagery: squash(s.imagery, 60),
          palette: normPalette(s.palette),
          genre: squash(s.genre, 48),
          why: squash(s.why, 80),
        });
      }
      if (out.length >= 1) {
        const prompt = squash(obj.prompt, 900);
        const arcRaw = obj.arc && typeof obj.arc === 'object' ? obj.arc : {};
        const turns = (Array.isArray(arcRaw.turns) ? arcRaw.turns : [])
          .filter(x => typeof x === 'number' && Number.isFinite(x)).slice(0, 6).map(x => Math.trunc(x));
        const arc = {
          type: squash(arcRaw.type, 12),
          turns,
          climax: Math.trunc(numOf(arcRaw.climax, 0)),
          ending: squash(arcRaw.ending, 60),
        };
        const res = { prompt, arc, segments: out };
        LAST = { text, result: res };
        if (CACHE.size >= 60) {
          const firstKey = CACHE.keys().next().value;
          CACHE.delete(firstKey);
        }
        CACHE.set(ck, res);
        return { res, cached: false };
      }
      lastErr = new Error('模型没有返回有效的片段');
    } catch (e) {
      lastErr = e;
      if (e && (e.name === 'TimeoutError' || e.name === 'AbortError')) break;
    }
  }
  throw lastErr || new Error('分析失败');
}

async function sunoCall(ctx, method, p, body, extraHeaders, timeoutMs) {
  if (!ctx.sunoKey) throw new Error('缺少 Suno API key：请设置环境变量 SUNO_API_KEY');
  const headers = { Authorization: 'Bearer ' + ctx.sunoKey, 'User-Agent': 'curl/8.9.1', Accept: '*/*' };
  if (extraHeaders) Object.assign(headers, extraHeaders);
  let data;
  if (body !== undefined && body !== null) {
    data = JSON.stringify(body);
    headers['Content-Type'] = 'application/json';
  }
  const res = await fetch(SUNO_BASE0 + p, {
    method,
    headers,
    body: data,
    signal: AbortSignal.timeout(timeoutMs || 60000),
  });
  const text = await res.text();
  if (!res.ok) throw new Error('上游 ' + res.status + ': ' + text.slice(0, 300));
  return JSON.parse(text);
}

function dbPublic() {
  if (!DB) return { stats: {}, lexicon: [], buckets: {} };
  const lex = DB.lexicon && typeof DB.lexicon === 'object' ? DB.lexicon : {};
  const items = Object.entries(lex)
    .sort((a, b) => numOf(b[1].weight, 0) - numOf(a[1].weight, 0))
    .slice(0, 150)
    .map(([w, d]) => ({
      w,
      v: Math.round(numOf(d.v, 50) * 10) / 10,
      a: Math.round(numOf(d.a, 50) * 10) / 10,
      hits: numOf(d.hits, 0),
      weight: Math.round(numOf(d.weight, 0) * 100) / 100,
    }));
  const buckets = {};
  const bk = DB.buckets && typeof DB.buckets === 'object' ? DB.buckets : {};
  for (const k of Object.keys(bk)) {
    const b = bk[k] || {};
    const toks = b.tokens && typeof b.tokens === 'object' ? b.tokens : {};
    buckets[k] = {
      n: numOf(b.n, 0),
      tokens: Object.entries(toks).sort((x, y) => y[1] - x[1]).slice(0, 16).map(e => e[0]),
      prompts: (Array.isArray(b.prompts) ? b.prompts : []).slice(0, 3).map(p => p.p),
    };
  }
  return { stats: DB.stats || {}, lexicon: items, buckets };
}

function send(res, code, payload, ctype) {
  const data = Buffer.isBuffer(payload) ? payload : Buffer.from(String(payload), 'utf8');
  res.writeHead(code, {
    'Content-Type': ctype || 'application/json; charset=utf-8',
    'Content-Length': data.length,
    'Cache-Control': 'no-store',
  });
  res.end(data);
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on('data', c => {
      size += c.length;
      if (size > 4 * 1024 * 1024) { reject(new Error('请求体过大')); req.destroy(); return; }
      chunks.push(c);
    });
    req.on('end', () => {
      try {
        const raw = Buffer.concat(chunks).toString('utf8') || '{}';
        resolve(JSON.parse(raw));
      } catch (e) { reject(new Error('请求体不是合法 JSON')); }
    });
    req.on('error', reject);
  });
}

const server = http.createServer(async (req, res) => {
  const u = new URL(req.url, 'http://localhost');
  const pathname = u.pathname;
  const ctx = makeCtx(req.headers);

  if (req.method === 'GET') {
    if (pathname === '/' || pathname === '/sonic-text.html') {
      try {
        const html = fs.readFileSync(path.join(HERE, 'sonic-text.html'));
        send(res, 200, html, 'text/html; charset=utf-8');
      } catch (e) {
        send(res, 500, '{"error":"页面文件缺失"}');
      }
      return;
    }
    if (pathname === '/api/health') {
      rollQuota();
      const left = ctx.llmFromUser ? null : Math.max(0, QUOTA.aiPerIp - (quota.aiByIp.get(clientIp(req)) || 0));
      send(res, 200, JSON.stringify({
        ok: true, model: ctx.llmModel || MODEL0, hasKey: !!ctx.llmKey,
        hasSuno: !!(ctx.sunoKey && ctx.sunoFromUser), sunoModel: SUNO_MODEL, base: ctx.llmBase || BASE0,
        visitorMode: !ctx.llmFromUser, aiPerDay: QUOTA.aiPerIp, aiLeftToday: left,
      }));
      return;
    }
    if (pathname === '/api/db') {
      send(res, 200, JSON.stringify(dbPublic()));
      return;
    }
    if (pathname === '/api/grow/status') {
      send(res, 200, JSON.stringify({ running: false, phase: '空闲', done: 0, total: 0, log: [], result: null }));
      return;
    }
    if (pathname === '/api/music/balance') {
      // 站点的 Suno Key 会真扣费，只允许请求方自带 Key，避免游客刷主人的余额
      if (!ctx.sunoFromUser) {
        send(res, 403, JSON.stringify({ error: 'Suno 成品生成需要填入自己的 Suno API Key（右上角「API Key 设置」）。浏览器里的实时合成配乐不受影响。' }));
        return;
      }
      try {
        const j = await sunoCall(ctx, 'GET', '/user/balance', null, null, 30000);
        const b = ((j.data || {}).balance) || {};
        send(res, 200, JSON.stringify({
          amount: b.effective_amount || 0,
          text: b.formatted_effective_amount || '',
        }));
      } catch (e) { send(res, 502, JSON.stringify({ error: String(e.message || e) })); }
      return;
    }
    if (pathname === '/api/music/progress') {
      try {
        const rid = String(u.searchParams.get('id') || '').trim();
        if (!/^[A-Za-z0-9_\-]{6,128}$/.test(rid)) {
          send(res, 400, JSON.stringify({ error: 'id 不合法' }));
          return;
        }
        const j = await sunoCall(ctx, 'GET', '/music/requests/' + encodeURIComponent(rid), null, null, 60000);
        send(res, 200, JSON.stringify({ data: (j.data !== undefined ? j.data : j) }));
      } catch (e) { send(res, 502, JSON.stringify({ error: String(e.message || e) })); }
      return;
    }
    send(res, 404, '{"error":"not found"}');
    return;
  }

  if (req.method === 'POST') {
    const allowed = ['/api/analyze', '/api/music/create', '/api/music/query', '/api/grow/start', '/api/ask', '/api/test-key'];
    if (!allowed.includes(pathname)) {
      send(res, 404, '{"error":"not found"}');
      return;
    }
    let payload;
    try { payload = await readBody(req); }
    catch (e) { send(res, 400, JSON.stringify({ error: String(e.message || e) })); return; }

    try {
      if (pathname === '/api/test-key') {
        if (!ctx.llmFromUser) {
          send(res, 403, JSON.stringify({ ok: false, error: '请先填入自己的大模型 API Key，再测试连接。' }));
          return;
        }
        const t0 = Date.now();
        try {
          const reply = await callLLM(ctx, '你是接口连通性检查助手。', '请只回复 OK', 8, 0);
          send(res, 200, JSON.stringify({
            ok: true, model: ctx.llmModel || MODEL0, reply: String(reply).trim().slice(0, 40),
            ms: Date.now() - t0,
          }));
        } catch (e) {
          send(res, 400, JSON.stringify({ ok: false, error: String(e.message || e).slice(0, 300) }));
        }
        return;
      }
      if (pathname === '/api/grow/start') {
        send(res, 400, JSON.stringify({ error: '在线分享版不提供情绪库自成长，请在本地完整版运行' }));
        return;
      }
      if (pathname === '/api/analyze') {
        let text = String(payload.text == null ? '' : payload.text).trim();
        if (text.length < 12) { send(res, 400, JSON.stringify({ error: '文字太短' })); return; }
        if (text.length > 12000) text = text.slice(0, 12000);
        let got;
        try {
          got = await analyze(ctx, text, req);
        } catch (e) {
          if (e && e.quota) { send(res, 429, JSON.stringify({ error: String(e.message), quota: true })); return; }
          throw e;
        }
        send(res, 200, JSON.stringify({
          segments: got.res.segments, prompt: got.res.prompt,
          arc: got.res.arc, model: ctx.llmModel || MODEL0, cached: got.cached,
        }));
        return;
      }
      if (pathname === '/api/ask') {
        const q = String(payload.question == null ? '' : payload.question).trim();
        if (!q) { send(res, 400, JSON.stringify({ error: '问题不能为空' })); return; }
        const text = LAST.text, result = LAST.result;
        if (!result) { send(res, 409, JSON.stringify({ error: '请先做一次 AI 深度分析，再追问' })); return; }
        // 追问同样是一次模型调用，走同一条体验配额
        if (!ctx.llmFromUser) {
          const q = takeAiQuota(clientIp(req));
          if (!q.ok) { send(res, 429, JSON.stringify({ error: String(q.message), quota: true })); return; }
        }
        let si = null;
        const sv = payload.segment;
        if (sv !== null && sv !== undefined && sv !== '') {
          const n = parseInt(sv, 10);
          if (Number.isFinite(n)) si = n;
        }
        const arc = result.arc || {};
        let focus = '整体情绪弧线：' + (arc.type || '未标注') + '（转折段 ' + JSON.stringify(arc.turns || []) +
          '，高潮段 ' + (arc.climax || 0) + '，余韵 ' + (arc.ending || '') + '）\n';
        if (si !== null && si >= 1 && si <= result.segments.length) {
          const s = result.segments[si - 1];
          const p = s.primary || {};
          focus += '用户针对第 ' + si + ' 段追问，该段分析：\n原文摘录：' + s.text +
            '\n主导情绪：' + (p.word || '') + '（明暗' + numOf(p.v, 0).toFixed(2) + ' 强度' + numOf(p.a, 0).toFixed(2) + '）\n' +
            '并存情绪：' + (s.secondary || []).map(w => w.word + '(明暗' + numOf(w.v, 0).toFixed(2) + '强度' + numOf(w.a, 0).toFixed(2) + ')').join('、') + '\n' +
            '表层：' + (s.surface || '') + '\n潜层：' + (s.subtext || '') + '\n' +
            '叙事功能：' + (s.function || '') + '\n意象：' + (s.imagery || '') + '\n';
        }
        const histLines = [];
        const histArr = Array.isArray(payload.history) ? payload.history.slice(-4) : [];
        for (const h of histArr) {
          if (!h || typeof h !== 'object') continue;
          const hq = String(h.q == null ? '' : h.q).trim().slice(0, 300);
          const ha = String(h.a == null ? '' : h.a).trim().slice(0, 1200);
          if (hq && ha) histLines.push('问：' + hq + '\n答：' + ha);
        }
        const user = '原文：\n' + text + '\n\n' + focus + '\n\n' +
          (histLines.length ? '以下是之前几轮追问与回答，请在此基础上延续回答：\n' + histLines.join('\n\n') + '\n\n' : '') +
          '用户问题：' + q;
        const answer = await callLLM(ctx, ASK_SYSTEM, user, 800, 0.4);
        send(res, 200, JSON.stringify({ answer }));
        return;
      }
      if (pathname === '/api/music/create') {
        if (!ctx.sunoFromUser) {
          send(res, 403, JSON.stringify({ error: 'Suno 成品生成需要填入自己的 Suno API Key（右上角「API Key 设置」）。浏览器里的实时合成配乐不受影响。' }));
          return;
        }
        const desc = String(payload.description == null ? '' : payload.description).trim();
        if (!desc) { send(res, 400, JSON.stringify({ error: '缺少 description' })); return; }
        if (desc.length > 3000) { send(res, 400, JSON.stringify({ error: 'description 超过 3000 字符' })); return; }
        const body = {
          description: desc,
          model: SUNO_MODEL,
          instrumental: !!payload.instrumental,
          accept_mode: 'async',
        };
        const j = await sunoCall(ctx, 'POST', '/music/create', body, { 'Idempotency-Key': crypto.randomUUID() }, 60000);
        send(res, 200, JSON.stringify({ data: (j.data !== undefined ? j.data : j) }));
        return;
      }
      if (pathname === '/api/music/query') {
        if (!ctx.sunoFromUser) {
          send(res, 403, JSON.stringify({ error: 'Suno 成品生成需要填入自己的 Suno API Key（右上角「API Key 设置」）。' }));
          return;
        }
        const ids = String(payload.song_ids == null ? '' : payload.song_ids).trim();
        if (!ids) { send(res, 400, JSON.stringify({ error: '缺少 song_ids' })); return; }
        const j = await sunoCall(ctx, 'POST', '/music/query', { model: SUNO_MODEL, song_ids: ids }, null, 60000);
        const songs = Array.isArray(j) ? j : (j.data || []);
        send(res, 200, JSON.stringify({ songs }));
        return;
      }
    } catch (e) {
      send(res, 502, JSON.stringify({ error: String(e.message || e).slice(0, 500) }));
      return;
    }
    return;
  }

  send(res, 405, JSON.stringify({ error: 'method not allowed' }));
});

server.listen(PORT, '0.0.0.0', () => {
  console.log('文声已启动：http://0.0.0.0:' + PORT + '  (model ' + MODEL0 + ')');
});
