<template>
  <Dialog v-model="S.liveOpen" :options="{ title: 'Pull and migrate', size: 'xl' }">
    <template #body-content>
      <div class="flex flex-col gap-4 text-p-base text-ink-gray-7">
        <div v-if="!check && S.busy" class="flex items-center gap-2 text-p-sm text-ink-gray-5">
          <LoadingIndicator class="size-3" /> Checking before the start...
        </div>
        <div v-else-if="!check" class="flex flex-wrap items-center gap-3 text-p-sm text-ink-gray-5">
          The check could not run.
          <Button label="Check again" @click="actions.liveCheck" />
        </div>
        <template v-else>
          <ul v-if="check.problems.length" class="flex flex-col gap-1 rounded-lg bg-surface-red-1 p-3 text-p-sm text-ink-red-8">
            <li v-for="problem in check.problems" :key="problem">{{ problem }}</li>
          </ul>
          <ul v-if="check.warnings.length" class="flex flex-col gap-1 rounded-lg bg-surface-amber-1 p-3 text-p-sm text-ink-amber-9">
            <li v-for="warning in check.warnings" :key="warning">{{ warning }}</li>
            <li v-if="check.sample_tickets?.length">
              <Button
                variant="outline"
                label="Delete the sample ticket"
                :loading="S.busy === 'Deleting the sample ticket'"
                :disabled="!!S.busy"
                @click="actions.deleteLiveSample"
              />
            </li>
          </ul>

          <div class="overflow-hidden rounded-lg border border-outline-gray-2">
            <div
              v-for="[label, value] in facts"
              :key="label"
              class="flex gap-3 border-t border-outline-gray-1 px-3.5 py-2 text-p-sm first:border-t-0"
            >
              <span class="w-56 shrink-0 text-ink-gray-5">{{ label }}</span>
              <span class="tabular-nums text-ink-gray-8">{{ value }}</span>
            </div>
          </div>

          <div>
            <h3 class="text-base font-medium text-ink-gray-9">What happens</h3>
            <ul class="mt-1 list-disc ps-5 text-p-sm">
              <li>The master data moves first: fields, tags, agents and teams, customers, rules, macros and views.</li>
              <li>Then the tickets move as they are pulled, in batches.</li>
              <li>
                Each ticket is written completely or not at all. Failures are recorded and can be retried.
              </li>
              <li>The run finishes by itself once it has caught up with Zendesk.</li>
            </ul>
          </div>

          <p>
            Take a backup first: <span class="font-mono text-p-sm">bench --site {{ SITE }} backup --with-files</span>
          </p>
        </template>
      </div>
    </template>
    <template #actions>
      <div class="flex justify-end gap-2">
        <Button variant="outline" label="Cancel" @click="S.liveOpen = false" />
        <Button
          variant="solid"
          label="Start"
          :loading="S.busy === 'Starting the pull and migration'"
          :disabled="!check || !!check.problems.length || !!S.busy"
          @click="actions.startLive"
        />
      </div>
    </template>
  </Dialog>
</template>

<script setup>
import { Button, Dialog, LoadingIndicator } from "frappe-ui";
import { computed, watch } from "vue";
import { S, SITE, actions, fmt, when } from "../connector";

const check = computed(() => S.liveCheck);
const size = (bytes) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round((bytes || 0) / 1e6))} MB`);

const facts = computed(() => {
  const { lock, disk } = check.value;
  const rows = [
    ["Mapping locked", lock?.by ? `${lock.by} · ${when(lock.on)}` : "No"],
    ["Tickets per batch", fmt(check.value.batch_size)],
  ];
  if (disk) {
    rows.push(
      ["Tickets (Zendesk's count)", fmt(disk.tickets)],
      ["Users (Zendesk's count)", fmt(disk.users)],
      ["Needed, roughly", size(disk.needed)],
      ["Free on this site's disk", size(disk.free)],
      ["Pulled files already kept", size(disk.files)],
    );
  }
  return rows;
});

watch(
  () => S.liveOpen,
  (open) => open && actions.liveCheck()
);
</script>
