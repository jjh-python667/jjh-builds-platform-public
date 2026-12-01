import {
  createContext,
  useCallback,
  useMemo,
  useContext,
  useEffect,
  useSyncExternalStore,
} from "react";
import type { ReactNode } from "react";
import type { GnomonEngineBundle } from "../../contracts/gnomon";
import { createGnomonEngineBundle } from "../../engines";

const Context = createContext<GnomonEngineBundle | null>(null);
export function useEngines() {
  const engines = useContext(Context);
  if (!engines) throw new Error("EngineProvider is required");
  return engines;
}
export function useSnapshot() {
  const { store } = useEngines();
  return useSyncExternalStore(
    useCallback((listener: () => void) => store.subscribe(listener), [store]),
    useCallback(() => store.getState(), [store]),
  );
}
export function EngineProvider({
  engines: supplied,
  court = false,
  children,
}: {
  engines?: GnomonEngineBundle;
  court?: boolean;
  children: ReactNode;
}) {
  const engines = useMemo(() => supplied ?? createGnomonEngineBundle(), [supplied]);
  useEffect(() => {
    if (court && !supplied) {
      engines.store.__injectCourtScenario("empty_alabaster");
      Object.assign(window, { gnomonCourt: engines.store, gnomonTourbillon: engines.tourbillon, gnomonAudio: engines.audio });
    } else {
      engines.store.connect();
    }
    return () => {
      engines.store.disconnect();
      if (court) {
        Reflect.deleteProperty(window, "gnomonCourt");
        Reflect.deleteProperty(window, "gnomonTourbillon");
        Reflect.deleteProperty(window, "gnomonAudio");
      }
    };
  }, [engines, supplied, court]);
  return <Context.Provider value={engines}>{children}</Context.Provider>;
}
