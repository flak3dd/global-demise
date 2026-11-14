import { useState } from "react";
import { getToken } from "../api/client";
import { useActions } from "../state/actions";
import { Dialog } from "./Dialog";
import { IconClose, IconKey } from "./icons";

export function Toasts() {
  const { toasts, dismiss } = useActions();
  return (
    <div className="toasts" role="region" aria-label="Notifications">
      <ol aria-live="polite">
        {toasts.map((t) => (
          <li key={t.id} className={`toast toast-${t.tone}`} role={t.tone === "error" ? "alert" : "status"}>
            <div className="toast-text">
              <strong>{t.title}</strong>
              {t.detail ? <span>{t.detail}</span> : null}
            </div>
            <button type="button" className="icon-btn" onClick={() => dismiss(t.id)} aria-label="Dismiss notification">
              <IconClose />
            </button>
          </li>
        ))}
      </ol>
    </div>
  );
}

/** Inline 401 recovery: asks for MSA_API_TOKEN, stores it, reconnects the stream and retries. */
export function TokenPrompt() {
  const { auth, submitToken, cancelAuth } = useActions();
  const [value, setValue] = useState(getToken());
  return (
    <Dialog
      open={auth !== null}
      onClose={cancelAuth}
      title="Operator token required"
      footer={
        <>
          <button type="button" className="btn btn-ghost" onClick={cancelAuth}>
            Cancel
          </button>
          <button type="submit" form="token-form" className="btn btn-primary" disabled={!value.trim()}>
            <IconKey /> Save &amp; retry
          </button>
        </>
      }
    >
      <p>
        The backend rejected <strong>{auth?.label ?? "this action"}</strong> with <code>401</code>. Controls are
        protected by <code>MSA_API_TOKEN</code>. The token is stored only in this browser&rsquo;s local storage.
      </p>
      <form
        id="token-form"
        className="dialog-form"
        onSubmit={(e) => {
          e.preventDefault();
          if (value.trim()) submitToken(value);
        }}
      >
        <label className="field" htmlFor="token-input">
          <span className="field-label">API token</span>
          <input
            id="token-input"
            className="input input-mono"
            type="password"
            value={value}
            onChange={(e) => setValue(e.target.value)}
            autoComplete="off"
            spellCheck={false}
          />
        </label>
      </form>
    </Dialog>
  );
}
