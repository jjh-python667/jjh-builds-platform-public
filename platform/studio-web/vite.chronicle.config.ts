
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react()],
  envDir: false,
  define: { 'process.env.NODE_ENV': JSON.stringify('production') },
  build: {
    lib: { entry: "src/telemetry/chronicle-offline.tsx", name: "Chronicle", formats: ["iife"], fileName: () => "chronicle.js", cssFileName: "chronicle" },
  },
});
