import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { RestartWorkspace } from "./RestartWorkspace";
import "./restart.css";

createRoot(document.getElementById("root")!).render(<StrictMode><RestartWorkspace /></StrictMode>);
