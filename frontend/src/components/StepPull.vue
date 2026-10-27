<template>
  <section class="flex flex-col gap-4">
    <div class="flex flex-wrap items-center gap-3">
      <div class="min-w-0 flex-1">
        <h2 class="text-lg font-semibold text-ink-gray-9">Disk space</h2>
        <p class="text-p-sm text-ink-gray-5">
          Pulling the data keeps a copy of the Zendesk account on this site's disk: the pull file, and a sealed copy
          the migration reads. Both stay until you delete them from All runs. Attachments are not in them: they are
          copied into the site's storage when the migration runs.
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
    <div v-if="short" class="rounded-lg bg-surface-red-1 p-3 text-p-sm text-ink-red-4">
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

  <PullPanel scope="data" :ready="dataPulled || (!!S.storage && S.storageAgreed)" />

  <div
    v-if="dataPulled && !locked"
    class="flex flex-wrap items-center gap-3 rounded-lg bg-surface-amber-1 p-3 text-p-sm text-ink-amber-3"
  >
    <span class="min-w-0 flex-1">
      The pulled data holds values the account's fields did not show, so the mapping was unlocked. Decide them and lock
      it again: nothing needs pulling again.
    </span>
    <Button label="Open the mapping" :disabled="!!S.busy" @click="go(2)" />
  </div>

  <StepNav
    label="Continue"
    :enabled="reachable(4)"
    :hint="pullLive ? 'The data is being pulled' : dataPulled ? '' : 'Pull the data to continue'"
    @next="go(4)"
  />
</template>

<script setup>
import { Button, Checkbox } from "frappe-ui";
import { computed } from "vue";
import { S, actions, dataPulled, fmt, go, locked, pullLive, reachable } from "../connector";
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
</script>
