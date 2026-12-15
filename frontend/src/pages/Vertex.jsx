import { useEffect, useState } from "react";
import { Check, ChevronDown, Copy, Plus, Trash2 } from "lucide-react";
import api, { errorText } from "../api";

const path = "/vertex/keys";
const modelOrder = new Intl.Collator("en", { numeric: true });
function compareModelNames(a, b) {
  const versionA = a.split("-")[1];
  const versionB = b.split("-")[1];
  return modelOrder.compare(versionB, versionA) || modelOrder.compare(a, b);
}
const safetyFilters = [
  ["HARM_CATEGORY_HATE_SPEECH", "仇恨言论"],
  ["HARM_CATEGORY_HARASSMENT", "骚扰"],
  ["HARM_CATEGORY_SEXUALLY_EXPLICIT", "露骨色情"],
  ["HARM_CATEGORY_DANGEROUS_CONTENT", "危险内容"],
];

export default function Vertex() {
  const [data, setData] = useState(null);
  const [key, setKey] = useState("");
  const [projectId, setProjectId] = useState("");
  const [proxyUrl, setProxyUrl] = useState("");
  const [keysOpen, setKeysOpen] = useState(false);
  const [editing, setEditing] = useState(null);
  const [query, setQuery] = useState("");
  const [keyPage, setKeyPage] = useState(1);
  const [modelMode, setModelMode] = useState("vertex/");
  const [missingOnly, setMissingOnly] = useState(false);
  const [copied, setCopied] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    api.get(path, { signal: controller.signal }).then(({ data }) => setData(data)).catch((error) => {
      if (!controller.signal.aborted) setError(errorText(error));
    });
    return () => controller.abort();
  }, []);

  async function update(request) {
    setBusy(true);
    setError("");
    try {
      setData((await request()).data);
      return true;
    } catch (error) {
      setError(errorText(error));
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function addKey(event) {
    event.preventDefault();
    const payload = { key: key.trim(), project_id: projectId.trim() };
    if (proxyUrl.trim()) payload.proxy_url = proxyUrl.trim();
    if (await update(() => api.post(path, payload))) {
      setKey("");
      setProjectId("");
      setProxyUrl("");
    }
  }

  async function saveKey(event, id) {
    event.preventDefault();
    const payload = { project_id: editing.projectId.trim() };
    if (editing.clearProxy) payload.proxy_url = "";
    else if (editing.proxyUrl.trim()) payload.proxy_url = editing.proxyUrl.trim();
    if (await update(() => api.patch(`${path}/${id}`, payload))) {
      setEditing(null);
    }
  }

  async function toggleSafetyFilter(category, enabled) {
    await update(async () => {
      const { data: saved } = await api.put("/vertex/safety-settings", {
        ...data.safety_filters,
        [category]: enabled,
      });
      return { data: { ...data, ...saved } };
    });
  }

  const term = query.trim().toLowerCase();
  const keys = data?.keys || [];
  const missing = keys.filter(item => !item.project_id).length;
  const matches = keysOpen ? keys.filter(item =>
    (!missingOnly || !item.project_id) && (!term || item.suffix.toLowerCase().includes(term) || item.project_id?.toLowerCase().includes(term))
  ) : [];
  const pages = Math.max(1, Math.ceil(matches.length / 25));
  const page = Math.min(keyPage, pages);
  async function copyModel(model) {
    try {
      await navigator.clipboard.writeText(model);
      setCopied(model);
    } catch {
      setError("复制失败，可选中模型名手动复制。");
    }
  }

  return (
    <div className="vertex-layout">
      {error && <div role="alert" className="notice notice-error">{error}</div>}
      {data && <div className="card metric-grid">
        <div><span>已保存 Key</span><strong>{keys.length.toLocaleString()}</strong></div>
        <div><span>独立项目</span><strong>{new Set(keys.map(item => item.project_id).filter(Boolean)).size.toLocaleString()}</strong></div>
        <div><span>缺少项目 ID</span><strong className={missing ? "tone-amber" : ""}>{missing}</strong></div>
        <div><span>基础模型</span><strong>{data.models.filter(model => model.startsWith("vertex/")).length}</strong></div>
      </div>}
      <section className="card vertex-credentials grid gap-4">
        <h2 className="section-title">添加 Vertex Key</h2>
        <form onSubmit={addKey} className="grid gap-2">
          <div className="flex flex-wrap items-end gap-2">
            <label className="grid min-w-[10rem] flex-1 gap-2 font-medium">
              Vertex API Key
              <input
                className="input" type="password" autoComplete="off" maxLength={256}
                value={key} onChange={(event) => setKey(event.target.value)} required
              />
            </label>
            <label className="grid min-w-[10rem] flex-1 gap-2 font-medium">
              Google Cloud Project ID
              <input
                className="input" autoComplete="off" maxLength={30}
                value={projectId} onChange={(event) => setProjectId(event.target.value)} required
              />
            </label>
            <label className="grid min-w-[10rem] flex-1 gap-2 font-medium">
              专属代理
              <input
                className="input" type="password" autoComplete="off" placeholder="留空使用全局代理"
                value={proxyUrl} onChange={(event) => setProxyUrl(event.target.value)}
              />
            </label>
            <button type="submit" className="btn btn-primary" disabled={busy || !data || !key.trim() || !projectId.trim()}>
              <Plus size={16} /> 添加 Key
            </button>
          </div>
        </form>
        {data?.keys.length > 0 ? (
          <div>
            <button
              type="button" className="section-title flex w-full items-center justify-between gap-2 py-2"
              aria-expanded={keysOpen} aria-controls="vertex-key-list"
              onClick={() => setKeysOpen((open) => !open)}
            >
              已保存的 Key（{data.keys.length}）
              <ChevronDown size={16} className={keysOpen ? "rotate-180" : ""} aria-hidden="true" />
            </button>
            {keysOpen && <div className="flex flex-wrap items-center gap-3 my-3"><input className="input flex-1 min-w-[12rem]" type="search" aria-label="搜索已保存的 Key"
              placeholder="搜索项目 ID 或 Key 末四位" value={query}
              onChange={event => { setQuery(event.target.value); setKeyPage(1); }} />
              <label className="flex items-center gap-2 text-xs"><input type="checkbox" checked={missingOnly}
                onChange={e => {setMissingOnly(e.target.checked); setKeyPage(1);}}/>缺少项目 ID</label></div>}
            <ul id="vertex-key-list" hidden={!keysOpen} className="divide-y divide-dark-700">
              {keysOpen && matches.slice((page - 1) * 25, page * 25).map(({ id, suffix, project_id, has_proxy }) => (
                <li key={id} className="flex flex-wrap items-center gap-2 py-2">
                  <code>•••• {suffix}</code>
                  {editing?.id === id ? (
                    <form onSubmit={(event) => saveKey(event, id)} className="flex flex-1 flex-wrap items-center gap-2">
                      <input
                        className="input min-w-[10rem] flex-1" aria-label={`Key ${suffix} 的 Project ID`}
                        value={editing.projectId} maxLength={30} required
                        onChange={(event) => setEditing({ ...editing, projectId: event.target.value })}
                      />
                      <input
                        className="input min-w-[10rem] flex-1" type="password" autoComplete="off"
                        aria-label={`Key ${suffix} 的专属代理`}
                        placeholder={has_proxy ? "留空保留现有代理" : "留空使用全局代理"}
                        disabled={editing.clearProxy} value={editing.proxyUrl}
                        onChange={(event) => setEditing({ ...editing, proxyUrl: event.target.value })}
                      />
                      {has_proxy && (
                        <label className="flex items-center gap-2">
                          <input type="checkbox" checked={editing.clearProxy}
                            onChange={(event) => setEditing({ ...editing, clearProxy: event.target.checked })} />
                          移除专属代理
                        </label>
                      )}
                      <button type="submit" className="btn btn-primary" disabled={busy || !editing.projectId.trim()}>保存</button>
                      <button type="button" className="btn btn-secondary" disabled={busy} onClick={() => setEditing(null)}>取消</button>
                    </form>
                  ) : (
                    <button
                      type="button" className="btn btn-secondary" disabled={busy}
                      title="编辑 Project ID 和代理"
                      onClick={() => setEditing({ id, projectId: project_id, proxyUrl: "", clearProxy: false })}
                    >
                      {project_id || "补填 Project ID"}
                      {has_proxy && <span className="text-gray-400"> · 专属代理</span>}
                    </button>
                  )}
                  <button
                    type="button"
                    className="icon-button ml-auto"
                    title="删除 Key"
                    aria-label={`删除末尾为 ${suffix} 的 Key`}
                    disabled={busy}
                    onClick={() => {
                      if (window.confirm(`删除末尾为 ${suffix} 的 Key？`)) update(() => api.delete(`${path}/${id}`));
                    }}
                  >
                    <Trash2 size={16} />
                  </button>
                </li>
              ))}
            </ul>
            {keysOpen && <div className="key-pages">
              <span>{matches.length ? "共 " + matches.length + " 把" : "没有匹配的 Key"}</span>
              {pages > 1 && <>
                <button disabled={page === 1} onClick={() => setKeyPage(page - 1)}>上一页</button>
                <span>{page} / {pages}</span>
                <button disabled={page === pages} onClick={() => setKeyPage(page + 1)}>下一页</button>
              </>}
            </div>}
          </div>
        ) : <p className="text-gray-500">{data ? "尚未添加 Key" : error ? "读取 Key 失败" : "正在加载"}</p>}
      </section>
      <section className="card grid gap-3">
        <h2 className="section-title">安全过滤</h2>
        <p className="page-note">拦截中等及以上风险，修改即时生效。</p>
        <ul className="safety-list">
          {safetyFilters.map(([category, label]) => {
            const enabled = data?.safety_filters?.[category] === true;
            return (
              <li key={category} className="flex items-center justify-between gap-3">
                <span>{label}</span>
                <button
                  type="button" className="switch" role="switch" aria-label={label}
                  aria-checked={enabled} disabled={busy || !data}
                  onClick={() => toggleSafetyFilter(category, !enabled)}
                >
                  <span />
                </button>
              </li>
            );
          })}
        </ul>
      </section>
      {data?.models.length > 0 && (
        <section className="card vertex-models grid gap-3">
          <h2 className="section-title">模型名称</h2>
          <div className="choice-options" role="group" aria-label="模型模式">
            {["vertex/", "流式抗截断/"].map(prefix => <button key={prefix} aria-pressed={prefix === modelMode}
              onClick={() => setModelMode(prefix)}>{prefix === "vertex/" ? "普通生成" : "流式抗截断"}</button>)}
          </div>
          <ul className="model-list">
            {data.models.filter(model => model.startsWith(modelMode)).sort(compareModelNames).map(model => (
              <li key={model}><code>{model}</code>
                <button className="icon-button" aria-label={"复制 " + model} title={copied === model ? "已复制" : "复制模型名称"} onClick={() => copyModel(model)}>
                  {copied === model ? <Check size={15} /> : <Copy size={15} />}
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
