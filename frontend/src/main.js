import { FrappeUI, frappeRequest, setConfig } from "frappe-ui";
import { createApp } from "vue";
import App from "./App.vue";
import "./index.css";

setConfig("resourceFetcher", frappeRequest);

createApp(App).use(FrappeUI).mount("#app");
