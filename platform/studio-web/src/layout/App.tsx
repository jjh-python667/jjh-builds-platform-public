import type { GnomonEngineBundle } from "../contracts/gnomon";
import { EngineProvider } from "../components/gnomon/EngineContext";
import { Atelier } from "./Atelier";
import { Apex } from "./Apex";
import "../styles/gnomon-tokens.css";
import "../styles/gnomon-atelier.css";

export function App({ engines, court = false, legacyIntegration = false }: {
  engines?: GnomonEngineBundle; court?: boolean; legacyIntegration?: boolean;
}) {
  return (
    <EngineProvider engines={engines} court={court}>
      {court || legacyIntegration ? <Atelier /> : <Apex />}
    </EngineProvider>
  );
}
