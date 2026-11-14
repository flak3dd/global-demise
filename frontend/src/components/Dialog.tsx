import { useEffect, useId, useRef, useState, type ReactNode } from "react";

interface DialogProps {
  open: boolean;
  onClose: () => void;
  title: string;
  tone?: "neutral" | "danger";
  children: ReactNode;
  footer: ReactNode;
}

/**
 * Native modal <dialog>: showModal() makes the rest of the page inert (focus trap),
 * Escape fires `cancel` → close, backdrop click closes.
 */
export function Dialog({ open, onClose, title, tone = "neutral", children, footer }: DialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();

  useEffect(() => {
    const d = ref.current;
    if (!d) return;
    if (open && !d.open) d.showModal();
    else if (!open && d.open) d.close();
  }, [open]);

  return (
    <dialog
      ref={ref}
      className={`dialog dialog-${tone}`}
      aria-labelledby={titleId}
      onClose={onClose}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      {open ? (
        <div className="dialog-inner">
          <h2 id={titleId} className="dialog-title">
            {title}
          </h2>
          <div className="dialog-body">{children}</div>
          <div className="dialog-foot">{footer}</div>
        </div>
      ) : null}
    </dialog>
  );
}

interface ConfirmProps {
  open: boolean;
  title: string;
  tone?: "neutral" | "danger";
  confirmLabel: string;
  busy?: boolean;
  /** If set, the operator must type this exact word to arm the confirm button. */
  requireText?: string;
  withReviewer?: boolean;
  withNote?: boolean;
  children: ReactNode;
  onCancel: () => void;
  onConfirm: (note: string, reviewer: string) => void;
}

export function ConfirmDialog({
  open,
  title,
  tone = "neutral",
  confirmLabel,
  busy = false,
  requireText,
  withReviewer = false,
  withNote = false,
  children,
  onCancel,
  onConfirm,
}: ConfirmProps) {
  const [typed, setTyped] = useState("");
  const [reviewer, setReviewer] = useState("operator");
  const [note, setNote] = useState("");
  const typedId = useId();
  const reviewerId = useId();
  const noteId = useId();

  useEffect(() => {
    if (open) {
      setTyped("");
      setReviewer("operator");
      setNote("");
    }
  }, [open]);

  const armed = (!requireText || typed.trim() === requireText) && (!withReviewer || reviewer.trim().length > 0);

  return (
    <Dialog
      open={open}
      onClose={onCancel}
      title={title}
      tone={tone}
      footer={
        <>
          <button type="button" className="btn btn-ghost" onClick={onCancel}>
            Cancel
          </button>
          <button
            type="submit"
            form={`${typedId}-form`}
            className={`btn ${tone === "danger" ? "btn-danger" : "btn-primary"}`}
            disabled={!armed || busy}
            aria-busy={busy || undefined}
          >
            {busy ? "Working…" : confirmLabel}
          </button>
        </>
      }
    >
      {children}
      <form
        id={`${typedId}-form`}
        className="dialog-form"
        onSubmit={(e) => {
          e.preventDefault();
          if (armed && !busy) onConfirm(note.trim(), reviewer.trim() || "operator");
        }}
      >
        {requireText ? (
          <label className="field" htmlFor={typedId}>
            <span className="field-label">
              Type <kbd>{requireText}</kbd> to arm action
            </span>
            <input
              id={typedId}
              className="input input-mono"
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
              autoComplete="off"
              spellCheck={false}
              aria-invalid={typed.length > 0 && typed.trim() !== requireText}
            />
          </label>
        ) : null}
        {withReviewer ? (
          <label className="field" htmlFor={reviewerId}>
            <span className="field-label">Reviewer ID (recorded to audit trail)</span>
            <input
              id={reviewerId}
              className="input input-mono"
              value={reviewer}
              maxLength={80}
              onChange={(e) => setReviewer(e.target.value)}
              placeholder="operator"
            />
          </label>
        ) : null}
        {withNote ? (
          <label className="field" htmlFor={noteId}>
            <span className="field-label">Audit note (written to the event log)</span>
            <input
              id={noteId}
              className="input"
              value={note}
              maxLength={500}
              onChange={(e) => setNote(e.target.value)}
              placeholder="e.g. reviewed CME margin & drawdown, resuming on 10-trade probation"
            />
          </label>
        ) : null}
      </form>
    </Dialog>
  );
}
