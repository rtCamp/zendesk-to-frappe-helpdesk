<template>
  <div v-if="!run" class="text-p-base text-ink-gray-5">No run yet.</div>
  <template v-else>
    <section class="flex flex-col gap-4">
      <div class="flex flex-wrap items-center gap-3">
        <span class="font-mono text-lg font-semibold text-ink-gray-9">{{ run.name }}</span>
        <Badge :theme="THEMES[status]" :label="status" />
        <span class="ms-auto tabular-nums text-ink-gray-5">{{ clock(elapsed) }}{{ live ? "" : " total" }}</span>
      </div>
      <div class="flex items-center gap-3">
        <Progress class="flex-1" :value="pct" size="sm" />
        <span class="w-10 text-right tabular-nums text-ink-gray-5">{{ pct }}%</span>
      </div>
      <div v-if="run.stopped" class="rounded-lg bg-surface-amber-1 p-3 text-p-sm text-ink-amber-3">
        The background job stopped without finishing; see the worker log. Plan again from Review: finished work is
        kept.
      </div>
      <div v-if="run.error" class="rounded-lg bg-surface-red-1 p-3 font-mono text-p-sm text-ink-red-4">{{ run.error }}</div>

      <div class="overflow-x-auto rounded-lg border border-outline-gray-2">
        <table class="w-full min-w-[720px] text-left">
          <thead class="bg-surface-gray-1 text-p-sm text-ink-gray-5">
            <tr>
              <th v-for="h in HEADERS" :key="h[0]" class="px-3.5 py-2 font-normal" :class="h[1]">{{ h[0] }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="s in run.steps" :key="s.step" class="border-t border-outline-gray-1 text-base">
              <td class="px-3.5 py-2 tabular-nums text-ink-gray-5">{{ s.idx }}</td>
              <td class="px-3.5 py-2 font-mono text-p-sm text-ink-gray-8">{{ s.source }}</td>
              <td class="px-3.5 py-2 text-ink-gray-8">{{ s.target }}</td>
              <td class="px-3.5 py-2"><Badge :theme="THEMES[s.status]" :label="s.status" /></td>
              <td class="px-3.5 py-2 text-right tabular-nums text-ink-gray-8">{{ fmt(s.ok) }}</td>
              <td class="px-3.5 py-2 text-right tabular-nums text-ink-gray-6">{{ fmt(s.skipped) }}</td>
              <td class="px-3.5 py-2 text-right tabular-nums" :class="s.failed ? 'text-ink-red-4' : 'text-ink-gray-6'">
                {{ fmt(s.failed) }}
              </td>
              <td class="px-3.5 py-2 text-right tabular-nums text-ink-gray-5">{{ s.seconds ? `${s.seconds} s` : "" }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <section v-if="!live && rec" class="flex flex-col gap-4 border-t border-outline-gray-1 pt-6">
      <h2 class="text-lg font-semibold text-ink-gray-9">Reconciliation</h2>
      <div class="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatTile label="Missing in Helpdesk" :value="fmt(missing)" />
        <StatTile label="Sampled tickets differing" :value="`${fmt(differ('tickets'))} / ${fmt(rec.samples?.tickets?.checked)}`" />
        <StatTile label="Sampled customers differing" :value="`${fmt(differ('customers'))} / ${fmt(rec.samples?.customers?.checked)}`" />
        <StatTile label="Errors logged" :value="fmt(run.errors)" />
      </div>
      <div class="flex flex-wrap gap-2">
        <Button v-if="S.server.site.extended" variant="solid" label="Enable rules" :disabled="!!S.busy" @click="actions.rulesOn" />
        <Button label="Set customer from contact" :disabled="!!S.busy" @click="actions.autoCustomer" />
        <Button
          variant="outline"
          icon-left="lucide-download"
          label="Report"
          :link="`/api/method/frappe_zendesk_helpdesk_migrator.api.download_report?name=${encodeURIComponent(run.name)}`"
        />
        <Button variant="outline" icon-right="lucide-external-link" label="Open Helpdesk" link="/helpdesk" />
      </div>
    </section>
  </template>
</template>

<script setup>
import { Badge, Button, Progress } from "frappe-ui";
import { computed } from "vue";
import { S, actions, clock, fmt, run, runLive, since } from "../connector";
import StatTile from "./StatTile.vue";

const THEMES = {
  Pending: "gray",
  Queued: "gray",
  Running: "blue",
  Succeeded: "green",
  Partial: "orange",
  Failed: "red",
  Skipped: "gray",
  Stopped: "red",
};
const HEADERS = [
  ["#", "w-10"],
  ["Source", ""],
  ["Target", ""],
  ["Status", "w-28"],
  ["OK", "w-20 text-right"],
  ["Skipped", "w-20 text-right"],
  ["Failed", "w-20 text-right"],
  ["Time", "w-20 text-right"],
];

const live = runLive;
const status = computed(() => (run.value.stopped ? "Stopped" : run.value.status));
const elapsed = computed(() => (live.value ? since(run.value.started_on) : run.value.seconds));
const pct = computed(() => {
  const steps = run.value.steps;
  const weight = (s) => Math.max(1, s.planned || 0);
  const total = steps.reduce((a, s) => a + weight(s), 0);
  const got = steps.reduce((a, s) => a + (s.status === "Running" ? Math.min(weight(s), s.ok || 0) : s.status === "Pending" ? 0 : weight(s)), 0);
  return total ? Math.round((got / total) * 100) : 0;
});
const rec = computed(() => (Object.keys(run.value.reconciliation || {}).length ? run.value.reconciliation : null));
const missing = computed(() => Object.values(rec.value?.missing || {}).reduce((a, b) => a + b, 0));
const differ = (kind) => (rec.value?.samples?.[kind]?.mismatches || []).length;
</script>
