<template>
  <div class="flex flex-col gap-3">
    <div class="flex flex-wrap items-center gap-3 rounded-lg border border-outline-gray-2 px-3.5 py-3">
      <span class="font-mono text-p-sm text-ink-gray-8">{{ section.table || section.label }}</span>
      <span class="lucide-arrow-right size-4 text-ink-gray-4" />
      <span class="text-base font-medium text-ink-gray-9">{{ section.target }}</span>
      <div class="ms-auto flex flex-wrap gap-1.5">
        <Badge v-for="[status, count] in counts" :key="status" :theme="ROW_THEMES[status]" :label="`${count} ${status.toLowerCase()}`" />
      </div>
    </div>

    <div class="overflow-x-auto rounded-lg border border-outline-gray-2">
      <div class="min-w-[760px]">
        <div class="grid items-center gap-4 bg-surface-gray-1 px-3.5 py-2 text-p-sm text-ink-gray-5" :style="grid">
          <div>Zendesk</div>
          <div>{{ columns ? "Type" : "Count" }}</div>
          <div>{{ columns ? "Source column" : "Maps to" }}</div>
          <div v-if="columns">Sample</div>
          <div>Status</div>
        </div>
        <div
          v-for="row in section.rows"
          :key="row.source"
          class="grid items-center gap-4 border-t border-outline-gray-1 px-3.5 py-2"
          :class="row.status === 'Unresolved' && 'bg-surface-amber-1'"
          :style="grid"
        >
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <span class="break-all font-mono text-p-sm text-ink-gray-8">{{ row.source }}</span>
              <span v-if="row.required" class="text-p-xs text-ink-gray-5">required</span>
            </div>
            <div v-if="row.label" class="truncate text-p-sm text-ink-gray-6" :title="row.label">
              {{ row.label }}<span v-if="!columns && row.info" class="text-ink-gray-4"> · {{ row.info }}</span>
            </div>
            <div v-if="!columns && row.sample" class="truncate text-p-xs text-ink-gray-4" :title="row.sample">
              {{ row.sample }}
            </div>
          </div>
          <div class="truncate font-mono text-p-xs text-ink-gray-5">{{ columns ? row.info : fmt(row.count) }}</div>
          <Select
            :options="optionsFor(row)"
            :model-value="row.value || NONE"
            :disabled="locked || !!S.busy"
            :aria-label="row.source"
            @update:model-value="(value) => actions.setValue(row.source, value)"
          />
          <div v-if="columns" class="truncate text-p-sm text-ink-gray-6" :title="samples[row.value]">
            {{ samples[row.value] || "" }}
          </div>
          <div><Badge :theme="ROW_THEMES[row.status]" :label="row.status" /></div>
        </div>
        <div v-if="!section.rows.length" class="border-t border-outline-gray-1 px-3.5 py-3 text-p-base text-ink-gray-5">
          Nothing to map.
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { Badge, Select } from "frappe-ui";
import { computed } from "vue";
import { NONE, S, actions, fmt, locked } from "../connector";

const ROW_THEMES = { Auto: "blue", Mapped: "green", Unresolved: "orange", Skipped: "gray" };
const NOTHING = { Columns: "Not in this export", Fields: "Not migrated", Values: "Choose a value", Placeholders: "Leave as is" };

const section = computed(() => S.section);
const columns = computed(() => section.value.kind === "Columns");
// A field row lists the choices the server found to fit it. A required field row that is undecided asks for a choice.
function optionsFor(row) {
  const nothing = row.required && section.value.kind === "Fields" ? "Choose where it goes" : NOTHING[section.value.kind];
  const choices = row.choices || section.value.choices;
  return [
    { label: nothing, value: NONE },
    ...choices.map((choice) => ({ label: choice.label || choice.name, value: choice.name })),
  ];
}
// The first column takes what is left, and never less than its minimum.
const grid = computed(() => ({
  gridTemplateColumns: columns.value
    ? "minmax(11rem, 1fr) 6rem minmax(12rem, 16rem) minmax(7rem, 10rem) 6.5rem"
    : "minmax(11rem, 1fr) 5rem minmax(12rem, 18rem) 6.5rem",
}));
const samples = computed(() =>
  Object.fromEntries(section.value.choices.map((choice) => [choice.name, choice.sample]))
);
const counts = computed(() => {
  const out = {};
  for (const row of section.value.rows) out[row.status] = (out[row.status] || 0) + 1;
  return Object.entries(out);
});
</script>
