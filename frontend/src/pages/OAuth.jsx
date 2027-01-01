import {
  ChevronDown,
  ExternalLink,
  Loader2,
  LogIn,
} from "lucide-react";
import { useState } from "react";
import CopyButton from "../components/CopyButton";
import Modal from "../components/Modal";
import api from "../api";

export default function OAuth() {
  const [loading, setLoading] = useState(false);
  const [fetching, setFetching] = useState(false);
  const [authUrl, setAuthUrl] = useState("");
  const [callbackUrl, setCallbackUrl] = useState("");
  const [showCallbackInput, setShowCallbackInput] = useState(false);
  const [credsContent, setCredsContent] = useState("");
  const [message, setMessage] = useState(null);

  const startAuth = async () => {
    setLoading(true);
    setMessage(null);
    setAuthUrl("");
    setCredsContent("");

    try {
      const res = await api.post("/auth/start", {});
      setAuthUrl(res.data.auth_url);
      setMessage({
        type: "info",
        text: "已生成认证链接，请在新窗口完成 Google 授权",
      });
    } catch (err) {
      setMessage({
        type: "error",
        text: err.response?.data?.detail || "获取认证链接失败",
      });
    } finally {
      setLoading(false);
    }
  };

  const fetchCredentials = async () => {
    setFetching(true);
    try {
      const res = await api.post("/auth/callback", {});
      setCredsContent(JSON.stringify(res.data.credentials, null, 2));
      setMessage({
        type: "success",
        text: `认证成功！凭证已保存：${res.data.email || "未知邮箱"}`,
      });
    } catch (err) {
      setMessage({
        type: "error",
        text: err.response?.data?.detail || "获取凭证失败，请确认已完成授权",
      });
    } finally {
      setFetching(false);
    }
  };

  const processCallbackUrl = async () => {
    if (!callbackUrl.trim()) {
      setMessage({ type: "error", text: "请粘贴完整的回调URL" });
      return;
    }
    setFetching(true);
    try {
      const res = await api.post("/auth/callback-url", {
        callback_url: callbackUrl.trim(),
      });
      setCredsContent(JSON.stringify(res.data.credentials, null, 2));
      setMessage({
        type: "success",
        text: `认证成功！凭证已保存：${res.data.email || "未知邮箱"}`,
      });
    } catch (err) {
      setMessage({
        type: "error",
        text: err.response?.data?.detail || "从回调URL获取凭证失败",
      });
    } finally {
      setFetching(false);
    }
  };

  const downloadCreds = () => {
    const blob = new Blob([credsContent], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "antigravity-credentials.json";
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="auth-page space-y-5">
      <div>
      <ol className="auth-progress">{["获取链接","Google 授权","保存凭证"].map((step,i) =>
        <li key={step} className={i <= (credsContent ? 2 : authUrl ? 1 : 0) ? "reached" : ""}><b>{i+1}</b>{step}</li>)}</ol>
      {!authUrl && <h2 className="auth-start-title">连接 Google 账号</h2>}
      {!authUrl && <p className="page-note mb-5">授权后自动读取项目 ID 和订阅等级。</p>}

      {/* 消息提示弹窗 */}
      {message && (
        <Modal
          type={message.type}
          title={
            message.type === "success"
              ? "操作成功"
              : message.type === "error"
                ? "操作失败"
                : "提示"
          }
          onClose={() => setMessage(null)}
        >
          <span className="whitespace-pre-wrap break-all">{message.text}</span>
        </Modal>
      )}

      {/* 获取认证链接按钮 */}
      <button
        onClick={startAuth}
        disabled={loading}
        className={authUrl ? "quiet-link mt-4" : "btn btn-primary"}
      >
        {loading ? (
          <Loader2 className="animate-spin" size={18} />
        ) : (
          <LogIn size={18} />
        )}
        {authUrl ? "重新获取链接" : "获取认证链接"}
      </button>

      </div>

      {authUrl && (
        <div className="auth-step space-y-4">
          <h3 className="font-semibold">认证链接</h3>
          <div className="bg-dark-800 border border-purple-500/30 rounded-lg p-4 flex items-center justify-between gap-3">
            <a
              href={authUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="text-purple-400 hover:text-purple-300 break-all text-sm flex items-center gap-1"
            >
              前往 Google 授权 <ExternalLink size={14} />
            </a>
            <CopyButton className="btn btn-secondary" label="复制授权链接" value={authUrl}>复制</CopyButton>
          </div>

          <p className="page-note">授权后返回这里获取凭证。回调页面无法打开时可粘贴完整地址。</p>

          {/* 快捷回调URL */}
          <div className="border border-dark-600 rounded-lg">
            <button
              onClick={() => setShowCallbackInput(!showCallbackInput)}
              className="w-full flex items-center justify-between px-4 py-3 text-sm text-gray-400 hover:text-gray-200"
            >
              <span>手动粘贴回调地址</span>
              <ChevronDown
                size={16}
                className={`transition-transform ${showCallbackInput ? "rotate-180" : ""}`}
              />
            </button>
            {showCallbackInput && (
              <div className="px-4 pb-4 space-y-3">
                <p className="text-xs text-gray-500">
                  适用场景：云服务器/VPS、Docker 容器、防火墙阻止回调端口等。
                  完成 Google 授权后，复制浏览器地址栏的完整 URL 粘贴到下方。
                </p>
                <textarea
                  value={callbackUrl}
                  onChange={(e) => setCallbackUrl(e.target.value)}
                  placeholder="http://localhost:11451/?state=xxx&code=xxx&scope=xxx..."
                  className="input"
                  rows={3}
                />
                <button
                  onClick={processCallbackUrl}
                  disabled={fetching}
                  className="btn btn-secondary text-sm flex items-center gap-2 disabled:opacity-50"
                >
                  {fetching && <Loader2 className="animate-spin" size={14} />}
                  从回调URL获取凭证
                </button>
              </div>
            )}
          </div>

          {/* 获取凭证按钮 */}
          <button
            onClick={fetchCredentials}
            disabled={fetching}
            className="btn btn-primary flex items-center gap-2 disabled:opacity-50"
          >
            {fetching && <Loader2 className="animate-spin" size={18} />}
            获取 Antigravity 凭证
          </button>
        </div>
      )}

      {/* 凭证内容 */}
      {credsContent && (
        <div className="auth-step space-y-4">
          <h3 className="font-semibold">凭证内容</h3>
          <pre className="bg-dark-800 border border-dark-600 rounded-lg p-4 text-xs text-gray-300 overflow-x-auto max-h-96 overflow-y-auto">
            {credsContent}
          </pre>
          <button onClick={downloadCreds} className="btn btn-secondary text-sm">
            下载凭证文件
          </button>
        </div>
      )}
    </div>
  );
}
