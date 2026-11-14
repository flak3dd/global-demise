import { useEffect, useSyncExternalStore } from "react";
import { consoleStore, type ConsoleView } from "./store";

/** Subscribes the component tree to the live console store and owns the stream lifetime. */
export function useConsoleStream(): ConsoleView {
  useEffect(() => consoleStore.start(), []);
  return useSyncExternalStore(consoleStore.subscribe, consoleStore.getView);
}
