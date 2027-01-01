import { useState, useSyncExternalStore } from "react";
import { ArrowDown, ArrowUp, ArrowUpDown, ChevronRight, Download, Filter, RefreshCw, X } from "lucide-react";
import Drawer from "../components/Drawer";
import { downloadBlob } from "../api";
import AccountLoad, { number, percent, useLive } from "../components/AccountLoad";

const mobile = window.matchMedia("(max-width: 760px)");
const watchWidth = notify => {
  mobile.addEventListener("change", notify);
  return () => mobile.removeEventListener("change", notify);
};
const formatTime = new Intl.DateTimeFormat("zh-CN", {hour:"2-digit", minute:"2-digit", hour12:false});
const clock = timestamp => formatTime.format(timestamp * 1000);
const fields = ["requests", "succeeded", "final_429", "attempts", "throttled", "quota", "exhausted", "recovered"];
const blank = () => Object.fromEntries(fields.map(key => [key, 0]));
function add(total, row) {
  for (const field of fields) total[field] += row[field];
}
const columns = [
  ["requests", "请求数"], ["success", "成功率"], ["final_429", "最终 429"],
  ["attempts", "上游尝试"], ["rate", "上游 429 率"], ["recovered", "重试挽回"],
];
const outcomes = [
  ["seen", "有记录的 Key"], ["ok", "有 2xx"], ["limited", "有 429"],
  ["mixed", "两者都有"], ["only429", "429 无 2xx"], ["denied", "401 / 403"],
];
const modes = {
  results: {
    label: "请求结果", total: "请求总数", count: b => b.requests,
    series: [
      ["成功", b => b.succeeded, "var(--chart)"],
      ["最终 429", b => b.final_429, "var(--warn)"],
      ["其他失败", b => b.requests - b.succeeded - b.final_429, "var(--lost)"],
    ],
  },
  upstream: {
    label: "上游 429", total: "上游 429 总数", count: b => b.throttled,
    series: [
      ["资源耗尽", b => b.exhausted, "var(--warn)"],
      ["超出配额", b => b.quota, "var(--lost)"],
      ["其他 429", b => b.throttled - b.quota - b.exhausted, "var(--other)"],
    ],
  },
};

function Summary({total, mode, range, reset}) {
  const count = mode.count(total);
  return <div className="result-summary">
    <div className="result-volume">
      {range ? <button className="bar-range" onClick={reset} aria-label="返回整个时段">{range}<X size={13}/></button> :
        <span>{mode.total}</span>}
      <strong>{number(count)}</strong>
    </div>
    {mode.series.map(([label, value, color]) => <div key={label}
      title={label === "成功" ? "2xx 与 400 计为成功" : undefined}>
      <span><i style={{background:color}}/>{label}</span>
      <strong>{percent(value(total), count)}</strong>
      <small>{number(value(total))} 次</small>
    </div>)}
  </div>;
}

function Bars({buckets, mode, share, compact, focus, setFocus, ticks}) {
  const peak = Math.max(1, ...buckets.map(mode.count));
  const unit = 10 ** Math.max(0, Math.floor(Math.log10(peak / 4)));
  const top = share ? 100 : Math.ceil(peak / 4 / unit) * 4 * unit;
  const point = buckets[focus];
  const selected = point && mode.count(point);
  const pos = i => (i + .5) * 100 / buckets.length + "%";
  const describe = b => [
    b.range, mode.total + number(mode.count(b)), ...mode.series.map(([label, value]) =>
      label + number(value(b)) + " 次 " + percent(value(b),mode.count(b)))
  ].join("，");
  return <div className="histogram" role="group" aria-label={mode.label + (share ? "占比" : "次数")}>
    {[0,1,2,3,4].map(i => <div key={i} className="gridline" style={{bottom:i*25+"%"}}>
      <span>{number(top*i/4)}{share ? "%" : ""}</span>
    </div>)}
    <div className="bars" onPointerLeave={e => { if (e.pointerType === "mouse") setFocus(null); }}
      onPointerCancel={() => setFocus(null)}
      onPointerMove={e => {
        if (e.pointerType !== "touch") return;
        const {left,width} = e.currentTarget.getBoundingClientRect();
        const index = Math.floor((e.clientX-left)*buckets.length/width);
        e.currentTarget.children[index]?.focus({preventScroll:true});
      }}>
      {buckets.map((b,i) => {
        const count = mode.count(b);
        return <button key={i} aria-label={describe(b)} data-active={focus === i || undefined}
          tabIndex={i === (focus ?? 0) ? 0 : -1}
          onFocus={() => setFocus(i)} onBlur={() => setFocus(null)}
          onPointerEnter={e => { if (e.pointerType === "mouse") setFocus(i); }}
          onPointerDown={e => e.currentTarget.focus({preventScroll:true})}
          onKeyDown={event => {
            if (event.key === "ArrowLeft") event.currentTarget.previousElementSibling?.focus();
            if (event.key === "ArrowRight") event.currentTarget.nextElementSibling?.focus();
            if (event.key === "Escape") event.currentTarget.blur();
          }}>
          {count > 0 && <span className="stack" style={{height:share ? "100%" : count*100/top+"%", "--delay":i*4+"ms"}}>
            {mode.series.map(([label,value,color]) => value(b) > 0 &&
              <i key={label} style={{flexGrow:value(b),background:color}}/>)}
          </span>}
        </button>;
      })}
    </div>
    {point && !compact && <div className="bar-tip" style={{"--at":pos(focus), "--offset":focus < buckets.length/2 ? "28px" : "-248px"}} role="tooltip">
      <div><b>{point.range}</b><strong>{number(selected)} 次</strong></div>
      {mode.series.map(([label,value,color]) => <div key={label}>
        <span><i style={{background:color}}/>{label}</span>
        <b>{number(value(point))}</b><em>{percent(value(point),selected)}</em>
      </div>)}
    </div>}
    <div className="time-labels">
      {ticks.map((label,i) => <span key={i} style={{left:i*100/(ticks.length-1)+"%"}}>{label}</span>)}
    </div>
  </div>;
}

function Trend({buckets, start, step, total, compact, upstream, setUpstream, share, setShare}) {
  const [focus, setFocus] = useState(null);
  const mode = upstream ? modes.upstream : modes.results;
  const point = compact && buckets[focus];
  const summary = point || total;
  const divisions = compact ? 3 : buckets.length === 15 ? 5 : 6;
  const ticks = Array.from({length:divisions + 1}, (_,i) =>
    clock(start + (i*step*buckets.length/divisions - (i === divisions ? 1 : 0))*60));
  return <section className="traffic">
    <Summary total={summary} mode={mode} range={point?.range} reset={() => setFocus(null)}/>
    <div className="chart-body">
      <div className="chart-tools">
        <div className="chart-tabs" role="group" aria-label="统计对象">
          {[modes.results,modes.upstream].map((m,i) =>
            <button key={m.label} aria-pressed={mode === m} onClick={() => setUpstream(!!i)}>{m.label}</button>)}
        </div>
        <span className="axis-note">每 {step >= 60 ? step/60 + " 小时" : step + " 分钟"}</span>
        <div className="segmented" role="group" aria-label="柱状图显示方式">
          <button aria-pressed={share} onClick={() => setShare(true)}>占比</button>
          <button aria-pressed={!share} onClick={() => setShare(false)}>次数</button>
        </div>
      </div>
      {mode.count(total) ? <Bars key={mode.label} buckets={buckets} ticks={ticks} compact={compact} mode={mode}
        focus={focus} setFocus={setFocus} share={share}/> :
        <div className="empty-state">这段时间没有收到上游 429</div>}
      <div className="attempt-line">
        <span>上游尝试 <b>{number(summary.attempts)}</b></span>
        <span>上游 429 率 <b>{percent(summary.throttled,summary.attempts)}</b></span>
        <span>重试挽回 <b>{number(summary.recovered)}</b></span>
      </div>
    </div>
  </section>;
}

export default function Overview({heading}) {
  const [minutes, setMinutes] = useState(60);
  const [upstream, setUpstream] = useState(false);
  const [share, setShare] = useState(true);
  const [selected, select] = useState("");
  const [showKeys, setShowKeys] = useState(false);
  const [sort, setSort] = useState({key: "requests", dir: -1});
  const compact = useSyncExternalStore(watchWidth, () => mobile.matches);
  const {data, error, refresh, refreshing} = useLive("/vertex/usage?minutes=" + minutes, 10000);
  const models = new Map();
  const total = blank();
  const step = data?.minutes === 1440 ? (compact ? 120 : 60)
    : data?.minutes === 60 ? (compact ? 5 : 2) : 1;
  const buckets = Array.from({length: data ? data.minutes / step : 0}, (_,i) => {
    const start = data.start + i*step*60;
    return { ...blank(), range:step === 1 ? clock(start) : clock(start) + " – " + clock(start+(step-1)*60) };
  });
  for (const row of data?.rows || []) {
    if (!models.has(row.model)) models.set(row.model, {model: row.model, ...blank()});
    add(models.get(row.model), row);
    if (!selected || selected === row.model) {
      add(total, row);
      add(buckets[Math.floor(row.bucket * data.step / step)], row);
    }
  }
  const list = Array.from(models.values(), row => ({
    ...row, success: row.requests ? row.succeeded / row.requests : -1, rate: row.attempts ? row.throttled / row.attempts : -1,
  }));
  const header = showKeys ? outcomes : columns;
  const rows = (showKeys ? (data?.outcomes || []).map(row => ({...row, only429:row.limited - row.mixed})) : list)
    .sort((a,b) => sort.dir * (a[sort.key] - b[sort.key]));
  const exportRows = () => {
    const fieldsToExport = showKeys ? outcomes.map(([key]) => key) : fields;
    const titles = showKeys ? outcomes.map(([,label]) => label) :
      ["请求数", "成功", "最终429", "尝试数", "上游429", "超出配额", "资源耗尽", "重试挽回"];
    const lines = [["模型", "开始时间", "统计时间", ...titles],
      ...rows.map(row => [row.model, new Date(data.start*1000).toISOString(), new Date(data.time*1000).toISOString(), ...fieldsToExport.map(k => row[k])])];
    downloadBlob("\uFEFF" + lines.map(line => line.join(",")).join("\r\n"), "vertex-" + data.time + ".csv");
  };
  const choices = <div className="range-controls">
    <div className="segmented" aria-label="统计时间" role="group">
      {[[15,"15 分钟"], [60,"1 小时"], [1440,"24 小时"]].map(([value,label]) =>
        <button key={value} aria-pressed={minutes === value} onClick={() => setMinutes(value)}>{label}</button>)}
    </div>
    <button className="icon-button framed" title="刷新统计" aria-label="刷新统计" onClick={refresh} disabled={refreshing}><RefreshCw size={15} className={refreshing ? "animate-spin" : ""}/></button>
  </div>;
  return <>
    {heading(<>
      {selected ? <button className="selection" onClick={() => select("")}>{selected}<X size={13}/></button> :
        data && <span className="updated">{clock(data.time)} 更新</span>}
      {choices}
    </>, "Vertex 概览")}
    <div className="dashboard" aria-busy={refreshing}>
      {error ? <div role="alert" className="notice notice-error">统计读取失败 · {error}</div> :
        !data ? <div className="empty-state">正在读取统计…</div> :
        !total.requests ? <div className="empty-state">该时段暂无已结束的 Vertex 请求{selected && <button className="quiet-link" onClick={() => select("")}>查看全部模型</button>}</div> :
          <Trend key={selected + step} compact={compact} buckets={buckets} start={data.start} step={step} total={total}
            upstream={upstream} setUpstream={setUpstream} share={share} setShare={setShare}/>}
      {!!(list.length || data?.outcomes?.length) && <section className="model-stats">
        <div className="section-bar">
          <div className="tabs" role="group" aria-label="Vertex 统计明细">
            {["模型表现","密钥响应"].map((label,i) => <button key={label} aria-pressed={showKeys === !!i}
              onClick={() => { setShowKeys(!!i); setSort({key:i ? "seen" : "requests", dir:-1}); }}>{label}</button>)}
          </div>
          <button className="btn btn-secondary" disabled={!rows.length || refreshing} onClick={exportRows}><Download size={14}/>导出 CSV</button>
        </div>
        {!rows.length ? <div className="empty-state">暂无记录</div> :
        <div className="table-scroll">
          <table>
            <thead><tr><th>Vertex 模型</th>{header.map(([key, label]) =>
              <th key={key} aria-sort={sort.key === key ? sort.dir === -1 ? "descending" : "ascending" : "none"}>
                <button onClick={() => setSort({key, dir:key === sort.key ? -sort.dir : -1})}>
                  {label}{sort.key !== key ? <ArrowUpDown size={12}/> : sort.dir === -1 ? <ArrowDown size={12}/> : <ArrowUp size={12}/>}
                </button>
              </th>)}</tr></thead>
            <tbody>{rows.map(row => <tr key={row.model} className={selected === row.model ? "chosen" : ""}>
              <td><button className="model-name" aria-pressed={selected === row.model} title="筛选该模型的图表"
                onClick={() => {select(selected === row.model ? "" : row.model); window.scrollTo({top:0, behavior:matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth"});}}>
                {row.model}<Filter size={13} aria-hidden="true"/>
              </button></td>
              {header.map(([key, label]) => <td key={key} data-label={label}>
                {key === "success" ? <span className="success-rate">
                  <i>{modes.results.series.map(([label, value, color]) =>
                    <b key={label} style={{flexGrow:value(row),background:color}}/>)}</i>
                  <span>{percent(row.succeeded, row.requests)}</span>
                </span>
                  : key === "rate" ? percent(row.throttled, row.attempts) : number(row[key])}
              </td>)}
            </tr>)}</tbody>
          </table>
        </div>}
      </section>}
      <LiveLoad inline={data && !list.length}/>
    </div>
  </>;
}

function LiveLoad({inline}) {
  const load = useLive("/creds/concurrency", 2000);
  const [expanded, setExpanded] = useState(false);
  if (inline) return <AccountLoad {...load} overview/>;
  return <>
    <button className="load-link" onClick={() => setExpanded(true)} aria-expanded={expanded}>
      <span className="section-title">Antigravity</span>
      <span className={load.data ? "live online" : "live"}>{load.error ? "读取失败" : load.data ? "实时" : "读取中"}</span>
      <span>并发 <b>{number(load.data?.active)}</b></span>
      <span>排队 <b>{number(load.data?.queued)}</b></span>
      <ChevronRight size={16}/>
    </button>
    {expanded && <Drawer title="实时负载" onClose={() => setExpanded(false)}><AccountLoad {...load} overview/></Drawer>}
  </>;
}
