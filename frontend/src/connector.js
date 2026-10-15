// The connector's state and actions: Connect, Tables, Mapping, Review, Run, and a reset.
// Everything lives in the site's doctypes; each action is one call to frappe_zendesk_helpdesk_migrator.api.
import { frappeRequest, toast } from "frappe-ui";
import { computed, reactive } from "vue";

export const SITE = window.site_name || window.location.hostname;
export const STEPS = ["Connect", "Tables", "Mapping", "Review", "Run"];
export const STEP_ICONS = ["lucide-plug", "lucide-table-2", "lucide-arrow-left-right", "lucide-clipboard-check", "lucide-play"];
export const LIVE = ["Queued", "Running"];
// Select options cannot be empty: this one stands for "nothing" and is sent as "".
export const NONE = "__none__";

export const S = reactive({
  step: 0,
  server: null,
  loadError: "",
  settings: {},
  test: null,
  sourceTables: [],
  section: null,
  busy: "",
  resetOpen: false,
  resetConfirm: "",
  now: Date.now(),
});

export const fmt = (n) => (n === null || n === undefined ? "–" : Number(n).toLocaleString("en-US"));

export function clock(s) {
  s = Math.max(0, Math.round(s || 0));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

// "2026-10-14 23:10:12.087919" -> "2026-10-14 23:10"
export const when = (date) => (date ? String(date).slice(0, 16) : "");

export const since = (date) => (date ? (S.now - new Date(String(date).replace(" ", "T")).getTime()) / 1000 : 0);

async function api(method, params, get = false) {
  try {
    return await frappeRequest({
      url: `frappe_zendesk_helpdesk_migrator.api.${method}`,
      method: get ? "GET" : "POST",
      params: params || {},
    });
  } catch (e) {
    const text = (e.messages || []).join(" ").replace(/<[^>]+>/g, "") || e.message;
    throw new Error(text || "The server could not do this: see the Error Log.");
  }
}

export async function act(label, fn) {
  if (S.busy) return;
  S.busy = label;
  try {
    await fn();
  } catch (e) {
    toast.error(e.message);
  }
  S.busy = "";
}

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------

export const run = computed(() => S.server?.run);
export const resetRun = computed(() => S.server?.reset);
export const runLive = computed(() => !!run.value && LIVE.includes(run.value.status) && !run.value.stopped);
export const resetLive = computed(
  () => !!resetRun.value && LIVE.includes(resetRun.value.status) && !resetRun.value.stopped
);
export const locked = computed(() => !!S.server?.lock.locked);
export const missingTables = computed(() => (S.server?.tables || []).filter((t) => t.status === "Not found"));
export const suggested = computed(() => (S.server?.sections || []).some((s) => Object.keys(s.counts).length));
export const started = computed(() => !!run.value && !["Planned", "Approved"].includes(run.value.status));

export async function refresh() {
  S.server = await api("get_state", null, true);
  S.settings = { ...S.server.settings };
}

export async function boot() {
  try {
    await refresh();
    S.step = firstStep();
    if (S.step === 1) await loadSourceTables();
    if (S.step === 2) await openSection(S.server.sections[0]?.section);
  } catch (e) {
    S.loadError = e.message;
  }
}

// The furthest step the saved state has reached.
// Where the work is: a live run, else the unlocked mapping's next step, else the plan, or the run of this
// lock (a run from before it belongs to an earlier mapping).
function firstStep() {
  if (runLive.value) return 4;
  if (!locked.value) return suggested.value ? 2 : S.server.tables.length ? 1 : 0;
  return started.value && run.value.started_on > S.server.lock.on ? 4 : 3;
}

export function reachable(i) {
  const tabled = S.server.tables.length > 0;
  return [true, !!S.test?.ok || tabled, tabled && !missingTables.value.length, locked.value, !!run.value][i];
}

export function done(i) {
  const tabled = S.server.tables.length > 0;
  return [
    !!S.test?.ok || tabled,
    tabled && !missingTables.value.length,
    locked.value,
    started.value,
    run.value?.status === "Succeeded",
  ][i];
}

export async function go(step) {
  if (S.busy || !reachable(step)) return;
  S.step = step;
  if (step === 1) await act("Reading the export's tables", loadSourceTables);
  if (step === 2 && !S.section) await act("Reading the mapping", () => openSection(S.server.sections[0]?.section));
}

// ---------------------------------------------------------------------------
// Polling: a live run or reset, every 2.5 s
// ---------------------------------------------------------------------------

let timer = null;

export function syncPolling() {
  const live = runLive.value || resetLive.value;
  if (live && !timer) timer = setInterval(poll, 2500);
  if (!live && timer) {
    clearInterval(timer);
    timer = null;
  }
}

async function poll() {
  S.now = Date.now();
  try {
    const watched = resetLive.value ? "reset" : "run";
    S.server[watched] = await api("get_run", { name: S.server[watched].name }, true);
    if (!runLive.value && !resetLive.value) await refresh();
  } catch (e) {
    // keep polling
  }
  syncPolling();
}

// ---------------------------------------------------------------------------
// Actions
// ---------------------------------------------------------------------------

async function loadSourceTables() {
  S.sourceTables = await api("get_source_tables", null, true);
}

export async function openSection(name) {
  if (name) S.section = await api("get_section", { name }, true);
}

export const actions = {
  saveAndTest: () =>
    act("Testing the connection", async () => {
      await api("save_settings", { values: S.settings });
      S.test = await api("test_connection");
      await refresh();
    }),
  saveOptions: (values) =>
    act("Saving", async () => {
      S.settings = await api("save_settings", { values });
      S.server.settings = { ...S.settings };
    }),
  detect: () =>
    act("Detecting tables", async () => {
      await loadSourceTables();
      S.server.tables = await api("detect_tables");
    }),
  setTable: (entity, table) =>
    act("Saving the table", async () => {
      const chosen = Object.fromEntries(S.server.tables.map((t) => [t.entity, t.table]));
      S.server.tables = await api("save_tables", { tables: { ...chosen, [entity]: table === NONE ? "" : table } });
    }),
  toMapping: () =>
    act("Suggesting the mapping", async () => {
      if (!suggested.value) await api("refresh_mapping");
      await refresh();
      S.step = 2;
      await openSection(S.section?.section || S.server.sections[0]?.section);
    }),
  refreshMapping: () =>
    act("Suggesting the mapping", async () => {
      await api("refresh_mapping");
      await refresh();
      await openSection(S.section?.section);
    }),
  open: (name) => act("Reading the section", () => openSection(name)),
  setValue: (source, value) =>
    act("Saving", async () => {
      S.section = await api("save_section", {
        name: S.section.section,
        values: { [source]: value === NONE ? "" : value },
      });
      await refresh();
    }),
  lock: () =>
    act("Locking the mapping", async () => {
      await api("lock_mapping");
      await refresh();
    }),
  unlock: () =>
    act("Unlocking the mapping", async () => {
      await api("unlock_mapping");
      await refresh();
    }),
  plan: () =>
    act("Planning", async () => {
      S.server.run = await api("make_plan");
    }),
  approve: () =>
    act("Approving the plan", async () => {
      S.server.run = await api("approve_plan", { name: run.value.name });
    }),
  deleteSample: () =>
    act("Deleting the sample ticket and planning again", async () => {
      S.server.run = await api("delete_sample_tickets", { name: run.value.name });
    }),
  start: () =>
    act("Starting the run", async () => {
      S.server.run = await api("start_run", { name: run.value.name });
      S.step = 4;
      syncPolling();
    }),
  reset: () =>
    act("Starting the reset", async () => {
      S.server.reset = await api("start_reset", { confirm: S.resetConfirm });
      S.resetOpen = false;
      toast.success("Resetting the site in the background.");
      syncPolling();
    }),
  rulesOn: () =>
    act("Enabling rules", async () => {
      const out = await api("turn_on_rules");
      toast.success(`Enabled ${out.triggers.length} triggers and ${out.automations.length} automations.`);
    }),
  autoCustomer: () =>
    act("Saving", async () => {
      await api("set_auto_customer");
      toast.success("New tickets take the customer of their contact.");
    }),
};
