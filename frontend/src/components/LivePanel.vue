<template>
  <div class="flex flex-col gap-4">
    <div class="flex flex-wrap items-center gap-3">
      <span class="font-mono text-ink-gray-9">{{ run.name }}</span>
      <Badge :theme="THEMES[statusLabel(run)]" :label="statusLabel(run)" />
      <span v-if="run.phase" class="text-p-sm text-ink-gray-5">{{ run.phase }}</span>
      <span v-if="run.staging_file && !run.file_deleted_on" class="text-p-sm text-ink-gray-5">
        {{ run.staging_file }} · {{ size(run.file_size) }}
      </span>
      <span v-else-if="run.file_deleted_on" class="text-p-sm text-ink-gray-5">
        File deleted {{ when(run.file_deleted_on) }}
      </span>
    </div>
    <RunActivity :run="run" kind="live" />

    <div v-if="resetSince" class="rounded-lg bg-surface-gray-2 p-3 text-p-sm text-ink-gray-7">
      The site was reset on {{ when(resetSince.completed_on) }}, which deleted what this run migrated. The tables
      below are what the run wrote at the time.
    </div>
    <div v-else class="grid grid-cols-2 gap-3 lg:grid-cols-5">
      <StatTile v-for="[key, label] in COUNTS" :key="key" :label="label" :value="fmt(counts[key] || 0)" />
    </div>

    <div class="overflow-x-auto rounded-lg border border-outline-gray-2">
      <table class="w-full min-w-[640px] text-left">
        <thead class="bg-surface-gray-1 text-p-sm text-ink-gray-5">
          <tr>
            <th class="px-3.5 py-2 font-normal">Stream</th>
            <th class="w-28 px-3.5 py-2 font-normal">Status</th>
            <th class="w-48 px-3.5 py-2 text-right font-normal">Records</th>
            <th class="w-44 px-3.5 py-2 font-normal">Through</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="step in streams" :key="step.step" class="border-t border-outline-gray-1 text-base">
            <td class="px-3.5 py-2 text-ink-gray-8">{{ S.server.labels[step.step] || step.step }}</td>
            <td class="px-3.5 py-2"><Badge :theme="THEMES[stepStatus(run, step)]" :label="stepStatus(run, step)" /></td>
            <td class="px-3.5 py-2 text-right tabular-nums text-ink-gray-8">
              {{ fmt(step.ok) }}<span v-if="step.planned" class="text-ink-gray-5"> of about {{ fmt(step.planned) }}</span>
            </td>
            <td class="px-3.5 py-2 tabular-nums text-ink-gray-5">{{ when(step.through) }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <div class="overflow-x-auto rounded-lg border border-outline-gray-2">
      <table class="w-full min-w-[640px] text-left">
        <thead class="bg-surface-gray-1 text-p-sm text-ink-gray-5">
          <tr>
            <th class="px-3.5 py-2 font-normal">Migration</th>
            <th class="w-28 px-3.5 py-2 font-normal">Status</th>
            <th class="w-28 px-3.5 py-2 text-right font-normal">Written</th>
            <th class="w-28 px-3.5 py-2 text-right font-normal">Failed</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="step in migration" :key="step.step" class="border-t border-outline-gray-1 text-base">
            <td class="px-3.5 py-2 text-ink-gray-8">{{ MIGRATION[step.step] || step.step }}</td>
            <td class="px-3.5 py-2"><Badge :theme="THEMES[stepStatus(run, step)]" :label="stepStatus(run, step)" /></td>
            <td class="px-3.5 py-2 text-right tabular-nums text-ink-gray-8">{{ fmt(step.ok) }}</td>
            <td class="px-3.5 py-2 text-right tabular-nums" :class="step.failed ? 'text-ink-red-8' : 'text-ink-gray-6'">
              {{ fmt(step.failed) }}
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <template v-for="[title, groups] in resetSince ? [] : lists" :key="title">
      <div v-if="groups.length" class="flex flex-col gap-2">
        <h3 class="text-base font-medium text-ink-gray-9">{{ title }}</h3>
        <div class="overflow-hidden rounded-lg border border-outline-gray-2">
          <div
            v-for="group in groups"
            :key="group.reason"
            class="flex gap-3 border-t border-outline-gray-1 px-3.5 py-2 first:border-t-0"
          >
            <Badge :theme="title === 'Failed' ? 'red' : 'orange'" :label="fmt(group.count)" />
            <div class="min-w-0 flex-1">
              <div class="text-base text-ink-gray-8">{{ group.reason }}</div>
              <div class="break-words font-mono text-p-xs text-ink-gray-5">
                {{ (group.ids || []).join("; ") }}{{ group.count > (group.ids || []).length ? "; ..." : "" }}
              </div>
            </div>
          </div>
        </div>
      </div>
    </template>

    <div v-if="finished || canRetry" class="flex flex-wrap items-center gap-3">
      <span v-if="finished && reconciliation" class="text-p-sm text-ink-gray-7">
        Reconciliation: {{ reconciliation.ok ? "clean" : "not clean, see the report" }}
      </span>
      <div class="ms-auto flex flex-wrap gap-2">
        <Button
          v-if="canRetry"
          variant="solid"
          icon-left="lucide-rotate-ccw"
          label="Retry failed tickets"
          :loading="S.busy === 'Retrying the failed tickets'"
          :disabled="!!S.busy"
          @click="actions.retryFailed"
        />
        <Button
          v-if="finished"
          variant="outline"
          icon-left="lucide-download"
          label="Report"
          :link="`/api/method/zendesk_to_frappe_helpdesk.api.download_report?name=${encodeURIComponent(run.name)}`"
        />
      </div>
    </div>
  </div>
</template>

<script setup>
import { Badge, Button } from "frappe-ui";
import { computed } from "vue";
import { S, THEMES, actions, fmt, liveLive, liveRun, resetRun, statusLabel, stepStatus, when } from "../connector";
import RunActivity from "./RunActivity.vue";
import StatTile from "./StatTile.vue";

// Ledger outcome -> the tile's label. A parked ticket waits for data or for a person.
const COUNTS = [
  ["Migrated", "Migrated"],
  ["Parked", "Waiting"],
  ["Failed", "Failed"],
  ["Changed after migration", "Changed after migration"],
  ["Left out", "Left out"],
];
const MIGRATION = {
  migrate_fields: "Custom fields",
  migrate_tag: "Tags",
  migrate_agents: "Agents and teams",
  migrate_customers: "Customers",
  migrate_trigger_categories: "Trigger categories",
  migrate_triggers: "Triggers",
  migrate_automations: "Automations",
  migrate_macros: "Macros",
  migrate_views: "Views",
  migrate_tickets: "Tickets",
  migrate_attachments: "Attachments",
};

const run = liveRun;
const size = (bytes) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${((bytes || 0) / 1e6).toFixed(1)} MB`);
const counts = computed(() => run.value.live?.counts || {});
// The run's internal last step is not listed.
const steps = computed(() => (run.value.steps || []).filter((step) => step.step !== "seal"));
const streams = computed(() => steps.value.filter((step) => !step.step.startsWith("migrate_")));
const migration = computed(() => steps.value.filter((step) => step.step.startsWith("migrate_")));
const lists = computed(() => [
  ["Waiting", run.value.live?.parked || []],
  ["Failed", run.value.live?.failed || []],
]);
const finished = computed(() => ["Succeeded", "Partial", "Failed"].includes(run.value.status) && !liveLive.value);
// A reset that finished after this run cleared the outcomes its tiles and lists come from.
const resetSince = computed(() => {
  const reset = resetRun.value;
  const ended = run.value.completed_on;
  return reset?.status === "Succeeded" && ended && reset.completed_on > ended && !liveLive.value ? reset : null;
});
const canRetry = computed(() => (counts.value.Failed || 0) > 0 && !liveLive.value && !resetSince.value);
const reconciliation = computed(() =>
  Object.keys(run.value.reconciliation || {}).length ? run.value.reconciliation : null
);
</script>
