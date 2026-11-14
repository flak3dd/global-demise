import { SHORT_COMMODITY_NAME } from "../lib/domain";
import type { ConsoleView } from "../state/store";
import { Panel, Skeleton } from "./Panel";
import { PhasePortrait } from "./PhasePortrait";
import { RegimeRibbon } from "./RegimeRibbon";

/** 2D (G̃, F̃) phase space + ring-buffer regime evolution for the selected commodity. */
export function RegimePathPanel({ view }: { view: ConsoleView }) {
  const c = view.snapshot?.commodities[view.selectedRoot];
  const friendlyName = SHORT_COMMODITY_NAME[view.selectedRoot] ?? view.selectedRoot;
  return (
    <Panel
      id="regime-path"
      title={`Sentiment Phase Space & History · ${friendlyName}`}
      scope="market"
      stale={view.conn !== "open"}
    >
      {c ? (
        <div className="rpath-body">
          <PhasePortrait commodity={c} bars={view.bars} version={view.barsVersion} />
          <RegimeRibbon bars={view.bars} version={view.barsVersion} />
        </div>
      ) : (
        <div className="panel-pad">
          <Skeleton lines={5} />
        </div>
      )}
    </Panel>
  );
}
