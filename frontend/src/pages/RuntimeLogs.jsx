import { useEffect, useRef, useState } from "react";
import { Download, Play, Square, Terminal, X } from "lucide-react";
import Choices from "../components/Choices";
import api, { downloadBlob, errorText } from "../api";
import { getBasePath } from "../basePath";

export default function RuntimeLogs() {
  const [lines, setLines] = useState([]);
  const [connected, setConnected] = useState(false);
  const [follow, setFollow] = useState(true);
  const output = useRef(null);
  useEffect(() => {
    if (follow && output.current) output.current.scrollTop = output.current.scrollHeight;
  }, [lines, follow]);
  const [message, setMessage] = useState("");
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("all");
  const [capture, setCapture] = useState({});
  const socket = useRef(null);
  useEffect(() => {
    api
      .get("/config/request-capture/status")
      .then(({ data }) => setCapture(data.status))
      .catch((err) => setMessage(errorText(err)));
    return () => {
      socket.current?.close();
    };
  }, []);
  useEffect(() => {
    if (!capture.active) return;
    const timer = setInterval(async () => {
      try {
        const {data} = await api.get("/config/request-capture/status");
        setCapture(data.status);
      } catch (err) { setMessage(errorText(err)); }
    }, 3000);
    return () => clearInterval(timer);
  }, [capture.active]);
  const connect = () => {
    if (socket.current && socket.current.readyState < 2) return;
    setMessage("");
    if (import.meta.env.VITE_PANEL_PREVIEW === "1") {
      setConnected(true);
      setLines([
        "19:30:00 [INFO] 本地预览日志，不连接线上服务。",
        "19:30:01 [INFO] SQLite 读取完成，耗时 2.4 ms",
        "19:30:02 [INFO] 首段响应收到，耗时 1.2 s",
      ]);
      return;
    }
    const url = new URL(`${getBasePath()}logs/stream`, window.location.origin);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    url.searchParams.set("token", localStorage.getItem("panelToken") || "");
    const ws = new WebSocket(url);
    socket.current = ws;
    ws.onopen = () => setConnected(true);
    ws.onmessage = (event) =>
      setLines((previous) => [...previous, event.data].slice(-500));
    ws.onerror = () => setMessage("日志连接失败，请检查服务日志是否已开启。");
    ws.onclose = () => setConnected(false);
  };
  const download = async (path, filename) => {
    try {
      downloadBlob(
        (await api.get(path, { responseType: "blob" })).data,
        filename,
      );
    } catch (err) {
      setMessage(errorText(err));
    }
  };
  const captureAction = async (action) => {
    try {
      setCapture(
        (
          await api.post(
            `/config/request-capture/${action}`,
            action === "start" ? { capture_type: "400", target_count: 3 } : {},
          )
        ).data.status,
      );
    } catch (err) {
      setMessage(errorText(err));
    }
  };
  const keyword = query.trim().toLowerCase();
  const shown = lines.filter(line =>
    (filter === "all" || (filter === "WARNING" ? /\bWARN(?:ING)?\b/i.test(line) : line.toUpperCase().includes(filter))) && line.toLowerCase().includes(keyword)
  );
  return (
    <div className="logs-page space-y-5">
      <div className="toolbar">
        <button
          className={`btn ${connected ? "btn-secondary" : "btn-primary"}`}
          onClick={() => {
            if (connected) {
              socket.current?.close();
              setConnected(false);
            } else connect();
          }}
        >
          {connected ? <Square size={14} /> : <Play size={14} />}
          {connected ? "断开日志流" : "连接日志流"}
        </button>
        <button
          className="btn btn-secondary"
          onClick={() => download("/logs/download", "an-runtime.log")}
        >
          <Download size={14} />
          下载日志
        </button>
        <button className="btn btn-secondary" onClick={() => setLines([])}>
          <X size={14} />
          清空视图
        </button>
        <input className="input log-search" type="search" aria-label="搜索日志" placeholder="搜索日志内容" value={query} onChange={event => setQuery(event.target.value)} />
        <Choices label="日志级别" value={filter} onChange={setFilter} options={[
          { value: "all", label: "全部" }, { value: "INFO", label: "信息" },
          { value: "WARNING", label: "警告" }, { value: "ERROR", label: "错误" },
        ]} />
      </div>
      {message && (
        <div role="alert" className="notice notice-error">
          {message}
        </div>
      )}
      <div className="console">
        <div className="flex items-center gap-2 border-b border-dark-700 px-4 py-3 text-xs text-gray-500">
          <Terminal size={14} />
          <span>运行日志</span>
          <label className="flex items-center gap-2"><input type="checkbox" checked={follow} onChange={e => setFollow(e.target.checked)}/>跟随最新</label>
          <span className="ml-auto">
            {connected ? "已连接" : "未连接"} · {shown.length} / {lines.length} 行
          </span>
        </div>
        <pre ref={output}>
          {shown.length ? shown.map((line, index) => <span key={index} className={/\bERROR\b/i.test(line) ? "error" : /\bWARN(?:ING)?\b/i.test(line) ? "warning" : ""}>{line}{"\n"}</span>) : lines.length ? "没有匹配的日志。" : connected ? "等待新日志…" : "连接日志流后在此查看。"}
        </pre>
      </div>
      <section className="capture-tools">
        <div className="flex items-center justify-between gap-4 flex-wrap">
          <div>
            <h2 className="section-title">请求体排查</h2>
            <p className="config-note mt-2">
              捕捉接下来的 3 个 HTTP 400 请求。
            </p>
          </div>
          <div className="toolbar">
            <button
              className="btn btn-secondary"
              onClick={() => captureAction(capture.active ? "stop" : "start")}
            >
              {capture.active ? "停止捕捉" : "开始捕捉"}
            </button>
            <button
              className="btn btn-secondary"
              onClick={() =>
                download(
                  "/config/request-capture/download",
                  "request-capture.zip",
                )
              }
            >
              <Download size={14} />
              下载
            </button>
          </div>
        </div>
        <p className="mt-3 text-xs text-gray-500">
          {capture.active ? "捕捉进行中" : "未运行"} · 已捕捉{" "}
          {capture.captured_count || 0} / {capture.target_count || 3}
        </p>
      </section>
    </div>
  );
}
