import "@fontsource-variable/inter-tight";
import "@fontsource-variable/jetbrains-mono";
import "./styles/tokens.css";
import "./styles/layout.css";
import "./styles/app.css";
import "./styles/world.css";
import "./styles/studio.css";
import "./styles/sections.css";
import "./styles/refine-core.css";
import "./styles/refine-tables.css";
import "./styles/refine-legibility.css";

import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";

const root = document.getElementById("root");
if (!root) throw new Error("#root element missing from index.html");

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
