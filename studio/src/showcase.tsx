import React from "react";
import ReactDOM from "react-dom/client";
import "@fontsource-variable/ibm-plex-sans";
import "@fontsource/ibm-plex-mono/400.css";
import "@fontsource/ibm-plex-mono/500.css";
import { Showcase } from "./workshop/Showcase";
import { Docs } from "./workshop/Docs";
import { Platform } from "./workshop/Platform";
import "./kinetic.css";
import "./workshop/showcase.css";

const [area, guide] = window.location.pathname.slice(import.meta.env.BASE_URL.length).split("/");
ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>{area === "docs" ? <Docs slug={guide} /> : area === "platform" ? <Platform /> : <Showcase />}</React.StrictMode>,
);
