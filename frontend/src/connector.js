// The connector's state and actions. The steps are Connect (with the fields pull for a Zendesk account), Tables,
// Mapping, Pull (a Zendesk account's data, once the mapping is locked), Review and Run, plus a reset. All state
// lives in the site's doctypes, and the actions call zendesk_to_frappe_helpdesk.api. Runs work in the
// background, and the page only starts, pauses, resumes and reads them.
import { frappeRequest, toast } from "frappe-ui";
import { computed, reactive } from "vue";

export const SITE = window.site_name || window.location.hostname;
export const STEPS = ["Connect", "Tables", "Mapping", "Pull", "Review", "Run"];
export const STEP_ICONS = [
  "lucide-plug",
  "lucide-table-2",
  "lucide-arrow-left-right",
  "lucide-download-cloud",
  "lucide-clipboard-check",
  "lucide-play",
];
// Index of the Pull step. Only a Zendesk account has it, because a PostgreSQL export is read in place.
const PULL = 3;
const LIVE = ["Queued", "Running"];
export const ZENDESK = "Zendesk account";
export const POSTGRES = "PostgreSQL export";
// The badge theme of a run's or a step's status.
export const THEMES = {
  Pending: "gray",
  Queued: "gray",
  Running: "blue",
  Paused: "orange",
  "Needs attention": "orange",
  Succeeded: "green",
  Partial: "orange",
  Failed: "red",
  Stopped: "red",
};
// A Select option cannot have an empty value, so this one stands for "nothing" and is sent as "".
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
  storage: null,
  storageAgreed: false,
  liveOpen: false,
  liveCheck: null,
  // A read at the end of polling failed, so polling goes on until one succeeds.
  stale: false,
  now: Date.now(),
});

export const fmt = (value) => (value === null || value === undefined ? "–" : Number(value).toLocaleString("en-US"));

export function clock(seconds) {
  const total = Math.max(0, Math.round(seconds || 0));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

// A file's size, to a tenth of a megabyte.
export const size = (bytes) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${((bytes || 0) / 1e6).toFixed(1)} MB`);
// A rough estimate of a size, which is never shown as less than 1 MB.
export const roughSize = (bytes) =>
  bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round((bytes || 0) / 1e6))} MB`;
// "2026-10-14 23:10:12.087919" -> "2026-10-14 23:10"
export const when = (date) => (date ? String(date).slice(0, 16) : "");

async function api(method, params, get = false) {
  try {
    return await frappeRequest({
      url: `zendesk_to_frappe_helpdesk.api.${method}`,
      method: get ? "GET" : "POST",
      params: params || {},
    });
  } catch (e) {
    const text = (e.messages || []).join(" ").replace(/<[^>]+>/g, "") || e.message;
    throw new Error(text || "The server could not do this: see the Error Log.");
  }
}

async function act(label, fn) {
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

// A run the page follows is queued or running, and not stopped with nothing to restart it.
export const isLive = (doc) => !!doc && LIVE.includes(doc.status) && !doc.stopped;
export const run = computed(() => S.server?.run);
export const resetRun = computed(() => S.server?.reset);
export const pullRun = computed(() => S.server?.pull);
// The latest run that pulls and migrates together.
export const liveRun = computed(() => S.server?.live);
export const runLive = computed(() => isLive(run.value));
export const resetLive = computed(() => isLive(resetRun.value));
export const pullLive = computed(() => isLive(pullRun.value));
export const liveLive = computed(() => isLive(liveRun.value));
// Whether the saved source is a Zendesk account, which the page reads through its pulled file.
export const fromZendesk = computed(() => S.server?.settings.source === ZENDESK);
// Whether a Zendesk account is migrated while it is pulled, with no plan to review and no separate run.
export const together = computed(
  () => fromZendesk.value && S.server?.settings.migration_mode === "Pull and migrate together"
);
export const pulled = computed(() => !!S.server?.settings.staging_file);
// Whether the pulled file holds the account's data, not only its fields.
export const dataPulled = computed(() => !!S.server?.data_pulled);
// A data pull reads the tickets. A fields pull reads only the account's fields, settings and rules.
export const isDataPull = (doc) => !!doc?.steps?.some((step) => step.step === "tickets");
// The steps this source has, in order. Migrating while pulling has no plan to review and no separate run.
export const shownSteps = computed(() =>
  STEPS.map((_, i) => i).filter((i) => (i !== PULL || fromZendesk.value) && !(together.value && i > PULL))
);
export const anyLive = computed(() => runLive.value || resetLive.value || pullLive.value || liveLive.value);
// A run that holds the site, as the server sees it: queued, running or paused, stopped or not. While one does, the
// server refuses another run, pull or reset, so the page offers none.
export const inProgress = (doc) => !!doc && [...LIVE, "Paused"].includes(doc.status);
export const anyBusy = computed(() => [run, resetRun, pullRun, liveRun].some((doc) => inProgress(doc.value)));

// A run's status as the page shows it. A run that nothing will restart shows as Stopped.
export const statusLabel = (doc) => (doc.stopped ? "Stopped" : doc.status);
// A step left Running by a run that is not live shows the run's state, such as Paused or Needs attention.
export const stepStatus = (doc, step) => (step.status === "Running" && !isLive(doc) ? statusLabel(doc) : step.status);
export const locked = computed(() => !!S.server?.lock.locked);
export const missingTables = computed(() => (S.server?.tables || []).filter((table) => table.status === "Not found"));
const suggested = computed(() => (S.server?.sections || []).some((section) => Object.keys(section.counts).length));
const started = computed(() => !!run.value && !["Planned", "Approved"].includes(run.value.status));

async function refresh() {
  S.now = Date.now();
  S.server = await api("get_state", null, true);
  S.settings = { ...S.server.settings };
}

// Where Zendesk sends an admin back after signing in with OAuth. The OAuth client in Zendesk must list it.
export const OAUTH_CALLBACK = `${window.location.origin}/api/method/zendesk_to_frappe_helpdesk.api.zendesk_oauth_callback`;

// Coming back from Zendesk's sign-in: say how it went, take the answer out of the address, and show Connect.
function signInResult() {
  const params = new URLSearchParams(window.location.search);
  if (!params.has("zendesk_oauth") && !params.has("zendesk_oauth_error")) return false;
  const error = params.get("zendesk_oauth_error");
  if (error) toast.error(error);
  else toast.success(`Signed in to Zendesk as ${S.server.settings.zendesk_oauth?.user || "an admin"}.`);
  window.history.replaceState(null, "", window.location.pathname);
  return true;
}

export async function boot() {
  try {
    await refresh();
    S.step = signInResult() ? 0 : firstStep();
    // A source that cannot be read leaves the step empty, with the reason, and Connect is where to fix it.
    if (S.step === 1) await loadSourceTables().catch((e) => toast.error(e.message));
    if (S.step === 2) await openSection(S.server.sections[0]?.section).catch((e) => toast.error(e.message));
    // The disk figures are a hint: without them the Pull step still works, and Check the disk loads them again.
    if (S.step === PULL) await loadStorage().catch(() => {});
  } catch (e) {
    S.loadError = e.message;
  }
}

// The step to open on load, where the work is. That is a live run or pull, else Connect until a Zendesk account's
// fields are pulled, else the next step of an unlocked mapping, else Pull while a Zendesk account's data is not
// pulled (or it migrates with the pull), else the plan or the run made under the current lock. A run from before
// the lock belongs to an earlier mapping.
function firstStep() {
  if (runLive.value) return 5;
  if (liveLive.value) return PULL;
  if (pullLive.value) return isDataPull(pullRun.value) ? PULL : 0;
  if (fromZendesk.value && !pulled.value) return 0;
  if (!locked.value) return suggested.value ? 2 : S.server.tables.length ? 1 : 0;
  if (fromZendesk.value && (together.value || !dataPulled.value)) return PULL;
  return started.value && run.value.started_on > S.server.lock.on ? 5 : 4;
}

// Whether the export can be read. That is a pulled file, or a PostgreSQL export that answered the test or whose
// tables were saved.
export const connected = () => (fromZendesk.value ? pulled.value : !!S.test?.ok || S.server.tables.length > 0);

export function reachable(i) {
  if (together.value && i > PULL) return false;
  const tabled = S.server.tables.length > 0;
  const planned = locked.value && (!fromZendesk.value || dataPulled.value);
  return [true, connected(), tabled && !missingTables.value.length, locked.value && fromZendesk.value, planned, !!run.value][i];
}

export function done(i) {
  const tabled = S.server.tables.length > 0;
  return [
    connected(),
    tabled && !missingTables.value.length,
    locked.value,
    dataPulled.value || ["Succeeded", "Partial"].includes(liveRun.value?.status),
    started.value,
    run.value?.status === "Succeeded",
  ][i];
}

// The step after or before *i* that this source has.
export const nextStep = (i) => shownSteps.value.find((step) => step > i) ?? i;
export const prevStep = (i) => [...shownSteps.value].reverse().find((step) => step < i) ?? i;

export async function go(step) {
  if (S.busy || !reachable(step)) return;
  S.step = step;
  if (step === 1) await act("Reading the export's tables", loadSourceTables);
  // Read again each time: a pull or a change of tables can have changed the rows since.
  if (step === 2) await act("Reading the mapping", () => openSection(S.section?.section || S.server.sections[0]?.section));
  if (step === PULL && !S.storage) await act("Checking the disk", loadStorage);
}

// ---------------------------------------------------------------------------
// Polling every live run, every 2.5 s. Closing the page does not stop the runs, and the page finds them as
// they stand when it opens again.
// ---------------------------------------------------------------------------

const KINDS = ["run", "reset", "pull", "live"];
let timer = null;

export function syncPolling() {
  const live = anyLive.value || S.stale;
  if (live && !timer) timer = setInterval(poll, 2500);
  if (!live && timer) {
    clearInterval(timer);
    timer = null;
  }
}

// The records a reset deleted, counted over its steps.
export const removedBy = (reset) => (reset?.steps || []).reduce((total, step) => total + (step.ok || 0), 0);

async function poll() {
  S.now = Date.now();
  try {
    for (const kind of KINDS.filter((key) => isLive(S.server[key]))) {
      S.server[kind] = await api("get_run", { name: S.server[kind].name }, true);
      if (kind === "reset" && !isLive(S.server.reset)) announceReset(S.server.reset);
    }
    if (!anyLive.value) await refresh();
    S.stale = false;
  } catch {
    // A failed read is retried at the next poll, the last one too: the page keeps polling until it succeeds.
    S.stale = true;
  }
  syncPolling();
}

// A reset runs in the background, so the page says when it ends: the migrated records it deleted, or why it stopped.
function announceReset(reset) {
  if (reset.status === "Succeeded") toast.success(`Site reset: ${fmt(removedBy(reset))} records deleted.`);
  else toast.error(`The reset ${reset.status === "Failed" ? "failed" : "stopped"}: ${reset.error || "see All runs"}`);
}

// ---------------------------------------------------------------------------
// Actions
// ---------------------------------------------------------------------------

async function loadStorage() {
  S.storage = await api("get_storage", null, true);
}

async function loadLiveCheck() {
  S.liveCheck = await api("get_live_preflight", null, true);
}

async function loadSourceTables() {
  S.sourceTables = await api("get_source_tables", null, true);
}

async function openSection(name) {
  if (name) S.section = await api("get_section", { name }, true);
}

export const actions = {
  saveAndTest: () =>
    act("Testing the connection", async () => {
      S.test = null; // No result from before these settings.
      await api("save_settings", { values: S.settings });
      S.test = await api("test_connection");
      await refresh();
    }),
  signInWithZendesk: () =>
    act("Signing in with Zendesk", async () => {
      await api("save_settings", { values: S.settings });
      const { url } = await api("zendesk_oauth_start", { origin: window.location.origin });
      window.location.assign(url);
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
      const chosen = Object.fromEntries(S.server.tables.map((row) => [row.entity, row.table]));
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
      S.step = 5;
      syncPolling();
    }),
  reset: () =>
    act("Starting the reset", async () => {
      S.server.reset = await api("start_reset", { confirm: S.resetConfirm });
      S.resetOpen = false;
      toast.success("Resetting the site in the background.");
      syncPolling();
    }),
  pull: (scope) =>
    act("Starting the pull", async () => {
      S.server.pull = await api("start_pull", { scope });
      syncPolling();
    }),
  checkStorage: () => act("Checking the disk", loadStorage),
  setMode: (mode, batchSize = S.settings.batch_size) =>
    act("Saving", async () => {
      S.settings = await api("save_settings", { values: { migration_mode: mode, batch_size: batchSize } });
      S.server.settings = { ...S.settings };
    }),
  liveCheck: () => act("Checking before the start", loadLiveCheck),
  deleteLiveSample: () =>
    act("Deleting the sample ticket", async () => {
      S.liveCheck = await api("delete_live_sample_tickets");
    }),
  startLive: () =>
    act("Starting the pull and migration", async () => {
      S.server.live = await api("start_live");
      S.liveOpen = false;
      syncPolling();
    }),
  retryFailed: () =>
    act("Retrying the failed tickets", async () => {
      S.server.live = await api("retry_failed", { name: liveRun.value.name });
      syncPolling();
    }),
  pause: (kind) =>
    act("Pausing", async () => {
      S.server[kind] = await api("pause_run", { name: S.server[kind].name });
      syncPolling();
    }),
  resume: (kind) =>
    act("Resuming", async () => {
      S.server[kind] = await api("resume_run", { name: S.server[kind].name });
      syncPolling();
    }),
  rulesOn: () =>
    act("Enabling rules", async () => {
      const rules = await api("turn_on_rules");
      toast.success(`Enabled ${rules.triggers.length} triggers and ${rules.automations.length} automations.`);
    }),
  autoCustomer: () =>
    act("Saving", async () => {
      await api("set_auto_customer");
      toast.success("New tickets take the customer of their contact.");
    }),
};
