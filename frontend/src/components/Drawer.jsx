import { useEffect, useId, useRef } from "react";
import { X } from "lucide-react";

export default function Drawer({ title, onClose, children }) {
  const ref = useRef(null);
  const id = useId();
  useEffect(() => {
    const dialog = ref.current;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return <dialog className="drawer" ref={ref} aria-labelledby={id}
    onCancel={event => { event.preventDefault(); onClose(); }}
    onClick={event => { if (event.target === ref.current) onClose(); }}>
    <div className="drawer-body">
      <header><h2 id={id}>{title}</h2>
        <button className="icon-button" aria-label="关闭" onClick={onClose}><X size={20}/></button>
      </header>
      {children}
    </div>
  </dialog>;
}
