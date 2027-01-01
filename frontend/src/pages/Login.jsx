import { ArrowRight, Eye, EyeOff } from "lucide-react";
import { useState } from "react";
import api from "../api";

export default function Login({ onSuccess }) {
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setLoading(true);

    try {
      const res = await api.post("/auth/login", { password });
      localStorage.setItem("panelToken", res.data.token);
      onSuccess();
    } catch (err) {
      setError(err.response?.data?.detail || "登录失败");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="login-shell">
      <div className="login-identity">
        <div className="brand"><img src="./assets/favicon.svg" alt=""/>GCLI2API</div>
        <svg viewBox="0 0 560 400" fill="none" strokeWidth="1.35" aria-hidden="true">
          {Array.from({length:26},(_,i) => <g key={i} transform={`translate(${i*3.6} ${-i*2})`}>
            <path stroke="#438aee" d="M20 346 173 80h53L73 346Z" fill="#101722"/>
            <path stroke="#70d4ff" d="m110 346 135-235 27 47-108 188z" fill="#101722"/>
            <path stroke="#c4eaff" d="m201 346 90-157 90 157z" fill="#101722"/>
          </g>)}
        </svg>
      </div>
      <div className="login-card">
          <h1>登录控制台</h1>
          {error && (
            <div role="alert" className="notice notice-error mb-4">
              {error}
            </div>
          )}

          <form onSubmit={handleSubmit} className="space-y-4">
            <div>
              <label htmlFor="panel-password" className="config-label">
                面板密码
              </label>
              <div className="relative">
                <input
                  id="panel-password"
                  type={showPassword ? "text" : "password"}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  className="input !pr-12"
                  placeholder="输入密码"
                  autoComplete="current-password"
                  aria-label="控制面板密码"
                  required
                />
                <button
                  type="button"
                  aria-label={showPassword ? "隐藏密码" : "显示密码"}
                  onClick={() => setShowPassword(!showPassword)}
                  className="absolute right-3 top-1/2 -translate-y-1/2 text-gray-400 hover:text-gray-300"
                >
                  {showPassword ? <EyeOff size={20} /> : <Eye size={20} />}
                </button>
              </div>
            </div>

            <button
              type="submit"
              disabled={loading}
              className="w-full btn btn-primary py-3 flex items-center justify-center disabled:opacity-50"
            >
              {loading ? (
                <span className="animate-spin rounded-full h-5 w-5 border-b-2 border-white"></span>
              ) : (
                <>登录 <ArrowRight size={16}/></>
              )}
            </button>
          </form>
      </div>
    </div>
  );
}
