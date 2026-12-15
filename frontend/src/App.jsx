import { lazy, Suspense, useEffect, useState } from "react";
import {
  BookOpen, FileUp, Gauge, KeyRound, Loader2, LogIn, LogOut, Menu, Moon,
  Network, Plus, Settings2, Sun, Terminal, Users, X,
} from "lucide-react";
import api, { errorText } from "./api";

const Login = lazy(() => import("./pages/Login"));
const preview = import.meta.env.VITE_PANEL_PREVIEW === "1";
const pages = [
  ["overview", "运行概览", Gauge, lazy(() => import("./pages/Overview")), ""],
  ["credentials", "账号管理", Users, lazy(() => import("./pages/Credentials")), "Antigravity"],
  ["oauth", "授权登录", LogIn, lazy(() => import("./pages/OAuth")), "Antigravity"],
  ["upload", "批量导入", FileUp, lazy(() => import("./pages/Upload")), "Antigravity"],
  ["vertex", "密钥与模型", KeyRound, lazy(() => import("./pages/Vertex")), "Vertex"],
  ["proxy-pool", "代理池", Network, lazy(() => import("./pages/VertexProxyPool")), "Vertex"],
  ["logs", "运行日志", Terminal, lazy(() => import("./pages/RuntimeLogs")), "系统"],
  ["config", "服务设置", Settings2, lazy(() => import("./pages/Config")), "系统"],
  ["about", "API 接入与版本", BookOpen, lazy(() => import("./pages/About")), "系统"],
].map(([id, title, icon, component, group]) => ({
  id, title, icon, component, group,
  href: id === "overview" ? "#overview" : "#" + (group === "Vertex" ? "vertex/" : "antigravity/") + id,
}));

function currentPage() {
  const [space, page] = location.hash.slice(1).split("/");
  return pages.find(item => item.id === (page || space)) || pages[0];
}

export default function App() {
  const [loggedIn, setLoggedIn] = useState(() => preview || !!localStorage.getItem("panelToken"));
  const [current, setCurrent] = useState(currentPage);
  const [mobileNav, setMobileNav] = useState(false);
  const [version, setVersion] = useState(null);
  const [checking, setChecking] = useState(false);
  const [dark, setDark] = useState(() => document.documentElement.classList.contains("dark"));
  const Page = current.component;
  useEffect(() => {
    if (loggedIn) api.get("/version/info").then(({data}) => setVersion(data)).catch(() => {});
  }, [loggedIn]);
  useEffect(() => {
    const sync = () => {
      setCurrent(currentPage());
      setMobileNav(false);
      window.scrollTo(0, 0);
    };
    const dismiss = event => { if (event.key === "Escape") setMobileNav(false); };
    window.addEventListener("hashchange", sync);
    window.addEventListener("keydown", dismiss);
    return () => {
      window.removeEventListener("hashchange", sync);
      window.removeEventListener("keydown", dismiss);
    };
  }, []);
  useEffect(() => {
    document.title = (loggedIn ? current.title : "登录") + " · GCLI2API";
  }, [current, loggedIn]);
  const checkUpdate = async () => {
    setChecking(true);
    try {
      setVersion((await api.get("/version/info", { params: { check_update: true } })).data);
    } catch (error) {
      setVersion(previous => ({ ...previous, update_error: errorText(error) }));
    } finally { setChecking(false); }
  };
  const fallback = <div className="empty-state"><Loader2 className="animate-spin" size={22}/>正在加载</div>;
  if (!loggedIn) return <Suspense fallback={fallback}><Login onSuccess={() => setLoggedIn(true)}/></Suspense>;
  const navLink = ({id, title, href, icon: Icon}, short) => (
    <a key={id} href={href} aria-current={current.id === id ? "page" : undefined}
      className="nav-item" onClick={() => setMobileNav(false)}>
      <Icon size={18} strokeWidth={1.8}/>{short || title}
    </a>
  );
  return <div className="app-shell">
    {mobileNav && <button className="nav-backdrop" aria-label="关闭导航" onClick={() => setMobileNav(false)}/>}
    <aside className={"sidebar" + (mobileNav ? " is-open" : "")}>
      <a href="#overview" className="brand" onClick={() => setMobileNav(false)}>
        <img src="./assets/favicon.svg" width="32" height="32" alt=""/>GCLI2API
      </a>
      <nav aria-label="主导航">
        {["", "Antigravity", "Vertex", "系统"].map(group =>
          <div className="nav-section" key={group}>
            {group && <h2>{group}</h2>}
            {pages.filter(page => page.group === group).map(page => navLink(page))}
          </div>
        )}
      </nav>
      <div className="sidebar-bottom">
        <a href="#antigravity/about" className="version-line">AGY CLI <span>{version?.antigravity_cli_version || "—"}</span></a>
        <button className="nav-item" onClick={() => {
          localStorage.removeItem("panelToken");
          setLoggedIn(false);
          setMobileNav(false);
        }}><LogOut size={17}/>退出登录</button>
      </div>
    </aside>
    <main className="main-content">
      <header className="page-heading">
        <button className="icon-button mobile-toggle" aria-label="打开导航" aria-expanded={mobileNav} onClick={() => setMobileNav(!mobileNav)}>
          {mobileNav ? <X size={20}/> : <Menu size={20}/>}
        </button>
        <h1>{current.title}</h1>
        {preview && <span className="preview-badge">示例数据</span>}
        <div className="ml-auto flex items-center gap-3">
          <button className="icon-button" aria-label={dark ? "浅色模式" : "深色模式"} title={dark ? "浅色模式" : "深色模式"}
            onClick={() => {
              document.documentElement.classList.toggle("dark", !dark);
              localStorage.setItem("panelTheme", dark ? "light" : "dark");
              setDark(!dark);
            }}>{dark ? <Sun size={18}/> : <Moon size={18}/>}</button>
          {current.id === "credentials" && <a className="btn btn-primary" href="#antigravity/oauth"><Plus size={16}/>添加账号</a>}
        </div>
      </header>
      <Suspense fallback={fallback}>
        <Page version={version} onCheckUpdate={checkUpdate} checkingUpdate={checking}/>
      </Suspense>
    </main>
    <nav className="mobile-bottom-nav" aria-label="快捷导航">
      {Object.entries({ overview: "概览", credentials: "账号", vertex: "Vertex", config: "设置" }).map(
        ([id, name]) => navLink(pages.find(page => page.id === id), name))}
      <button className="nav-item" aria-expanded={mobileNav} onClick={() => setMobileNav(!mobileNav)}><Menu size={19}/>更多</button>
    </nav>
  </div>;
}
