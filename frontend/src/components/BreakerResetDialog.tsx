import { api } from "../api/client";
import type { BreakerView } from "../api/types";
import { BREAKER_LABEL } from "../lib/domain";
import { fmtPct, fmtUsd } from "../lib/format";
import { useActions } from "../state/actions";
import { ConfirmDialog } from "./Dialog";

interface BreakerResetDialogProps {
  open: boolean;
  breaker: BreakerView | null;
  onClose: () => void;
}

/**
 * Shared guarded Circuit Breaker acknowledgment & reset modal.
 * Requires typing exact "RESET", records reviewer ID + audit note, and resumes on 10-trade probation.
 */
export function BreakerResetDialog({ open, breaker, onClose }: BreakerResetDialogProps) {
  const { run, busy } = useActions();

  return (
    <ConfirmDialog
      open={open}
      title="Acknowledge & reset portfolio circuit breaker"
      confirmLabel="Reset to probation (0.50×)"
      busy={busy.has("reset")}
      requireText="RESET"
      withReviewer
      withNote
      onCancel={onClose}
      onConfirm={async (note, reviewer) => {
        if (await run("reset", "Reset circuit breaker", () => api.resetBreaker(note, reviewer))) {
          onClose();
        }
      }}
    >
      <p>
        Resets the portfolio circuit breaker from{" "}
        <strong>{breaker ? BREAKER_LABEL[breaker.state] : "Halted/Locked"}</strong> to{" "}
        <strong>10-trade probation</strong> (<span className="mono">M_cb = 0.50×</span> risk scaling) and logs a
        permanent operator audit record.
      </p>
      {breaker ? (
        <div className="dialog-fact-grid mono">
          <span>
            20d DD: <strong>{fmtPct(breaker.dd_20d)}</strong> (halt {fmtPct(breaker.halt_dd_20d)})
          </span>
          <span>
            HWM DD: <strong>{fmtPct(breaker.dd_hwm)}</strong> (lock {fmtPct(breaker.lock_dd_hwm)})
          </span>
          <span>
            HWM Equity: <strong>{fmtUsd(breaker.hwm, 0)}</strong>
          </span>
        </div>
      ) : null}
    </ConfirmDialog>
  );
}

