<template>
  <div class="flex flex-wrap items-center gap-3">
    <Button
      icon-left="lucide-refresh-cw"
      label="Detect tables"
      :loading="S.busy === 'Detecting tables'"
      :disabled="!!S.busy || locked"
      @click="actions.detect"
    />
    <span v-if="locked" class="text-p-sm text-ink-gray-5">Unlock the mapping to change tables.</span>
    <div class="ms-auto flex flex-wrap gap-2">
      <Badge v-for="[status, n] in counts" :key="status" :theme="THEMES[status]" :label="`${n} ${status.toLowerCase()}`" />
    </div>
  </div>

  <div class="overflow-x-auto rounded-lg border border-outline-gray-2">
    <div class="min-w-[640px]">
    <div class="grid items-center gap-4 bg-surface-gray-1 px-3.5 py-2 text-p-sm text-ink-gray-5" :style="GRID">
      <div>Zendesk data</div>
      <div>Source table</div>
      <div class="text-right">Rows</div>
      <div>Status</div>
    </div>
    <div
      v-for="t in S.server.tables"
      :key="t.entity"
      class="grid items-center gap-4 border-t border-outline-gray-1 px-3.5 py-2"
      :style="GRID"
    >
      <div class="flex min-w-0 flex-wrap items-center gap-2">
        <span class="text-base text-ink-gray-8">{{ t.label }}</span>
        <span v-if="t.needed" class="text-p-sm text-ink-gray-5">required</span>
        <span class="font-mono text-p-xs text-ink-gray-4">{{ t.standard }}</span>
      </div>
      <Select
        :options="tableOptions"
        :model-value="t.table || NONE"
        :disabled="locked || !!S.busy"
        :aria-label="t.label"
        @update:model-value="(v) => actions.setTable(t.entity, v)"
      />
      <div class="text-right text-base tabular-nums text-ink-gray-7">{{ t.status === "Detected" || t.status === "Selected" ? fmt(t.rows) : "–" }}</div>
      <div><Badge :theme="THEMES[t.status]" :label="t.status" /></div>
    </div>
    <div v-if="!S.server.tables.length" class="px-3.5 py-3 text-p-base text-ink-gray-5">
      Detect the tables to begin.
    </div>
    </div>
  </div>

  <StepNav
    label="Continue"
    :enabled="S.server.tables.length > 0 && !missingTables.length"
    :hint="missingTables.length ? `${missingTables.length} table${missingTables.length > 1 ? 's' : ''} not found` : ''"
    @next="actions.toMapping"
  />
</template>

<script setup>
import { Badge, Button, Select } from "frappe-ui";
import { computed } from "vue";
import { NONE, S, actions, fmt, locked, missingTables } from "../connector";
import StepNav from "./StepNav.vue";

const GRID = { gridTemplateColumns: "minmax(14rem, 1fr) minmax(12rem, 18rem) 6rem 6.5rem" };
const THEMES = { Detected: "blue", Selected: "green", "Not found": "red", "Not mapped": "gray" };

const tableOptions = computed(() => [
  { label: "Not in this export", value: NONE },
  ...S.sourceTables.map((name) => ({ label: name, value: name })),
]);

const counts = computed(() => {
  const out = {};
  for (const t of S.server.tables) out[t.status] = (out[t.status] || 0) + 1;
  return Object.entries(out);
});
</script>
