// The connector page, built with frappe-ui as Helpdesk's own desk is (apps/helpdesk/desk/vite.config.js).
import vue from "@vitejs/plugin-vue";
import frappeui from "frappe-ui/vite";
import path from "path";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [
    frappeui({
      frappeProxy: true,
      lucideIcons: true,
      jinjaBootData: true,
      buildConfig: {
        outDir: "../frappe_zendesk_helpdesk_migrator/public/frontend",
        emptyOutDir: true,
        indexHtmlPath: "../frappe_zendesk_helpdesk_migrator/www/zendesk_migration.html",
      },
    }),
    vue(),
  ],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "src"),
      "tailwind.config.js": path.resolve(__dirname, "tailwind.config.js"),
    },
  },
  optimizeDeps: {
    include: ["feather-icons", "tailwind.config.js"],
    exclude: ["frappe-ui"],
  },
});
