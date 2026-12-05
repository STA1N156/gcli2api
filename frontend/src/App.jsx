import { Suspense, lazy, useEffect, useState } from "react";
import {
  Activity,
  ArrowUpRight,
  HelpCircle,
  KeyRound,
  Loader2,
  LogOut,
  Menu,
  Network,
  Plus,
  Settings2,
  Sparkles,
  Terminal,
  Upload,
  X,
} from "lucide-react";
import api, { errorText } from "./api";

const Login = lazy(() => import("./pages/Login"));
const Credentials = lazy(() => import("./pages/Credentials"));
const OAuth = lazy(() => import("./pages/OAuth"));
const UploadPage = lazy(() => import("./pages/Upload"));
const Config = lazy(() => import("./pages/Config"));
const About = lazy(() => import("./pages/About"));
const RuntimeLogs = lazy(() => import("./pages/RuntimeLogs"));
const Vertex = lazy(() => import("./pages/Vertex"));
const VertexProxyPool = lazy(() => import("./pages/VertexProxyPool"));
const preview = import.meta.env.VITE_PANEL_PREVIEW === "1";
const tabs = [
  {
    id: "credentials",
    label: "凭证管理",
    icon: KeyRound,
    component: Credentials,
  },
  { id: "oauth", label: "授权登录", icon: Sparkles, component: OAuth },
  { id: "upload", label: "批量导入", icon: Upload, component: UploadPage },
  { id: "logs", label: "运行日志", icon: Terminal, component: RuntimeLogs },
  { id: "config", label: "配置管理", icon: Settings2, component: Config },
  { id: "about", label: "API 接入与版本", icon: HelpCircle, component: About },
];
const vertexTabs = [
  { id: "vertex", label: "Vertex Key 管理", icon: KeyRound, component: Vertex },
  { id: "proxy-pool", label: "代理池", icon: Network, component: VertexProxyPool },
  ...tabs.filter((tab) => ["logs", "config", "about"].includes(tab.id)),
];

function currentRoute() {
  const [workspace, page] = location.hash.slice(1).split("/");
  const vertex = workspace === "vertex";
  const available = vertex ? vertexTabs : tabs;
  return {
    workspace: vertex ? "vertex" : "antigravity",
    page: available.some(tab => tab.id === page) ? page : available[0].id,
  };
}

export default function App() {
  const [loggedIn, setLoggedIn] = useState(
    () => preview || !!localStorage.getItem("panelToken"),
  );
  const [route, setRoute] = useState(currentRoute);
  const { workspace, page: activeTab } = route;
  const [mobileNav, setMobileNav] = useState(false);
  const [version, setVersion] = useState(null);
  const [checking, setChecking] = useState(false);
  const isVertex = workspace === "vertex";
  const workspaceTabs = isVertex ? vertexTabs : tabs;
  const homeTab = isVertex ? "vertex" : "credentials";
  const current = workspaceTabs.find((tab) => tab.id === activeTab);
  const Page = current.component;
  useEffect(() => {
    api
      .get("/version/info")
      .then(({ data }) => setVersion(data))
      .catch(() => {});
  }, []);
  useEffect(() => {
    const sync = () => {
      setRoute(currentRoute());
      setMobileNav(false);
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);
  useEffect(() => {
    document.title = loggedIn ? current.label + " · " + (isVertex ? "Vertex" : "Antigravity") + " · GCLI2API" : "登录 · GCLI2API";
  }, [current.label, isVertex, loggedIn]);
  const navigate = (id, target = workspace) => {
    location.hash = target + "/" + id;
    setMobileNav(false);
  };
  useEffect(() => {
    if (!mobileNav) return;
    const onKey = event => { if (event.key === "Escape") setMobileNav(false); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [mobileNav]);
  const checkUpdate = async () => {
    setChecking(true);
    try {
      setVersion(
        (await api.get("/version/info", { params: { check_update: true } }))
          .data,
      );
    } catch (error) {
      setVersion((previous) => ({
        ...previous,
        update_error: errorText(error),
      }));
    } finally {
      setChecking(false);
    }
  };
  const fallback = (
    <div className="empty-state">
      <Loader2 className="animate-spin" size={24} />
      <span>正在加载</span>
    </div>
  );
  if (!loggedIn)
    return (
      <Suspense fallback={fallback}>
        <Login onSuccess={() => setLoggedIn(true)} />
      </Suspense>
    );
  return (
    <div className="app-shell" data-workspace={workspace}>
      {mobileNav && (
        <button
          className="nav-backdrop"
          aria-label="关闭导航"
          onClick={() => setMobileNav(false)}
        />
      )}
      <aside className={`sidebar ${mobileNav ? "is-open" : ""}`}>
        <a
          className="brand"
          href="#"
          onClick={(e) => {
            e.preventDefault();
            navigate(homeTab);
          }}
        >
          <span className="brand-mark">
            <Sparkles size={23} strokeWidth={1.8} />
          </span>
          <span>GCLI2API</span>
        </a>
        <div className="workspace-picker" role="group" aria-label="切换工作空间">
          <button aria-pressed={!isVertex} onClick={() => navigate("credentials", "antigravity")}>Antigravity</button>
          <button aria-pressed={isVertex} onClick={() => navigate("vertex", "vertex")}>Vertex</button>
        </div>
        <nav aria-label="主导航">
          {workspaceTabs.map(({ id, label, icon: Icon }) => (
            <button
              key={id}
              aria-current={activeTab === id ? "page" : undefined}
              className={`nav-item ${activeTab === id ? "active" : ""} ${id === "logs" ? "nav-divider" : ""}`}
              onClick={() => navigate(id)}
            >
              <Icon size={18} strokeWidth={1.7} />
              <span>{label}</span>
            </button>
          ))}
        </nav>
        <div className="sidebar-bottom">
          <div className="version-line">
            <Activity size={15} />
            <span>Antigravity CLI</span>
            <span>{version?.antigravity_cli_version || "—"}</span>
          </div>
          <button
            className="nav-item"
            onClick={() => {
              localStorage.removeItem("panelToken");
              setLoggedIn(false);
            }}
          >
            <LogOut size={17} />
            <span>退出登录</span>
          </button>
        </div>
      </aside>
      <div className="main-shell">
        <header className="topbar">
          <div className="flex items-center gap-3">
            <button
              className="icon-button mobile-toggle"
              aria-label="打开导航"
              onClick={() => setMobileNav(!mobileNav)}
            >
              {mobileNav ? <X size={20} /> : <Menu size={20} />}
            </button>
            <span className="breadcrumb">
              {isVertex ? "Vertex" : "Antigravity"} <span>/</span> <strong>{current.label}</strong>
            </span>
          </div>
          <div className="flex items-center gap-3">
            {preview && (
              <span className="preview-badge">本地预览 · 示例数据</span>
            )}
            <a
              className="icon-button"
              title="上游仓库"
              aria-label="打开上游仓库"
              href="https://github.com/su-kaka/agy2api"
              target="_blank"
              rel="noreferrer"
            >
              <ArrowUpRight size={18} />
            </a>
            <button className="btn btn-secondary workspace-shortcut" onClick={() => navigate(isVertex ? "credentials" : "vertex", isVertex ? "antigravity" : "vertex")}>
              切换到 {isVertex ? "Antigravity" : "Vertex"}
            </button>
          </div>
        </header>
        <main className="main-content">
          <div className="page-heading">
            <div>
              <h1>{current.label}</h1>
            </div>
            {activeTab === "credentials" && (
              <button
                className="btn btn-primary"
                onClick={() => navigate("oauth")}
              >
                <Plus size={17} />
                添加凭证
              </button>
            )}
          </div>
          <Suspense fallback={fallback}>
            <Page
              version={version}
              onCheckUpdate={checkUpdate}
              checkingUpdate={checking}
            />
          </Suspense>
          <footer className="page-footer">
            <span>GCLI2API</span>
            <span>基于 AGY2API · {version?.version || "本地开发"}</span>
          </footer>
        </main>
        <nav className="mobile-bottom-nav" aria-label="快捷导航">
          {workspaceTabs
            .filter((tab) => [homeTab, "logs", "config"].includes(tab.id))
            .map(({ id, label, icon: Icon }) => (
              <button
                key={id}
                className={activeTab === id ? "active" : ""}
                aria-current={activeTab === id ? "page" : undefined}
                onClick={() => navigate(id)}
              >
                <Icon size={19} />
                <span>{label.replace("管理", "")}</span>
              </button>
            ))}
          <button
            aria-label="更多导航"
            aria-expanded={mobileNav}
            onClick={() => setMobileNav(!mobileNav)}
          >
            <Menu size={19} />
            <span>更多</span>
          </button>
        </nav>
      </div>
    </div>
  );
}
