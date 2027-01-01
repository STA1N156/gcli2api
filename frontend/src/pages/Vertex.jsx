import { useEffect, useState } from "react";
import CopyButton from "../components/CopyButton";
import { Pencil, Plus, Search, ShieldCheck, Trash2 } from "lucide-react";
import Drawer from "../components/Drawer";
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

export default function Vertex({heading}) {
  const [data, setData] = useState(null);
  const [key, setKey] = useState("");
  const [projectId, setProjectId] = useState("");
  const [proxyUrl, setProxyUrl] = useState("");
  const [drawer, setDrawer] = useState("");
  const [keysOpen, setKeysOpen] = useState(false);
  const [editing, setEditing] = useState(null);
  const [query, setQuery] = useState("");
  const [keyPage, setKeyPage] = useState(1);
  const [filter, setFilter] = useState("all");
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

  function closeDrawer() {
    if (busy) return;
    setDrawer("");
    setEditing(null);
    setKey("");
    setProjectId("");
    setProxyUrl("");
    setError("");
  }

  async function addKey(event) {
    event.preventDefault();
    const payload = { key: key.trim(), project_id: projectId.trim() };
    if (proxyUrl.trim()) payload.proxy_url = proxyUrl.trim();
    if (await update(() => api.post(path, payload))) {
      closeDrawer();
    }
  }

  async function saveKey(event, id) {
    event.preventDefault();
    const payload = { project_id: editing.projectId.trim() };
    if (editing.clearProxy) payload.proxy_url = "";
    else if (editing.proxyUrl.trim()) payload.proxy_url = editing.proxyUrl.trim();
    if (await update(() => api.patch(`${path}/${id}`, payload))) {
      closeDrawer();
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
  const projects = new Map();
  for (const {project_id:id} of keys) if (id) projects.set(id, (projects.get(id) || 0) + 1);
  const models = data?.models.filter(model => model.startsWith("vertex/")).sort(compareModelNames) || [];
  const matches = keysOpen ? keys.filter(item =>
    (filter === "all" || (filter === "missing" ? !item.project_id : projects.get(item.project_id) > 1)) &&
    (!term || item.suffix.toLowerCase().includes(term) || item.project_id?.toLowerCase().includes(term))
  ) : [];
  const pages = Math.max(1, Math.ceil(matches.length / 25));
  const page = Math.min(keyPage, pages);
  const warning = error && <div role="alert" className="notice notice-error">{error}</div>;
  const copy = id => <CopyButton className="copy-model" value={id} label={"复制 " + id}><code>{id}</code></CopyButton>;
  return <>
    {heading(<div className="toolbar">
      <button className="btn btn-secondary" disabled={!data || busy} onClick={() => setDrawer("安全过滤")}><ShieldCheck size={16}/>安全过滤</button>
      <button className="btn btn-primary" disabled={!data || busy} onClick={() => setDrawer("添加密钥")}><Plus size={16}/>添加密钥</button>
    </div>, "Vertex AI")}
    {!drawer && warning}
    {!data ? !error && <div className="empty-state">正在读取密钥…</div> : <section className="vertex-list">
      <div className="section-bar listing-bar">
        <div className="tabs">
          <button aria-pressed={!keysOpen} onClick={() => setKeysOpen(false)}>模型目录 <span>{models.length}</span></button>
          <button aria-pressed={keysOpen} onClick={() => setKeysOpen(true)}>密钥列表 <span>{keys.length}</span></button>
        </div>
        <span className="page-note">{projects.size} 个独立项目</span>
      </div>
      {keysOpen ? <>
        <div className="toolbar key-filters">
          <label className="search-field"><Search size={16}/><input type="search" aria-label="搜索已保存的 Key"
            placeholder="搜索项目 ID 或 Key 末四位" value={query}
            onChange={event => { setQuery(event.target.value); setKeyPage(1); }}/></label>
          <div className="choice-options">
            {[["all","全部"],["missing","缺少项目 ID"],["duplicate","重复项目"]].map(([id,label]) =>
              <button key={id} aria-pressed={filter===id} onClick={() => {setFilter(id);setKeyPage(1);}}>{label}</button>)}
          </div>
        </div>
        <table className="keys-table">
          <thead><tr><th>项目 ID</th><th>API Key</th><th>代理</th><th>操作</th></tr></thead>
          <tbody>{matches.slice((page-1)*25,page*25).map(item =>
            <tr key={item.id}>
              <td>{item.project_id || <span className="tone-amber">待补填</span>}</td>
              <td><code>•••• {item.suffix}</code></td><td>{item.has_proxy ? "专属代理" : "—"}</td>
              <td>
                <button className="icon-button" title="编辑" aria-label={"编辑 " + item.suffix} disabled={busy}
                  onClick={() => {
                    setEditing({id:item.id,projectId:item.project_id,hasProxy:item.has_proxy,clearProxy:false,proxyUrl:"",suffix:item.suffix});
                    setDrawer("编辑密钥");
                  }}><Pencil size={15}/></button>
                <button className="icon-button" title="删除" aria-label={"删除 " + item.suffix} disabled={busy}
                  onClick={() => {if (window.confirm(`删除末尾为 ${item.suffix} 的 Key？`)) update(() => api.delete(path+"/"+item.id));}}>
                  <Trash2 size={16}/>
                </button>
              </td>
            </tr>)}</tbody>
        </table>
        <div className="key-pages">
          <span>{matches.length ? "共 " + matches.length + " 把" : "没有匹配的 Key"}</span>
          {pages > 1 && <>
            <button disabled={page === 1} onClick={() => setKeyPage(page-1)}>上一页</button>
            <span>{page} / {pages}</span>
            <button disabled={page === pages} onClick={() => setKeyPage(page+1)}>下一页</button>
          </>}
        </div>
      </> : models.length ? <table className="models-table">
        <thead><tr><th>基础模型</th><th>普通生成</th><th>流式抗截断</th></tr></thead>
        <tbody>{models.map(id => <tr key={id}>
          <td>{id.slice(7)}</td>
          <td>{copy(id)}</td>
          <td>{data.models.includes("流式抗截断/" + id.slice(7)) ? copy("流式抗截断/" + id.slice(7)) : "—"}</td>
        </tr>)}</tbody>
      </table> : <div className="empty-state">添加密钥和项目 ID 后可查看模型</div>}
    </section>}
    {drawer && <Drawer title={drawer} onClose={closeDrawer}>
      {warning}
      {drawer === "安全过滤" ? <>
        <p className="page-note">拦截中等及以上风险，修改即时生效。</p>
        <ul className="safety-list">{safetyFilters.map(([category,label]) => {
          const enabled = data?.safety_filters?.[category] === true;
          return <li key={category}>{label}
            <button type="button" className="switch" role="switch" aria-label={label}
              aria-checked={enabled} disabled={busy} onClick={() => toggleSafetyFilter(category,!enabled)}><span/></button>
          </li>;
        })}</ul>
      </> : <form onSubmit={editing ? event => saveKey(event,editing.id) : addKey}>
        {editing ? <code>•••• {editing.suffix}</code> : <label>Vertex API Key
          <input className="input" type="password" autoComplete="off" maxLength={256}
            value={key} onChange={event => setKey(event.target.value)} required/>
        </label>}
        <label>Google Cloud Project ID
          <input className="input" autoComplete="off" maxLength={30} required value={editing ? editing.projectId : projectId}
            onChange={e => editing ? setEditing({...editing,projectId:e.target.value}) : setProjectId(e.target.value)}/>
        </label>
        <label>专属代理
          <input className="input" type="password" autoComplete="off" disabled={editing?.clearProxy}
            placeholder={editing?.hasProxy ? "留空保留现有代理" : "可选"} value={editing ? editing.proxyUrl : proxyUrl}
            onChange={e => editing ? setEditing({...editing,proxyUrl:e.target.value}) : setProxyUrl(e.target.value)}/>
        </label>
        {editing?.hasProxy && <label className="toolbar"><input type="checkbox" checked={editing.clearProxy}
          onChange={event => setEditing({...editing,clearProxy:event.target.checked})}/>移除专属代理</label>}
        <button className="btn btn-primary" disabled={busy || (editing ? !editing.projectId.trim() : !key.trim() || !projectId.trim())}>
          {busy ? "保存中…" : "保存"}
        </button>
      </form>}
    </Drawer>}
  </>;
}
