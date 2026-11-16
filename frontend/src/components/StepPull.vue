<template>
  <section class="flex flex-col gap-4">
    <h2 class="text-lg font-semibold text-ink-gray-9">How to move the data</h2>
    <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
      <button
        v-for="[mode, text] in MODES"
        :key="mode"
        type="button"
        class="flex flex-col gap-1 rounded-lg border px-3.5 py-3 text-left disabled:cursor-not-allowed disabled:opacity-60"
        :class="S.server.settings.migration_mode === mode ? 'border-outline-gray-4 bg-surface-gray-2' : 'border-outline-gray-2 hover:bg-surface-gray-1'"
        :disabled="modeBlocked"
        @click="S.server.settings.migration_mode !== mode && actions.setMode(mode)"
      >
        <span class="flex items-center gap-2 text-base font-medium text-ink-gray-9">
          <span
            class="size-4 shrink-0"
            :class="S.server.settings.migration_mode === mode ? 'lucide-circle-check' : 'lucide-circle text-ink-gray-4'"
          />
          {{ mode }}
        </span>
        <span class="text-p-sm text-ink-gray-5">{{ text }}</span>
      </button>
    </div>
    <div v-if="together" class="flex max-w-lg items-center gap-3 text-p-sm">
      <span class="w-56 shrink-0 text-ink-gray-5">Tickets per batch ({{ limits.min }} to {{ limits.max.toLocaleString() }})</span>
      <TextInput
        type="number"
        :min="limits.min"
        :max="limits.max"
        class="w-32"
        :model-value="S.server.settings.batch_size"
        :disabled="modeBlocked"
        @change="saveBatch"
      />
    </div>
  </section>

  <section class="flex flex-col gap-4">
    <div class="flex flex-wrap items-center gap-3">
      <div class="min-w-0 flex-1">
        <h2 class="text-lg font-semibold text-ink-gray-9">Disk space</h2>
        <p class="text-p-sm text-ink-gray-5">
          Pulling the data keeps a copy of the Zendesk account on this site's disk until you delete it from All runs.
          Attachments are not in it: they are copied into the site's storage when the migration runs.
        </p>
      </div>
      <Button
        icon-left="lucide-refresh-cw"
        label="Check again"
        :loading="S.busy === 'Checking the disk'"
        :disabled="!!S.busy"
        @click="actions.checkStorage"
      />
    </div>

    <div v-if="S.storage" class="max-w-lg overflow-hidden rounded-lg border border-outline-gray-2">
      <div
        v-for="[label, value] in facts"
        :key="label"
        class="flex gap-3 border-t border-outline-gray-1 px-3.5 py-2 text-p-sm first:border-t-0"
      >
        <span class="w-56 shrink-0 text-ink-gray-5">{{ label }}</span>
        <span class="tabular-nums text-ink-gray-8">{{ value }}</span>
      </div>
    </div>
    <div v-if="short" class="rounded-lg bg-surface-red-1 p-3 text-p-sm text-ink-red-8">
      The disk has less free space than the pull is likely to need. Free some space, or delete old pulled files from
      All runs, before pulling.
    </div>
    <p v-if="S.storage" class="text-p-sm text-ink-gray-5">
      The size is a rough estimate from Zendesk's counts of tickets and users: accounts with long conversations take
      more.
    </p>

    <Checkbox
      v-if="S.storage && !dataPulled"
      v-model="S.storageAgreed"
      :label="`I understand the pull keeps about ${size(S.storage.needed)} on this site's disk`"
    />
  </section>

  <PullPanel v-if="!together" scope="data" :ready="ready" />
  <section v-else class="flex flex-col gap-4">
    <div class="flex flex-wrap items-center gap-3">
      <div class="min-w-0 flex-1">
        <h2 class="text-lg font-semibold text-ink-gray-9">Pull and migrate</h2>
        <p class="text-p-sm text-ink-gray-5">
          Pulls the account and writes it into Helpdesk in one background run: close the page whenever you like.
        </p>
      </div>
      <Button
        variant="solid"
        icon-left="lucide-play"
        label="Pull and migrate"
        :disabled="!!S.busy || anyLive || !locked || !ready"
        @click="openLive"
      />
    </div>
    <LivePanel v-if="liveRun" />
  </section>

  <div
    v-if="dataPulled && !locked"
    class="flex flex-wrap items-center gap-3 rounded-lg bg-surface-amber-1 p-3 text-p-sm text-ink-amber-9"
  >
    <span class="min-w-0 flex-1">
      The pulled data holds values the account's fields did not show, so the mapping was unlocked. Decide them and lock
      it again: nothing needs pulling again.
    </span>
    <Button label="Open the mapping" :disabled="!!S.busy" @click="go(2)" />
  </div>

  <StepNav
    :label="together ? '' : 'Continue'"
    :enabled="reachable(4)"
    :hint="together ? '' : pullLive ? 'The data is being pulled' : dataPulled ? '' : 'Pull the data to continue'"
    @next="go(4)"
  />
</template>

<script setup>
import { Button, Checkbox, TextInput } from "frappe-ui";
import { computed } from "vue";
import { S, actions, anyLive, dataPulled, fmt, go, liveRun, locked, pullLive, reachable, together } from "../connector";
import LivePanel from "./LivePanel.vue";
import PullPanel from "./PullPanel.vue";
import StepNav from "./StepNav.vue";

const size = (bytes) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round((bytes || 0) / 1e6))} MB`);

const facts = computed(() => [
  ["Tickets (Zendesk's count)", fmt(S.storage.tickets)],
  ["Users (Zendesk's count)", fmt(S.storage.users)],
  ["Needed, roughly", size(S.storage.needed)],
  ["Free on this site's disk", size(S.storage.free)],
  ["Pulled files already kept", size(S.storage.files)],
]);
const short = computed(() => !!S.storage && !dataPulled.value && S.storage.free < S.storage.needed);
const ready = computed(() => dataPulled.value || (!!S.storage && S.storageAgreed));

const MODES = [
  [
    "Pull first, then migrate",
    "The whole account is pulled, then you review a plan with exact counts and run it.",
  ],
  [
    "Pull and migrate together",
    "Master data first, then each ticket as soon as it and its comments are pulled. Each ticket moves as it was " +
      "when pulled; one that changes later keeps that earlier state.",
  ],
];
const modeBlocked = computed(() => !!S.busy || anyLive.value);

// The batch size is kept within what the server accepts, and saved only when it changed.
const limits = computed(() => S.server.settings.batch_limits);
function saveBatch(event) {
  const { min, max } = limits.value;
  const value = Math.min(max, Math.max(min, Math.round(Number(event.target.value)) || limits.value.default));
  event.target.value = value;
  if (value !== S.server.settings.batch_size) actions.setMode(S.server.settings.migration_mode, value);
}

function openLive() {
  S.liveCheck = null;
  S.liveOpen = true;
}
</script>
