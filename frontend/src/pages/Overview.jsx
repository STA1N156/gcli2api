import { useState } from "react";
import { ArrowDown, ArrowUp, Download, RefreshCw, X } from "lucide-react";
import { downloadBlob } from "../api";
import AccountLoad, { number, percent, useLive } from "../components/AccountLoad";

const clock = timestamp => new Date(timestamp * 1000).toLocaleTimeString("zh-CN", {
  hour: "2-digit", minute: "2-digit", hour12: false,
});
const fields = ["requests", "succeeded", "final_429", "attempts", "throttled", "quota", "exhausted", "recovered"];
const blank = () => Object.fromEntries(fields.map(key => [key, 0]));
function add(total, row) {
  for (const field of fields) total[field] += row[field];
}
const columns = [
  ["requests", "请求数"], ["success", "成功率"], ["final_429", "最终 429"],
  ["attempts", "上游尝试"], ["rate", "上游 429 率"], ["recovered", "重试挽回"],
];

function Chart({ buckets, start, step }) {
  const [focus, setFocus] = useState(null);
  const max = Math.max(...buckets.map(b => b.requests), 1);
  const unit = 10 ** Math.max(0, Math.floor(Math.log10(max / 4)));
  const top = Math.ceil(max / (4 * unit)) * 4 * unit;
  const time = index => clock(start + index * step * 60);
  const parts = b => [
    ["成功", b.succeeded, "var(--chart)"], ["最终 429", b.final_429, "var(--warn)"],
    ["其他失败", b.requests - b.succeeded - b.final_429, "var(--other)"],
  ];
  return <section className="card trend">
    <div className="trend-title">
      <h2 className="section-title">请求结果 <small>每 {step} 分钟</small></h2>
      <div className="legend">{parts(buckets[0]).map(([label, , color]) =>
        <span key={label}><i style={{background:color}}/>{label}</span>)}</div>
    </div>
    <div className="plot" onMouseLeave={() => setFocus(null)}>
      {[0, 1, 2, 3, 4].map(i => <div key={i} className="gridline" style={{bottom: i * 25 + "%"}}>
        <span>{number(top * i / 4)}</span>
      </div>)}
      {buckets.map((bucket, i) => (
        <button key={i} className="bar" type="button" onMouseEnter={() => setFocus(i)} onClick={() => setFocus(i)}
          onFocus={() => setFocus(i)} onBlur={() => setFocus(null)}
          aria-label={time(i) + " " + parts(bucket).map(([label, count]) => label + count).join("，")}>
          {parts(bucket).map(([label, count, color]) => <i key={label} style={{height: count / top * 100 + "%", background: color}}/>)}
          {focus === i && <span className={"tip" + (i >= buckets.length / 2 ? " left" : "")}>
            <strong>{time(i)} · {number(bucket.requests)} 次</strong>
            {parts(bucket).map(([label, count]) => <span key={label}>{label}<b>{number(count)}</b></span>)}
          </span>}
        </button>
      ))}
      <div className="time-labels">
        {[0, 1, 2, 3, 4].map(n => <span key={n}>{time(Math.round(n * (buckets.length - 1) / 4))}</span>)}
      </div>
    </div>
  </section>;
}

function Breakdown({ total }) {
  const {throttled, quota, exhausted, attempts} = total;
  const slices = [
    ["资源耗尽", exhausted, "var(--warn)"], ["明确超出配额", quota, "var(--red)"],
    ["其他 429", throttled - quota - exhausted, "var(--other)"],
  ];
  const pos = n => (throttled ? n * 100 / throttled : 0) + "%";
  return <section className="card breakdown">
    <h2 className="section-title">上游 429 分布</h2>
    <div className="usage-ring" style={{background: throttled ?
      "conic-gradient(var(--warn) " + pos(exhausted) + ", var(--red) 0 " + pos(exhausted + quota) + ", var(--other) 0)" : "var(--rule)"}}>
      <div><strong>{number(throttled)}</strong><small>共 {number(attempts)} 次尝试</small></div>
    </div>
    {slices.map(([label, count, color]) => <div key={label} className="slice">
      <i style={{background: color}}/>{label}<strong>{number(count)}</strong><span>{percent(count, throttled)}</span>
    </div>)}
  </section>;
}

export default function Overview() {
  const [minutes, setMinutes] = useState(60);
  const [selected, select] = useState("");
  const [showKeys, setShowKeys] = useState(false);
  const [sort, setSort] = useState({key: "requests", dir: -1});
  const {data, error, refresh} = useLive("/vertex/usage?minutes=" + minutes, 10000);
  const load = useLive("/creds/concurrency", 2000);
  const models = new Map();
  const total = blank();
  const buckets = Array.from({length: data ? minutes / data.step : 0}, blank);
  for (const row of data?.rows || []) {
    if (!models.has(row.model)) models.set(row.model, {model: row.model, ...blank()});
    add(models.get(row.model), row);
    if (!selected || selected === row.model) {
      add(total, row);
      add(buckets[row.bucket], row);
    }
  }
  const list = Array.from(models.values(), row => ({
    ...row, success: row.succeeded / row.requests, rate: row.attempts ? row.throttled / row.attempts : -1,
  })).sort((a, b) => sort.dir * (a[sort.key] - b[sort.key]));
  const exportRows = () => {
    const lines = [["模型", "开始时间", "统计时间", "请求数", "成功", "最终429", "尝试数", "上游429", "超出配额", "资源耗尽", "重试挽回"],
      ...list.map(row => [row.model, new Date(data.start*1000).toISOString(), new Date(data.time*1000).toISOString(), ...fields.map(k => row[k])])];
    downloadBlob("\uFEFF" + lines.map(line => line.join(",")).join("\r\n"), "vertex-" + data.time + ".csv");
  };
  return <div className="dashboard">
    <AccountLoad {...load} overview/>
    <div className="section-bar">
      <h2>Vertex 请求</h2>
      {selected && <button className="selection" onClick={() => select("")}>{selected}<X size={13}/></button>}
      <div className="range-controls">
        <span className="updated">{data && clock(data.time) + " 更新"}</span>
        <div className="choice-options" aria-label="统计时间" role="group">
          {[[15,"15 分钟"], [60,"1 小时"], [1440,"24 小时"]].map(([value,label]) =>
            <button key={value} aria-pressed={minutes === value} onClick={() => setMinutes(value)}>{label}</button>)}
        </div>
        <button className="icon-button" title="刷新统计" aria-label="刷新统计" onClick={refresh}><RefreshCw size={15}/></button>
      </div>
    </div>
    {error ? <div role="alert" className="notice notice-error">统计读取失败 · {error}</div> :
      !data ? <div className="empty-state">正在读取统计…</div> :
      !total.requests ? <div className="card empty-state">该时段暂无已结束的请求{selected && <button className="quiet-link" onClick={() => select("")}>查看全部模型</button>}</div> : <>
        <div className="metric-grid card">
          {[
            ["已结束请求", number(total.requests), "上游尝试 " + number(total.attempts) + " 次"],
            ["最终成功率", percent(total.succeeded, total.requests), "成功 " + number(total.succeeded) + " 次", "tone-good"],
            ["最终 429 率", percent(total.final_429, total.requests), "最终 429 共 " + number(total.final_429) + " 次", total.final_429 ? "tone-amber" : ""],
            ["上游 429 率", percent(total.throttled, total.attempts), "重试挽回 " + number(total.recovered) + " 次"],
          ].map(([label, value, note, color]) => <div key={label}><span>{label}</span><strong className={color}>{value}</strong><small>{note}</small></div>)}
        </div>
        <div className="charts">
          <Chart key={minutes} buckets={buckets} start={data.start} step={data.step}/>
          <Breakdown total={total}/>
        </div>
      </>}
    {!!data?.outcomes?.length && <section className="card model-stats">
      <div className="section-bar">
        <h2 className="section-title">密钥响应 <small>按模型统计</small></h2>
        <button className="quiet-link" aria-expanded={showKeys} onClick={() => setShowKeys(!showKeys)}>
          {showKeys ? "收起" : "查看明细"}
        </button>
      </div>
      {showKeys && <div className="table-scroll">
        <table>
          <thead><tr>{["模型", "有记录的 Key", "收到过 2xx", "收到过 429", "两者都收到", "有 429 无 2xx", "有 401 / 403"].map(label => <th key={label}>{label}</th>)}</tr></thead>
          <tbody>{data.outcomes.map(row => <tr key={row.model}>
            <td>{row.model}</td><td data-label="有记录">{number(row.seen)}</td><td data-label="有 2xx">{number(row.ok)}</td>
            <td data-label="有 429">{number(row.limited)}</td><td data-label="两者都有">{number(row.mixed)}</td>
            <td data-label="429 无 2xx">{number(row.limited - row.mixed)}</td><td data-label="401 / 403">{number(row.denied)}</td>
          </tr>)}</tbody>
        </table>
      </div>}
    </section>}
    {list.length > 0 && <section className="card model-stats">
      <div className="section-bar">
        <h2 className="section-title">各模型表现</h2>
        <button className="btn btn-secondary" onClick={exportRows}><Download size={14}/>导出 CSV</button>
      </div>
      <div className="table-scroll">
        <table>
          <thead><tr><th>模型</th>{columns.map(([key, label]) =>
            <th key={key} aria-sort={sort.key === key ? sort.dir === -1 ? "descending" : "ascending" : "none"}>
              <button onClick={() => setSort({key, dir: key === sort.key ? -sort.dir : -1})}>
                {label}{sort.key === key && (sort.dir === -1 ? <ArrowDown size={12}/> : <ArrowUp size={12}/>)}
              </button>
            </th>)}</tr></thead>
          <tbody>{list.map(row => <tr key={row.model} className={selected === row.model ? "chosen" : ""}>
            <td><button className="model-name" aria-pressed={selected === row.model} title="筛选该模型的图表"
              onClick={() => {
                select(selected === row.model ? "" : row.model);
                document.querySelector(".dashboard > .section-bar")?.scrollIntoView({block: "start"});
              }}>{row.model}</button></td>
            {columns.map(([key, label]) => <td key={key} data-label={label}>
              {key === "success" ? <span className="success-rate"><i><b style={{width: row.success*100 + "%"}}/></i>{percent(row.succeeded, row.requests)}</span>
                : key === "rate" ? percent(row.throttled, row.attempts) : number(row[key])}
            </td>)}
          </tr>)}</tbody>
        </table>
      </div>
    </section>}
  </div>;
}
