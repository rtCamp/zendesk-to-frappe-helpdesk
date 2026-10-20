<template>
  <section class="flex flex-col gap-4 border-t border-outline-gray-1 pt-6">
    <div class="flex flex-wrap items-center gap-3">
      <div class="min-w-0 flex-1">
        <h2 class="text-lg font-semibold text-ink-gray-9">Pull from Zendesk</h2>
        <p class="text-p-sm text-ink-gray-5">
          Copies the account into this site through the API, in the background: close the page whenever you like.
          A later pull fetches only what changed.
        </p>
      </div>
      <Button
        variant="solid"
        icon-left="lucide-download-cloud"
        :label="S.server.pull_file && pull?.status === 'Succeeded' ? 'Pull changes' : 'Pull'"
        :loading="S.busy === 'Starting the pull'"
        :disabled="!!S.busy || pullLive || blocked || (!S.test?.ok && !pull)"
        @click="actions.pull"
      />
    </div>

    <template v-if="pull">
      <div class="flex flex-wrap items-center gap-3">
        <span class="font-mono text-ink-gray-9">{{ pull.name }}</span>
        <Badge :theme="THEMES[statusLabel(pull)]" :label="statusLabel(pull)" />
        <span v-if="pull.staging_file && !pull.file_deleted_on" class="text-p-sm text-ink-gray-5">
          {{ pull.staging_file }} · {{ size(pull.file_size) }}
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
            <tr v-for="s in pull.steps" :key="s.step" class="border-t border-outline-gray-1 text-base">
              <td class="px-3.5 py-2 text-ink-gray-8">{{ s.step === "seal" ? "Seal the file" : S.server.labels[s.step] }}</td>
              <td class="px-3.5 py-2"><Badge :theme="THEMES[stepStatus(pull, s)]" :label="stepStatus(pull, s)" /></td>
              <td class="px-3.5 py-2 text-right tabular-nums text-ink-gray-8">
                {{ fmt(s.ok) }}<span v-if="s.planned" class="text-ink-gray-5"> of about {{ fmt(s.planned) }}</span>
              </td>
              <td class="px-3.5 py-2 tabular-nums text-ink-gray-5">{{ when(s.through) }}</td>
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
import { S, THEMES, actions, fmt, pullLive, pullRun as pull, resetLive, runLive, statusLabel, stepStatus, when } from "../connector";
import RunActivity from "./RunActivity.vue";

const blocked = computed(() => runLive.value || resetLive.value);
const size = (bytes) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${((bytes || 0) / 1e6).toFixed(1)} MB`);

// Finished streams count whole; the running one by its records against Zendesk's count, when it has one.
const pct = computed(() => {
  const steps = pull.value?.steps || [];
  if (!steps.length) return 0;
  const share = (s) =>
    s.status === "Succeeded" ? 1 : s.status === "Running" && s.planned ? Math.min(0.99, (s.ok || 0) / s.planned) : 0;
  return Math.round((steps.reduce((a, s) => a + share(s), 0) / steps.length) * 100);
});
</script>
