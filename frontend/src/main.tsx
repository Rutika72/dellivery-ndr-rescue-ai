import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";

function App() {
  return (
    <main className="mx-auto max-w-3xl px-6 py-20">
      <p className="text-sm font-semibold uppercase tracking-wide text-teal-700">
        Project initialization
      </p>
      <h1 className="mt-4 text-4xl font-bold text-slate-900">
        Dellivery NDR Rescue
      </h1>
      <p className="mt-5 text-lg text-slate-600">
        The application is being initialized. Chat and TMS integration are not
        available yet.
      </p>
    </main>
  );
}

const root = document.getElementById("root");
if (!root) {
  throw new Error("Missing root element");
}

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
