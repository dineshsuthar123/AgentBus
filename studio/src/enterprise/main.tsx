import React from "react";
import ReactDOM from "react-dom/client";
import "@fontsource-variable/ibm-plex-sans";
import "@fontsource/ibm-plex-mono/400.css";
import "@fontsource/ibm-plex-mono/500.css";
import { EnterpriseStudio } from "./EnterpriseStudio";
import "./enterprise.css";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode><EnterpriseStudio /></React.StrictMode>,
);
