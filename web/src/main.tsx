import "leaflet/dist/leaflet.css";
import "./styles.css";

import React from "react";
import ReactDOM from "react-dom/client";

import { App } from "./App";
import VirtualCameraRenderer from "./components/VirtualCameraRenderer";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    {new URLSearchParams(window.location.search).has("virtual_camera_renderer") ? <VirtualCameraRenderer /> : <App />}
  </React.StrictMode>,
);
