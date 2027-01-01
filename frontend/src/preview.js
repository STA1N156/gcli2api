// In-memory fixtures, loaded only by `npm run demo`. No production connections.
const now = Date.now() / 1000;
let items = Array.from({ length: 2046 }, (_, index) => ({
  filename: `antigravity-account-${String(index + 1).padStart(4, "0")}.json`,
  user_email: `account.${String(index + 1).padStart(4, "0")}@example.com`,
  tier: index % 7 === 1 ? "ultra_lite" : index % 5 === 0 ? "ultra" : "pro",
  disabled: index % 31 === 9,
  error_codes: index % 19 === 7 ? [429] : index % 31 === 9 ? [403] : [],
  enable_credit: index % 9 === 2,
  last_success: now - index * 114,
  model_cooldowns: index % 13 === 4 ? { "gemini-3.8-flash": now + 2300 } : {},
}));
let settings = {
  credentials_dir: "./creds",
  proxy: "",
  host: "0.0.0.0",
  port: 7861,
  api_password: "preview-only",
  panel_password: "preview-only",
  oauth_proxy_url: "https://oauth2.googleapis.com",
  googleapis_proxy_url: "https://www.googleapis.com",
  antigravity_api_url: "https://daily-cloudcode-pa.googleapis.com",
  credential_retry_limit_enabled: true,
  antigravity_account_concurrency: 3,
  max_retry_credentials: 15,
  vertex_max_retry_credentials: 5,
  vertex_retries_per_key: 0,
  vertex_429_backoff_step: 0.5,
  vertex_429_gentle_retry: false,
  credential_retry_interval: 0.5,
  session_affinity_enabled: true,
  session_affinity_ttl_seconds: 3600,
  return_thoughts_to_frontend: true,
  antigravity_stream2nostream: true,
  empty_output_error_enabled: true,
  compatibility_mode_enabled: false,
  keepalive_url: "",
  keepalive_interval: 300,
};
const windows = {
  gemini: {
    "5h": { remaining_percent: 76.4 },
    "7d": { remaining_percent: 63.8 },
  },
  claude: {
    "5h": { remaining_percent: 82.1 },
    "7d": { remaining_percent: 54.6 },
  },
};
const summary = {
  success: true,
  updated_at: now - 360,
  enabled_accounts: 1980,
  checked_accounts: 1980,
  model_summaries: Object.entries(windows).flatMap(([family, periods]) =>
    Object.entries(periods).map(([period, data]) => ({
      family,
      period,
      ...data,
    })),
  ),
};
let capture = { active: false, captured_count: 0, target_count: 3 };
const models = ["gemini-helium","gemini-4-argon","gemini-4-hydrogen","gemini-4-neon","gemini-3.8-flash","gemini-4-carbon","gemini-3.7-flash","gemini-3.5-flash","gemini-3.1-pro-preview"];
let keys = Array.from({length:86}, (_,i) => ({
  id: String(i), suffix: String(1100+i), project_id:i < 84 ? "sample-" + (i+1) : "", has_proxy:i % 12 === 0,
}));
let safety_filters = {};
const pool = { enabled:true, interval_seconds:90, block_after_requests:100, block_failure_percent:75, current_index:86, next_at:now+73, total:320, rotations:405, rounds:1 };
function usage(minutes) {
  const time = Math.floor(Date.now()/1000);
  const step = minutes === 1440 ? 30 : 1;
  const start = (Math.floor(time/60) - minutes + 1) * 60;
  const rows = models.slice(0,5).flatMap((model,index) =>
    Array.from({length: minutes/step}, (_, bucket) => {
      const n = bucket + Math.floor(start/60/step);
      const volume = 1.1 + Math.sin(n/5)*.31 + Math.sin(n/1.8)*.14 + .11*Math.cos(n*3);
      const requests = Math.round(step * volume * [71,48,38,25,11][index]);
      const final_429 = Math.round(requests * (.03 + (.5+.5*Math.sin(n/4 + index/3))**4 * [.48,.28,.14,.08,.1][index]));
      const recovered = Math.round((requests - final_429) * (.08+.05*Math.cos(n/3)));
      const throttled = final_429 * 3 + recovered;
      const quota = Math.floor(throttled*.14);
      const exhausted = Math.floor(throttled*.81);
      return {bucket, model, requests, succeeded:requests-final_429-Math.floor(requests*.018),
        final_429, attempts:requests+throttled-final_429, throttled, quota, exhausted, recovered};
    }));
  const outcomes = models.slice(0,5).map((model,i) => ({model, seen:80, ok:70+i, limited:36-i*4, mixed:26-i*3, denied:0}));
  return {minutes,step,start,time,rows,outcomes};
}

export async function respond(config) {
  await new Promise((resolve) => setTimeout(resolve, 140));
  const url = new URL(config.url, "http://preview.local");
  const path = decodeURIComponent(url.pathname);
  const params = { ...Object.fromEntries(url.searchParams), ...config.params };
  const body =
    typeof config.data === "string"
      ? JSON.parse(config.data)
      : config.data || {};
  const result = (data) => ({
    data,
    status: 200,
    statusText: "OK",
    headers: {},
    config,
  });
  const fail = (message) => {
    const error = new Error(message);
    error.response = { status: 400, data: { detail: message } };
    throw error;
  };
  if (path === "/version/info")
    return result({
      success: true,
      version: "local-preview",
      antigravity_cli_version: "1.6.7",
      date: "本地开发",
      message: "上游 React 面板适配与样式优化",
      check_update: !!params.check_update,
      has_update: false,
    });
  if (path === "/auth/login") return result({ token: "preview-only" });
  if (path === "/vertex/usage") return result(usage(Number(params.minutes)));
  if (path.startsWith("/vertex/keys")) {
    const id = path.split("/").pop();
    if (config.method === "post") return fail("示例模式不保存真实密钥");
    if (config.method === "delete") keys = keys.filter(item => item.id !== id);
    if (config.method === "patch") keys = keys.map(item => item.id === id ? {...item, project_id:body.project_id} : item);
    return result({keys,models:models.flatMap(model => ["vertex/"+model, "流式抗截断/"+model]),safety_filters});
  }
  if (path === "/vertex/safety-settings") {
    safety_filters = body;
    return result({safety_filters});
  }
  if (path.startsWith("/vertex/proxy-pool")) {
    if (path.endsWith("/import")) return fail("示例模式不导入真实代理");
    if (config.method === "put") Object.assign(pool,body);
    const server_time = Date.now()/1000;
    if (pool.enabled && (path.endsWith("/rotate") || pool.next_at <= server_time)) {
      pool.current_index = pool.current_index % pool.total + 1;
      pool.next_at = server_time + pool.interval_seconds;
      pool.rotations++;
    }
    const stats = id => ({attempts:200, successes:198-id%60, throttled:id%60, connection_errors:2, final_requests:180, final_successes:178-id%40});
    const current = stats(pool.current_index);
    const page = Number(params.page || 1);
    return result({...pool,page,server_time,current_position:pool.current_index,current_page:Math.ceil(pool.current_index/50),counts:{healthy:304,failed:16},current_stats:current,
      sample_attempts:120,sample_connection_errors:1,sample_failures:Math.floor((current.throttled+current.connection_errors)/2),
      items:Array.from({length: Math.min(50,pool.total-(page-1)*50)}, (_,i) => {
        const id = (page-1)*50+i+1;
        return {id,address:"http://node-"+id+".example:8080",latency_ms:89+id,status:id%20?"healthy":"failed",stats:stats(id)};
      })});
  }
  if (path.startsWith("/auth/")) return fail("本地预览不发起真实 OAuth 授权。");
  if (path === "/config/get")
    return result({ config: { ...settings }, env_locked: ["host", "port"] });
  if (path === "/config/save") {
    settings = { ...settings, ...body.config };
    return result({ message: "已保存预览配置", saved_config: body.config });
  }
  if (path === "/config/request-capture/status")
    return result({ status: capture });
  if (path === "/config/request-capture/start") {
    capture = { ...capture, active: true };
    return result({ status: capture });
  }
  if (path === "/config/request-capture/stop") {
    capture = { ...capture, active: false };
    return result({ status: capture });
  }
  if (path === "/creds/concurrency")
    return result({
      limit: settings.antigravity_account_concurrency,
      active: 24 * settings.antigravity_account_concurrency + 56,
      queued: 7,
      queued_models: {"gemini-4-argon": {queued:5, max_candidates:18}, "gemini-4-carbon": {queued:2, max_candidates:6}},
      accounts: Object.fromEntries(items.filter(item => !item.disabled).slice(0,80).map((item,i) =>
        [item.filename,[i<24 ? settings.antigravity_account_concurrency : 1, i===0 ? 5 : i===1 ? 2 : 0]])),
    });
  if (path === "/creds/status") {
    const abnormal = (item) => item.disabled || item.error_codes.length > 0 || Object.values(item.model_cooldowns).some(t => t > Date.now()/1000);
    const filtered = items.filter(
      (item) =>
        (!params.search || (item.user_email+" "+item.filename).includes(params.search.toLowerCase())) &&
        (params.status_filter === "normal"
          ? !abnormal(item)
          : ["abnormal", "claude_abnormal", "gemini_abnormal"].includes(
                params.status_filter,
              )
            ? abnormal(item)
            : true) &&
        (!params.tier_filter ||
          params.tier_filter === "all" ||
          item.tier === params.tier_filter) &&
        (params.error_code_filter === "all" ||
          !params.error_code_filter ||
          item.error_codes.includes(Number(params.error_code_filter))) &&
        (params.cooldown_filter === "in_cooldown"
          ? Object.keys(item.model_cooldowns).length
          : params.cooldown_filter === "no_cooldown"
            ? !Object.keys(item.model_cooldowns).length
            : true),
    );
    const offset = Number(params.offset || 0),
      limit = Number(params.limit || 20);
    return result({
      items: filtered.slice(offset, offset + limit),
      total: filtered.length,
      stats: {
        total: items.length,
        normal: items.filter((item) => !abnormal(item)).length,
        abnormal: items.filter(abnormal).length,
      },
    });
  }
  if (path.startsWith("/creds/antigravity-credit-summary"))
    return result({ running: false, result: summary });
  if (path === "/creds/action" || path === "/creds/batch-action") {
    const names = body.filenames || [body.filename];
    items = items
      .filter(
        (item) => !(names.includes(item.filename) && body.action === "delete"),
      )
      .map((item) =>
        !names.includes(item.filename)
          ? item
          : {
              ...item,
              ...(body.action === "enable"
                ? { disabled: false }
                : body.action === "disable"
                  ? { disabled: true }
                  : { enable_credit: body.action === "enable_credit" }),
            },
      );
    return result({ message: `已更新 ${names.length} 条示例凭证`, errors: [] });
  }
  if (path.startsWith("/creds/quota/"))
    return result({ success: true, supported: true, windows });
  if (path.startsWith("/creds/errors/"))
    return result({
      error_codes: [429],
      error_messages: { 429: "示例：上游暂时限流，稍后重试。" },
    });
  if (path.startsWith("/creds/detail/"))
    return result({
      filename: path.split("/").pop(),
      content: { note: "仅显示预览数据，不含真实凭据" },
    });
  if (
    path.startsWith("/creds/test/") ||
    path.startsWith("/creds/verify-project/")
  )
    return result({
      success: true,
      model: "gemini-3.5-flash-lite",
      message: "预览成功；未发送真实模型请求。",
      project_id: "preview-project",
      subscription_tier: "ultra_lite",
    });
  if (path === "/creds/upload")
    return fail("本地预览不导入真实凭据，请勿上传账号文件。");
  if (config.responseType === "blob")
    return fail("此处仅预览界面，没有真实文件可下载。");
  return fail("该操作未在本地预览中启用。");
}
