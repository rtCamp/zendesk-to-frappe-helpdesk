<template>
  <div class="flex flex-wrap items-center gap-3">
    <Button
      icon-left="lucide-refresh-cw"
      label="Refresh suggestions"
      :loading="S.busy === 'Suggesting the mapping'"
      :disabled="!!S.busy || locked"
      @click="actions.refreshMapping"
    />
    <div class="ms-auto flex flex-wrap items-center gap-2">
      <template v-if="locked">
        <Badge theme="green" :label="`Locked by ${S.server.lock.by}`" />
        <Button
          label="Unlock"
          :disabled="!!S.busy || liveLive"
          :tooltip="liveLive ? 'Pause the pull and migrate run to change the mapping' : ''"
          @click="actions.unlock"
        />
      </template>
      <template v-else>
        <span v-if="S.server.blockers.length" class="text-p-sm text-ink-gray-5">
          {{ S.server.blockers.length }} to resolve before locking
        </span>
        <Button
          variant="solid"
          icon-left="lucide-lock"
          label="Lock mapping"
          :disabled="!!S.busy || S.server.blockers.length > 0"
          @click="actions.lock"
        />
      </template>
    </div>
  </div>

  <div
    v-if="fromZendesk && dataPulled && !locked && S.server.blockers.length"
    class="rounded-lg bg-surface-amber-1 p-3 text-p-sm text-ink-amber-9"
  >
    The pulled data holds values the account's fields did not show. Decide them and lock the mapping again: nothing
    needs pulling again.
  </div>

  <div class="flex flex-col gap-4 lg:flex-row lg:items-start">
    <!-- Sections, by kind -->
    <nav class="flex shrink-0 flex-col gap-3 lg:w-60">
      <div v-for="[kind, kindSections] in groups" :key="kind" class="flex flex-col gap-0.5">
        <div class="px-2 py-1 text-p-xs font-medium uppercase tracking-wide text-ink-gray-5">{{ kind }}</div>
        <button
          v-for="section in kindSections"
          :key="section.section"
          type="button"
          class="flex h-7 items-center gap-2 rounded-md px-2 text-left text-sm"
          :class="!options && S.section?.section === section.section ? 'bg-surface-gray-3 text-ink-gray-9' : 'text-ink-gray-7 hover:bg-surface-gray-2'"
          @click="openSection(section.section)"
        >
          <span class="min-w-0 flex-1 truncate">{{ section.label }}</span>
          <Badge v-if="section.counts.Unresolved" theme="orange" :label="String(section.counts.Unresolved)" />
          <Badge v-else-if="!Object.keys(section.counts).length" theme="gray" label="–" />
        </button>
      </div>
      <button
        type="button"
        class="flex h-7 items-center rounded-md px-2 text-left text-sm"
        :class="options ? 'bg-surface-gray-3 text-ink-gray-9' : 'text-ink-gray-7 hover:bg-surface-gray-2'"
        @click="options = true"
      >
        Options
      </button>
    </nav>

    <div class="min-w-0 flex-1">
      <MappingOptions v-if="options" />
      <MappingSection v-else-if="S.section" />
    </div>
  </div>

  <div v-if="!locked && S.server.blockers.length" class="rounded-lg bg-surface-gray-1 p-3">
    <div class="mb-1 text-p-sm font-medium text-ink-gray-7">Before locking</div>
    <ul class="list-disc ps-5 text-p-sm text-ink-gray-6">
      <li v-for="blocker in S.server.blockers" :key="blocker">{{ blocker }}</li>
    </ul>
  </div>

  <StepNav label="Continue" :enabled="locked" :hint="locked ? '' : 'Lock the mapping to continue'" @next="go(nextStep(2))" />
</template>

<script setup>
import { Badge, Button } from "frappe-ui";
import { computed, ref } from "vue";
import { actions, dataPulled, fromZendesk, go, liveLive, locked, nextStep, S } from "../connector";
import MappingOptions from "./MappingOptions.vue";
import MappingSection from "./MappingSection.vue";
import StepNav from "./StepNav.vue";

const KINDS = { Columns: "Columns", Fields: "Custom fields", Values: "Values", Placeholders: "Rule templates" };
const options = ref(false);

function openSection(name) {
  options.value = false;
  if (name !== S.section?.section) actions.open(name);
}

const groups = computed(() => {
  const out = {};
  for (const section of S.server.sections) (out[KINDS[section.kind]] ||= []).push(section);
  return Object.entries(out);
});
</script>
