import { useEffect, useRef, useState } from "react";
import Drawer from "../components/Drawer";
import { FileUp, Loader2, Pause, Play, RefreshCw, SlidersHorizontal, LocateFixed } from "lucide-react";
import api, { errorText } from "../api";

const endpoint = "/vertex/proxy-pool";
const names = { pending: "待检查", healthy: "连通", failed: "异常", skipped: "本轮跳过" };
const rate = (count, total) => total ? `${(100 * count / total).toFixed(1)}%` : "—";
const latency = ms => ms == null ? "—" : ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(2)} s`;

export default function VertexProxyPool({heading}) {
  const [data, setData] = useState(null);
  const [page, setPage] = useState(1);
  const [text, setText] = useState("");
  const [replace, setReplace] = useState(false);
  const [drawer, setDrawer] = useState("");
  const [formError, setFormError] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [now, setNow] = useState(Date.now() / 1000);
  const [interval, setIntervalSeconds] = useState(null);
  const [blockAfter, setBlockAfter] = useState(null);
  const [failurePercent, setFailurePercent] = useState(null);
  const fileInput = useRef(null);
  const locate = useRef(false);
  const initialPage = useRef(true);
  const clockOffset = useRef(0);

  useEffect(() => {
    if (locate.current && data?.page === page) {
      document.getElementById("proxy-current")?.scrollIntoView({block: "center"});
      locate.current = false;
    }
  }, [data, page]);

  useEffect(() => {
    let closed = false;
    const controller = new AbortController();
    let timer;
    async function load() {
      if (document.hidden) { timer = setTimeout(load, 2000); return; }
      try {
        const { data } = await api.get(endpoint, { params: { page }, signal: controller.signal });
        if (!closed) {
          if (initialPage.current && data.current_index) {
            initialPage.current = false;
            if (data.current_page && data.current_page !== page) {
              setPage(data.current_page);
              return;
            }
          }
          const last = Math.max(1, Math.ceil(data.total / 50));
          if (page > last) { setPage(last); return; }
          clockOffset.current = data.server_time - Date.now() / 1000;
          setNow(data.server_time);
          setData(data);
          setError("");
        }
      } catch (error) {
        if (!closed) setError(errorText(error));
      } finally {
        if (!closed) timer = setTimeout(load, 2000);
      }
    }
    load();
    return () => { closed = true; clearTimeout(timer); controller.abort(); };
  }, [page]);

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now() / 1000 + clockOffset.current), 1000);
    return () => clearInterval(timer);
  }, []);

  async function action(run, message) {
    setBusy(true);
    setFormError("");
    setError("");
    setNotice("");
    try {
      const result = await run();
      setData((await api.get(endpoint, { params: { page } })).data);
      setNotice(typeof message === "function" ? message(result.data) : message);
      return true;
    } catch (error) {
      if (drawer) setFormError(errorText(error));
      else setError(errorText(error));
      return false;
    } finally { setBusy(false); }
  }

  async function importList(event) {
    event.preventDefault();
    if (await action(() => api.post(`${endpoint}/import`, { text, replace }), result => `已导入 ${result.added} 条代理`)) {
      setText("");
      setReplace(false);
      setDrawer("");
      if (replace) setPage(1);
    }
  }

  const seconds = Math.max(0, Math.ceil((data?.next_at || 0) - now));
  const countdown = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  const pages = Math.max(1, Math.ceil((data?.total || 0) / 50));
  const position = data?.current_position;
  const progress = data?.total && position ? position / data.total * 100 : 0;
  const running = !!data?.enabled;
  const current = data?.current_stats;
  const visitAttempts = Math.max(0, (current?.attempts || 0) - (data?.sample_attempts || 0));
  const visitFailures = Math.max(0, (current?.throttled || 0) + (current?.connection_errors || 0) - (data?.sample_failures || 0));
  const visitConnections = Math.max(0, (current?.connection_errors || 0) - (data?.sample_connection_errors || 0));
  const closeDrawer = () => {
    if (busy) return;
    setDrawer("");
    setFormError("");
    setIntervalSeconds(null);
    setBlockAfter(null);
    setFailurePercent(null);
    setText("");
    setReplace(false);
  };
  return <>
    {heading(<>
      <span className={running ? "live online" : "live"}>{running ? "轮换中" : "未启用"}</span>
      <div className="toolbar pool-actions">
        <button className="btn btn-secondary" onClick={() => setDrawer("轮换设置")}><SlidersHorizontal size={15}/>轮换设置</button>
        <button className="btn btn-secondary" onClick={() => setDrawer("导入代理")}><FileUp size={15}/>导入</button>
        <button className="btn btn-secondary" disabled={busy || !data || (!running && !data.total)} onClick={() => action(() => api.put(endpoint, {enabled:!running}), running ? "已关闭代理池" : "已启用代理池")}>
          {running ? <Pause size={15}/> : <Play size={15}/>}{running ? "关闭" : "启用"}
        </button>
        <button className="btn btn-primary" disabled={busy || !running} onClick={() => action(() => api.post(endpoint+"/rotate"), "已安排轮换")}><RefreshCw size={15}/>立即轮换</button>
      </div>
    </>,"Vertex 代理池")}
    {error && <div role="alert" className="notice notice-error">{error}</div>}
    {notice && <div role="status" className="notice">{notice}</div>}
    {drawer && <Drawer title={drawer} onClose={closeDrawer}>
      {formError && <div role="alert" className="notice notice-error">{formError}</div>}
      {drawer === "轮换设置" ? <form className="proxy-pool-interval" onSubmit={async event => {
        event.preventDefault();
        const settings = {};
        if (interval !== null) settings.interval_seconds = Number(interval);
        if (blockAfter !== null) settings.block_after_requests = Number(blockAfter);
        if (failurePercent !== null) settings.block_failure_percent = Number(failurePercent);
        if (await action(() => api.put(endpoint, settings), "设置已保存")) {
          setIntervalSeconds(null);
          setBlockAfter(null);
          setFailurePercent(null);
          setDrawer("");
        }
      }}>
        <label htmlFor="proxy-rotation-interval">轮换间隔</label>
        <input id="proxy-rotation-interval" type="number" className="input" min={10} max={86400} step={1} required value={interval ?? data?.interval_seconds ?? 180} onChange={event => setIntervalSeconds(event.target.value)} />
        <span>秒</span>
        <label htmlFor="proxy-block-after">本轮跳过门槛</label>
        <input id="proxy-block-after" type="number" className="input" min={1} max={1000000} step={1} required value={blockAfter ?? data?.block_after_requests ?? 100} onChange={event => setBlockAfter(event.target.value)} />
        <span>次</span>
        <label htmlFor="proxy-failure-percent">失败率上限</label>
        <input id="proxy-failure-percent" type="number" className="input" min={0} max={100} step={0.1} required value={failurePercent ?? data?.block_failure_percent ?? 75} onChange={event => setFailurePercent(event.target.value)} />
        <span>%</span>
        <button className="btn btn-primary" disabled={busy || !data || (interval === null && blockAfter === null && failurePercent === null)}>保存</button>
      </form> : <form onSubmit={importList}>
          <textarea className="input proxy-pool-input" aria-label="代理清单" value={text} onChange={event => setText(event.target.value)} spellCheck={false} autoComplete="off" maxLength={4000000} placeholder={"host:port:username:password\nhttp://username:password@host:port\nsocks5://username:password@host:port"} />
          <div className="choice-options" aria-label="导入方式">
            <button type="button" aria-pressed={!replace} onClick={() => setReplace(false)}>追加并去重</button>
            <button type="button" aria-pressed={replace} onClick={() => setReplace(true)}>替换整个列表</button>
          </div>
          <div className="flex flex-wrap gap-2">
            <input type="file" accept=".txt,text/plain" className="hidden" ref={fileInput} aria-label="选择代理文件" onChange={async event => {
              const file = event.target.files?.[0];
              if (file) {
                if (file.size > 4000000) setFormError("文件过大，请控制在 4 MB 内。");
                else { try { setText(await file.text()); } catch { setFormError("无法读取文件。"); } }
              }
              event.target.value = "";
            }} />
            <button type="button" className="btn btn-secondary" onClick={() => fileInput.current.click()}><FileUp size={16} />选择 TXT</button>
            <button className="btn btn-primary" disabled={busy || !text.trim()}>{busy ? "保存中…" : replace ? "替换列表" : "导入列表"}</button>
          </div>
        </form>}
    </Drawer>}
    <div className="proxy-pool-page">
      <section className="proxy-pool-summary">
        <div className="active-proxy">
          <div>当前代理<strong>{data?.current_index ? "#" + data.current_index : "—"}</strong></div>
          <div>下次切换<strong>{!running ? "—" : seconds ? countdown : "检查中"}</strong></div>
          <div className="rotation-status">
            <span>{position || "—"} / {data?.total || 0}</span><span>已遍历 {data?.rounds || 0} 轮 · 切换 {data?.rotations || 0} 次</span>
            <div className="proxy-pool-track"><span style={{width:progress+"%"}}/></div>
            <span>连通 {data?.counts.healthy || 0} · 异常 {data?.counts.failed || 0} · 跳过 {data?.counts.skipped || 0}</span>
            {data?.checking && <span>检查 #{data.checking}</span>}
          </div>
        </div>
        {running && current && <div className="proxy-comparison">
          <div><span>统计范围</span><span>请求数</span><span>429 次数</span><span>连接失败</span><span>失败率</span></div>
          {[
            ["本轮", visitAttempts, Math.max(0, visitFailures-visitConnections), visitConnections],
            ["累计", current.attempts, current.throttled, current.connection_errors],
          ].map(([label, attempts, throttled, errors]) => <div key={label}>
            <strong>{label}</strong><span>{attempts.toLocaleString()}</span><span>{throttled.toLocaleString()}</span>
            <span title={label === "本轮" ? "本轮第 6 次连接失败时触发切换" : undefined}>{errors.toLocaleString()}</span>
            <strong>{rate(throttled+errors,attempts)}</strong>
            <div className="failure-track" aria-hidden="true">
              <i style={{flexGrow:throttled}}/><i style={{flexGrow:errors}}/>
              <i style={{flexGrow:Math.max(0,attempts-throttled-errors)}}/>
            </div>
          </div>)}
        </div>}
      </section>
      {running && data?.last_error && <div className="proxy-pool-warning">{data.last_error}</div>}
      <section className="proxy-pool-list">
        <div className="section-bar"><h2 className="section-title">代理队列 <small>{data?.total || 0} 条</small></h2>
          {running && data?.current_index && <button className="quiet-link" onClick={() => {
            const target = data.current_page || 1;
            if (page === target) document.getElementById("proxy-current")?.scrollIntoView({block: "center"});
            else { locate.current = true; setPage(target); }
          }}><LocateFixed size={15}/>定位当前 #{data.current_index}</button>}
          {data && pages > 1 && <div className="key-pages"><span>每页 50 条</span><button disabled={page <= 1} onClick={() => setPage(page - 1)}>上一页</button><form key={page} onSubmit={e => {
            e.preventDefault();
            setPage(Number(e.currentTarget.elements.page.value));
          }}><input name="page" aria-label="跳到代理页" type="number" className="input" required min={1} max={pages} defaultValue={page}/> / {pages}</form><button disabled={page >= pages} onClick={() => setPage(page + 1)}>下一页</button></div>}
        </div>
        {!data ? <div className="empty-state"><Loader2 className="animate-spin" size={22} />正在加载…</div> : !data.items.length ? <div className="empty-state">暂无代理</div> : <>
          <div className="proxy-pool-table-wrap"><table className="proxy-pool-table"><thead><tr>
            <th>编号 / 地址</th><th>连接 / 探测</th><th>累计请求数</th><th title="2xx 与 400 计为成功">尝试成功率</th><th title="429 与连接失败占累计上游尝试次数的比例">累计失败率</th>
            <th title="最后使用此代理的请求中，最终成功的比例">最终成功率</th>
          </tr></thead><tbody>
            {data.items.map(item => <tr key={item.id} id={running && item.id === data.current_index ? "proxy-current" : undefined} className={running && item.id === data.current_index ? "is-current" : ""}>
              <td><span className="proxy-pool-number">#{item.id}</span>{item.id === data.current_index && running && <span className="proxy-pool-active">当前</span>}<code>{item.address}</code></td>
              <td><span className={`proxy-pool-health ${item.status}`}>{data.checking === item.id ? "检查中" : names[item.status]}</span><small>{item.error || latency(item.latency_ms)}</small></td>
              <td data-label="累计请求数">{item.stats?.attempts?.toLocaleString() ?? "—"}
                {item.stats?.connection_errors > 0 && <small>连接失败 {item.stats.connection_errors}</small>}
              </td>
              <td data-label="尝试成功率">{rate(item.stats?.successes, item.stats?.attempts)}</td>
              <td data-label="累计失败率" className={item.stats?.throttled + item.stats?.connection_errors ? "text-amber-400" : ""}>{rate((item.stats?.throttled || 0) + (item.stats?.connection_errors || 0), item.stats?.attempts)}
                {running && item.id === data.current_index && <small>本轮 {rate(visitFailures, visitAttempts)}</small>}
              </td>
              <td data-label="最终成功率">{rate(item.stats?.final_successes, item.stats?.final_requests)}</td>
            </tr>)}
          </tbody></table></div>
        </>}
      </section>
    </div>
  </>;
}
