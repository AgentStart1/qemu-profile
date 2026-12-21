import { createRoot } from "react-dom/client";
import { App } from "./App";
import { Library } from "./host";
import { desktop } from "./api";
const host = new Library(desktop);
createRoot(document.getElementById("root")!).render(<App host={host} />);
window.addEventListener("pagehide", () => host.close(), { once: true });
