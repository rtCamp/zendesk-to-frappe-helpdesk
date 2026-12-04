<template>
  <Sidebar class="border-e border-outline-gray-1" :collapsed="narrow">
    <div class="flex h-full flex-col p-2">
      <!-- On narrow screens the logo is a 28px square like the items' icons, so the icon rail lines up. -->
      <div class="flex items-center gap-2 py-1.5" :class="narrow ? '' : 'px-1'">
        <div
          class="grid shrink-0 place-items-center rounded-md bg-surface-gray-10 text-ink-base"
          :class="narrow ? 'size-7' : 'size-8'"
        >
          <span class="lucide-arrow-right-left size-4" />
        </div>
        <div v-if="!narrow" class="min-w-0 leading-tight">
          <div class="truncate text-base font-medium text-ink-gray-9">Zendesk migration</div>
          <div class="truncate text-p-sm text-ink-gray-5">to Helpdesk</div>
        </div>
      </div>

      <SidebarLabel v-if="!narrow" class="mt-4 mb-1 select-none">
        <span class="text-sm font-medium">Migration</span>
      </SidebarLabel>
      <nav class="flex flex-col gap-0.5">
        <SidebarItem
          v-for="(i, position) in shownSteps"
          :key="STEPS[i]"
          :label="`${position + 1}. ${STEPS[i]}`"
          :icon="STEP_ICONS[i]"
          :active="S.step === i"
          :class="blocked(i) && 'pointer-events-none opacity-50'"
          :aria-disabled="blocked(i)"
          @click="go(i)"
        >
          <template #suffix>
            <span v-if="done(i)" class="lucide-check me-2 size-4 text-ink-green-6" />
          </template>
        </SidebarItem>
      </nav>

      <div v-if="narrow" class="mt-auto flex pb-2">
        <Button
          theme="red"
          variant="ghost"
          icon="lucide-rotate-ccw"
          tooltip="Reset the site"
          aria-label="Reset the site"
          :disabled="resetBlocked"
          @click="openReset"
        />
      </div>
      <div v-else class="mt-auto flex flex-col gap-2 px-2 pb-2 pt-4">
        <div v-if="resetLive" class="flex items-center gap-2 text-p-sm text-ink-gray-5">
          <LoadingIndicator class="size-3" /> Resetting · {{ fmt(removed) }} removed
        </div>
        <div v-else-if="resetRun?.resumable" class="flex flex-col gap-2 text-p-sm text-ink-amber-9">
          <span>Reset {{ statusLabel(resetRun).toLowerCase() }} · {{ fmt(removed) }} removed</span>
          <span v-if="resetRun.error" class="text-ink-red-8">{{ resetRun.error }}</span>
          <Button variant="solid" icon-left="lucide-play" label="Resume the reset" :disabled="!!S.busy" @click="actions.resume('reset')" />
        </div>
        <div v-else-if="resetRun?.status === 'Failed'" class="text-p-sm text-ink-red-8">
          Last reset failed: {{ resetRun.error }}
        </div>
        <div v-else-if="resetRun?.status === 'Succeeded'" class="text-p-sm text-ink-gray-5">
          Last reset {{ when(resetRun.completed_on) }} · {{ fmt(removed) }} removed
        </div>
        <Button
          theme="red"
          variant="outline"
          icon-left="lucide-rotate-ccw"
          label="Reset the site"
          :disabled="resetBlocked"
          @click="openReset"
        />
        <a href="/app/zendesk-migration-run" class="text-p-sm text-ink-gray-5 hover:text-ink-gray-7">All runs</a>
      </div>
    </div>
  </Sidebar>
</template>

<script setup>
import { Button, LoadingIndicator, Sidebar, SidebarItem, SidebarLabel } from "frappe-ui";
import { computed, onBeforeUnmount, ref } from "vue";
import {
  actions,
  anyBusy,
  done,
  fmt,
  go,
  reachable,
  removedBy,
  resetLive,
  resetRun,
  S,
  shownSteps,
  statusLabel,
  STEP_ICONS,
  STEPS,
  when,
} from "../connector";

// Narrow screens get the icon rail, as Helpdesk's sidebar does.
const query = window.matchMedia("(max-width: 639px)");
const narrow = ref(query.matches);
const onQuery = (event) => (narrow.value = event.matches);
query.addEventListener("change", onQuery);
onBeforeUnmount(() => query.removeEventListener("change", onQuery));

const blocked = (i) => !!S.busy || !reachable(i);
const resetBlocked = computed(() => !!S.busy || anyBusy.value);
const removed = computed(() => removedBy(resetRun.value));

function openReset() {
  S.resetConfirm = "";
  S.resetOpen = true;
}
</script>
