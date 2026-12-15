import { useEffect, useState } from "react";
import { ArrowUpRight } from "lucide-react";
import api, { errorText } from "../api";

export function useLive(url, interval) {
  const [result, setResult] = useState({});
  const [revision, bump] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let timer;
    async function load() {
      if (!document.hidden) {
        try {
          const {data} = await api.get(url, {signal: controller.signal, timeout: 10000});
          if (!controller.signal.aborted) setResult({url, data});
        } catch (err) {
          if (!controller.signal.aborted) setResult({url, error: errorText(err)});
        }
      }
      if (!controller.signal.aborted) timer = setTimeout(load, interval);
    }
    load();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [url, interval, revision]);
  return { ...(result.url === url ? result : {}), refresh: () => bump(v => v + 1) };
}

export const number = value => value == null ? "—" : value.toLocaleString("zh-CN");
export const percent = (n, d) => d ? (100 * n / d).toFixed(1) + "%" : "—";

export default function AccountLoad({ data, error, overview }) {
  const queues = Object.entries(data?.queued_models || {}).sort((a, b) => b[1].queued - a[1].queued);
  const active = data && Object.values(data.accounts).filter(([count]) => count > 0);
  return <section className="card load-panel" aria-label="Antigravity 实时并发">
    <div className="load-title">
      <h2 className="section-title">Antigravity</h2>
      <span className={"live" + (data ? " online" : "")}>{error ? "读取失败" : data ? "实时负载" : "读取中"}</span>
    </div>
    <div className="load-values">
      {[
        ["并发请求", data?.active], ["排队请求", data?.queued],
        ["满载账号", active?.filter(([n]) => n >= data.limit).length], ["单号上限", data?.limit],
      ].map(([label, value]) => <div key={label}>
        <span>{label}</span><strong className={label === "排队请求" && value ? "tone-amber" : ""}>{number(value)}</strong>
      </div>)}
    </div>
    <a className="quiet-link" href={overview ? "#antigravity/credentials" : "#antigravity/config"}>
      {overview ? "账号管理" : "并发设置"} <ArrowUpRight size={15}/>
    </a>
    {queues.length > 0 && <div className="queue-list">
      {queues.map(([model, item]) => <span key={model} title={"最多可分配 " + item.max_candidates + " 个账号"}>
        {model} <b>排队 {number(item.queued)}</b>
      </span>)}
    </div>}
  </section>;
}
