import { useEffect, useState } from "react";
import { Check, Copy, X } from "lucide-react";

export default function CopyButton({value, label, className = "icon-button", children}) {
  const [message, setMessage] = useState("");
  useEffect(() => {
    if (!message) return;
    const timer = setTimeout(() => setMessage(""), 1600);
    return () => clearTimeout(timer);
  }, [message]);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(value);
      setMessage("已复制");
    } catch {
      setMessage("复制失败，请手动复制");
    }
  };
  const Icon = !message ? Copy : message === "已复制" ? Check : X;
  return <button type="button" className={className + " copy-action"} aria-label={label} title={label} onClick={copy}>
    {children}<Icon size={15}/>
    {message && <span role="status">{message}</span>}
  </button>;
}
