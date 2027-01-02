import fastify from 'fastify';
import axios from 'axios';

const SOURCES = JSON.parse('__CAT_SOURCES_PLACEHOLDER_9f3a__');
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36';

let server = null;
let stopFlag = false;

function apiUrl(base, params) {
  const clean = String(base || '').replace(/[?&]ac=list.*$/, '').replace(/\/+$/, '');
  return clean + (clean.includes('?') ? '&' : '?') + params;
}

async function requestJson(base, params) {
  const url = apiUrl(base, params);
  const res = await axios.get(url, {
    timeout: 15000,
    headers: { 'User-Agent': UA, Accept: 'application/json,text/plain,*/*' },
    validateStatus: () => true,
    responseType: 'text',
  });
  const text = typeof res.data === 'string' ? res.data : JSON.stringify(res.data);
  try {
    return JSON.parse(text);
  } catch {
    const s = text.indexOf('{');
    const e = text.lastIndexOf('}');
    if (s >= 0 && e > s) {
      try { return JSON.parse(text.slice(s, e + 1)); } catch {}
    }
    return { list: [] };
  }
}

function mapListItem(v) {
  return {
    vod_id: String(v.vod_id ?? v.id ?? ''),
    vod_name: String(v.vod_name ?? v.name ?? ''),
    vod_pic: String(v.vod_pic ?? v.pic ?? ''),
    vod_remarks: String(v.vod_remarks ?? v.remarks ?? ''),
    vod_year: String(v.vod_year ?? ''),
    type_name: String(v.type_name ?? ''),
  };
}

function mapDetailItem(v) {
  return {
    vod_id: String(v.vod_id ?? v.id ?? ''),
    vod_name: String(v.vod_name ?? v.name ?? ''),
    vod_pic: String(v.vod_pic ?? v.pic ?? ''),
    type_name: String(v.type_name ?? ''),
    vod_year: String(v.vod_year ?? ''),
    vod_area: String(v.vod_area ?? ''),
    vod_remarks: String(v.vod_remarks ?? ''),
    vod_actor: String(v.vod_actor ?? ''),
    vod_director: String(v.vod_director ?? ''),
    vod_content: String(v.vod_content ?? '').replace(/\s+/g, ' ').trim(),
    vod_play_from: String(v.vod_play_from ?? ''),
    vod_play_url: String(v.vod_play_url ?? ''),
  };
}

function buildSpider(src) {
  const meta = { key: src.key, name: src.name, type: 3 };
  return {
    meta,
    api: async (app) => {
      app.post('/init', async () => ({}));
      app.post('/home', async () => {
        try {
          const d = await requestJson(src.api, 'ac=list');
          const cls = (d.class || d.classes || [])
            .map((c) => ({
              type_id: String(c.type_id ?? c.id ?? ''),
              type_name: String(c.type_name ?? c.name ?? '').trim(),
            }))
            .filter((c) => c.type_id && c.type_name);
          if (cls.length) return { class: cls };
        } catch {}
        return { class: [{ type_id: '1', type_name: '全部' }] };
      });
      app.post('/category', async (req) => {
        const body = req.body || {};
        const id = body.id ?? body.tid ?? '';
        const page = body.page || 1;
        const d = await requestJson(src.api, `ac=videolist&t=${encodeURIComponent(id)}&pg=${encodeURIComponent(page)}`);
        return {
          page: Number(d.page) || Number(page) || 1,
          pagecount: Number(d.pagecount) || 1,
          total: Number(d.total) || 0,
          list: (d.list || []).map(mapListItem).filter((v) => v.vod_id && v.vod_name),
        };
      });
      app.post('/detail', async (req) => {
        const body = req.body || {};
        const ids = Array.isArray(body.id) ? body.id : [body.id];
        const list = [];
        for (const id of ids) {
          if (id === undefined || id === null || id === '') continue;
          const d = await requestJson(src.api, `ac=detail&ids=${encodeURIComponent(id)}`);
          const v = (d.list || [])[0];
          if (v) list.push(mapDetailItem(v));
        }
        return { list };
      });
      app.post('/play', async (req) => {
        const id = String((req.body || {}).id || '');
        return { parse: 0, url: id };
      });
      app.post('/search', async (req) => {
        const body = req.body || {};
        const wd = String(body.wd || body.keyword || '');
        const page = body.page || 1;
        const d = await requestJson(src.api, `ac=videolist&wd=${encodeURIComponent(wd)}&pg=${encodeURIComponent(page)}`);
        return {
          page: Number(d.page) || Number(page) || 1,
          pagecount: Number(d.pagecount) || 1,
          total: Number(d.total) || 0,
          list: (d.list || []).map(mapListItem).filter((v) => v.vod_id && v.vod_name),
        };
      });
    },
  };
}

const spiders = SOURCES.map(buildSpider);

export async function start(config) {
  stopFlag = false;
  server = fastify({
    serverFactory: globalThis.catServerFactory,
    forceCloseConnections: true,
    logger: false,
    maxParamLength: 10240,
  });
  server.messageToDart = async (data) => {
    try {
      const port = typeof catDartServerPort === 'function' ? catDartServerPort() : 0;
      if (!port) return null;
      const resp = await axios.post(`http://127.0.0.1:${port}/msg`, data, { timeout: 5000 });
      return resp.data;
    } catch {
      return null;
    }
  };
  server.address = function () {
    const result = this.server.address();
    const host = result.address === '::' || result.address === '0.0.0.0' ? '127.0.0.1' : result.address;
    result.url = `http://${host}:${result.port}`;
    result.dynamic = 'js2p://_WEB_';
    return result;
  };
  server.addHook('onError', async (_request, _reply, error) => {
    if (!error.statusCode) error.statusCode = 500;
    return error;
  });
  server.stop = false;
  server.config = config || {};
  server.db = {
    getData: async () => ({}),
    push: async () => true,
    delete: async () => true,
  };

  const prefix = '/spider';
  for (const sp of spiders) {
    const p = `${prefix}/${sp.meta.key}/${sp.meta.type}`;
    server.register(sp.api, { prefix: p });
  }

  server.register(async (app) => {
    app.get('/check', async () => ({ run: !stopFlag }));
    const buildConfig = () => {
      const cfg = {
        video: { sites: [] },
        read: { sites: [] },
        comic: { sites: [] },
        music: { sites: [] },
        pan: { sites: [] },
        color: (server.config && server.config.color) || [],
      };
      for (const sp of spiders) {
        const site = Object.assign({}, sp.meta, {
          key: 'nodejs_' + sp.meta.key,
          api: `${prefix}/${sp.meta.key}/${sp.meta.type}`,
        });
        cfg.video.sites.push(site);
      }
      return cfg;
    };
    app.get('/config', async () => buildConfig());
    app.get('/full-config', async () => buildConfig());
  });

  const port = Number(process.env.DEV_HTTP_PORT || 0);
  await server.listen({ port, host: '127.0.0.1' });
}

export async function stop() {
  stopFlag = true;
  if (server) {
    try { await server.close(); } catch {}
    server = null;
  }
}

