<template>
  <section class="flex flex-col gap-4" :class="scope === 'fields' && 'border-t border-outline-gray-1 pt-6'">
    <div class="flex flex-wrap items-center gap-3">
      <div class="min-w-0 flex-1">
        <h2 class="text-lg font-semibold text-ink-gray-9">{{ scope === "fields" ? "Pull the account's fields" : "Pull the data" }}</h2>
        <p class="text-p-sm text-ink-gray-5">
          <template v-if="scope === 'fields'">
            Reads the account's ticket and user fields, groups, tags, views and rules (no tickets or users yet), so the
            mapping can be decided first. Takes a minute or two.
          </template>
          <template v-else>
            Copies users, tickets, comments and satisfaction ratings into this site through the API, in the background:
            close the page whenever you like. A later pull fetches only what changed.
          </template>
        </p>
      </div>
      <Button
        variant="solid"
        icon-left="lucide-download-cloud"
        :label="label"
        :loading="S.busy === 'Starting the pull'"
        :disabled="!!S.busy || pullLive || blocked || !ready || (scope === 'fields' && !S.test?.ok && !pull)"
        @click="actions.pull(scope)"
      />
    </div>

    <template v-if="pull">
      <div class="flex flex-wrap items-center gap-3">
        <span class="font-mono text-ink-gray-9">{{ pull.name }}</span>
        <Badge :theme="THEMES[statusLabel(pull)]" :label="statusLabel(pull)" />
        <span v-if="pull.staging_file && !pull.file_deleted_on" class="text-p-sm text-ink-gray-5">
          {{ pull.staging_file }} · {{ size(pull.file_size) }}
        </span>
        <span v-else-if="pull.file_deleted_on" class="text-p-sm text-ink-amber-9">
          Its file was deleted {{ when(pull.file_deleted_on) }}: pull again to continue.
        </span>
        <span class="ms-auto tabular-nums text-ink-gray-5">{{ pct }}%</span>
      </div>
      <Progress :value="pct" size="sm" />
      <RunActivity :run="pull" kind="pull" />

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
              <td class="px-3.5 py-2 text-ink-gray-8">{{ S.server.labels[step.step] }}</td>
              <td class="px-3.5 py-2"><Badge :theme="THEMES[stepStatus(pull, step)]" :label="stepStatus(pull, step)" /></td>
              <td class="px-3.5 py-2 text-right tabular-nums text-ink-gray-8">
                {{ fmt(step.ok) }}<span v-if="step.planned" class="text-ink-gray-5"> of about {{ fmt(step.planned) }}</span>
              </td>
              <td class="px-3.5 py-2 tabular-nums text-ink-gray-5">{{ when(step.through) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </section>
</template>

<script setup>
import { Badge, Button, Progress } from "frappe-ui";
import { computed } from "vue";
import {
  S,
  THEMES,
  actions,
  fmt,
  isDataPull,
  pullLive,
  pullRun,
  resetLive,
  runLive,
  statusLabel,
  stepStatus,
  when,
} from "../connector";
import RunActivity from "./RunActivity.vue";

// *scope* is "fields" or "data". *ready* is anything else the pull waits for, such as the agreed disk space for a
// data pull.
const props = defineProps({ scope: { type: String, default: "data" }, ready: { type: Boolean, default: true } });
// The latest pull, when it is this panel's kind.
const pull = computed(() => (isDataPull(pullRun.value) === (props.scope === "data") ? pullRun.value : null));
const blocked = computed(() => runLive.value || resetLive.value);
const label = computed(() => {
  const again = pull.value?.status === "Succeeded";
  if (props.scope === "fields") return again ? "Pull the fields again" : "Pull fields";
  return again ? "Pull changes" : "Pull the data";
});
const size = (bytes) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${((bytes || 0) / 1e6).toFixed(1)} MB`);

// The last step writes the file migrations read. It counts towards the progress but is not listed.
const streams = computed(() => (pull.value?.steps || []).filter((step) => step.step !== "seal"));

// A finished stream counts in full. The running stream counts its records against Zendesk's count, when it has one.
const pct = computed(() => {
  const steps = pull.value?.steps || [];
  if (!steps.length) return 0;
  const share = (step) =>
    step.status === "Succeeded"
      ? 1
      : step.status === "Running" && step.planned
        ? Math.min(0.99, (step.ok || 0) / step.planned)
        : 0;
  return Math.round((steps.reduce((total, step) => total + share(step), 0) / steps.length) * 100);
});
</script>
