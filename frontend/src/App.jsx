import { lazy, startTransition, Suspense, useEffect, useState } from "react";
import {
  BookOpen, FileUp, LayoutDashboard, KeyRound, Loader2, LogIn, LogOut, Menu, Moon,
  Network, Plus, Settings2, Sun, Terminal, Users,
} from "lucide-react";
import Drawer from "./components/Drawer";
import api, { errorText } from "./api";

const Login = lazy(() => import("./pages/Login"));
const preview = import.meta.env.VITE_PANEL_PREVIEW === "1";
const pages = [
  ["overview", "运行概览", LayoutDashboard, lazy(() => import("./pages/Overview")), ""],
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
      startTransition(() => setCurrent(currentPage()));
      setMobileNav(false);
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", sync);
    return () => {
      window.removeEventListener("hashchange", sync);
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
  const navLink = (id, label) => {
    const {title, href, icon: Icon} = pages.find(page => page.id === id);
    const active = current.id === id || (id === "credentials" && current.group === "Antigravity" && !mobileNav);
    return <a key={id} href={href} title={title} aria-current={active ? "page" : undefined} className="nav-item"
      onClick={() => {setMobileNav(false); if (current.id === id) window.scrollTo(0,0);}}>
      <Icon size={20} strokeWidth={1.8}/><span>{label || title}</span>
    </a>;
  };
  const heading = (actions, title = current.title) => <header className="page-heading">
    <h1>{title}</h1>{preview && <span className="preview-badge">示例</span>}{actions}
  </header>;
  const logout = <button className="icon-button logout" aria-label="退出登录" title="退出登录" onClick={() => {
    localStorage.removeItem("panelToken");
    setLoggedIn(false);
    setMobileNav(false);
  }}><LogOut size={17}/><span>退出登录</span></button>;
  return <div className="app-shell">
    <div className="masthead">
      <div className="masthead-inner">
        <a href="#overview" className="brand" aria-label="GCLI2API 概览">
          <img src="./assets/favicon.svg" width="32" height="32" alt=""/><span>GCLI2API</span>
        </a>
        <nav className="desktop-nav" aria-label="主导航">
          {navLink("overview","概览")}{navLink("credentials","账号")}{navLink("vertex","密钥")}
          {navLink("proxy-pool")}{navLink("logs","日志")}{navLink("config","设置")}
        </nav>
        <div className="utilities">
          {navLink("about","接入")}
          <button className="icon-button" aria-label={dark ? "浅色模式" : "深色模式"} title={dark ? "浅色模式" : "深色模式"} onClick={() => {
            document.documentElement.classList.toggle("dark", !dark);
            localStorage.setItem("panelTheme", dark ? "light" : "dark");
            setDark(!dark);
          }}>{dark ? <Sun size={18}/> : <Moon size={17}/>}</button>
          {logout}
        </div>
      </div>
    </div>
    {mobileNav && <Drawer title="导航" onClose={() => setMobileNav(false)}>
      <nav className="menu-links" aria-label="全部页面">
        {pages.map(({id}) => navLink(id))}
        {logout}
      </nav>
    </Drawer>}
    <main className="main-content" key={current.id}>
      {current.id === "credentials" && heading(<div className="toolbar">
        <a className="btn btn-secondary" href="#antigravity/upload"><FileUp size={15}/>导入</a>
        <a className="btn btn-primary" href="#antigravity/oauth"><Plus size={16}/>添加账号</a>
      </div>, "Antigravity 账号")}
      {["about", "logs", "config", "upload", "oauth"].includes(current.id) && heading(
        current.group === "Antigravity" ? <a className="quiet-link" href="#antigravity/credentials">返回账号管理</a> : null)}
      <Suspense fallback={fallback}>
        <Page heading={heading} version={version} onCheckUpdate={checkUpdate} checkingUpdate={checking}/>
      </Suspense>
    </main>
    <nav className="mobile-bottom-nav" aria-label="快捷导航">
      {navLink("overview","概览")}{navLink("credentials","账号")}{navLink("vertex","密钥")}{navLink("proxy-pool","代理")}
      <button className="nav-item" aria-expanded={mobileNav} aria-current={current.group === "系统" ? "page" : undefined}
        onClick={() => setMobileNav(true)}><Menu size={19}/>更多</button>
    </nav>
  </div>;
}
