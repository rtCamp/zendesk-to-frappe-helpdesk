<template>
  <div class="flex flex-col gap-3">
    <div class="flex flex-wrap items-center gap-x-4 gap-y-2 text-p-sm text-ink-gray-5">
      <span v-if="live && run.heartbeat_age !== null">Last activity {{ ago(run.heartbeat_age) }}</span>
      <span v-if="run.wait_reason" class="text-ink-amber-9">
        {{ run.wait_reason }}{{ run.resume_at ? `, until ${when(run.resume_at).slice(11)}` : "" }}
      </span>
      <span v-if="run.pause_requested">Pausing after the current {{ { pull: "page", live: "batch" }[kind] || "step" }}...</span>
      <div class="ms-auto flex gap-2">
        <Button
          v-if="live && !run.pause_requested"
          variant="outline"
          icon-left="lucide-pause"
          label="Pause"
          :disabled="!!S.busy"
          @click="actions.pause(kind)"
        />
        <Button
          v-if="run.resumable"
          variant="solid"
          icon-left="lucide-play"
          label="Resume"
          :disabled="!!S.busy"
          @click="actions.resume(kind)"
        />
      </div>
    </div>
    <div v-if="live && S.server.scheduler_off" class="rounded-lg bg-surface-amber-1 p-3 text-p-sm text-ink-amber-9">
      The scheduler is disabled on this site, so a run that stops will not resume by itself.
    </div>
    <div v-if="run.stopped" class="rounded-lg bg-surface-amber-1 p-3 text-p-sm text-ink-amber-9">
      The background job stopped and nothing will restart it. Resume carries on from where it stopped.
    </div>
    <div v-if="run.error" class="rounded-lg bg-surface-red-1 p-3 font-mono text-p-sm text-ink-red-8">{{ run.error }}</div>
    <details v-if="run.timeline?.length" class="text-p-sm">
      <summary class="cursor-pointer text-ink-gray-5">What happened ({{ run.timeline.length }})</summary>
      <ul class="mt-2 flex flex-col gap-1">
        <li v-for="(entry, i) in run.timeline" :key="i" class="flex gap-3">
          <span class="w-36 shrink-0 tabular-nums text-ink-gray-5">{{ when(entry.creation) }}</span>
          <span class="text-ink-gray-8">{{ entry.content }}</span>
        </li>
      </ul>
    </details>
  </div>
</template>

<script setup>
import { Button } from "frappe-ui";
import { computed } from "vue";
import { S, actions, isLive, when } from "../connector";

// *kind* is "run", "pull" or "live", the key of the run in the page's state.
const props = defineProps({ run: Object, kind: String });
const live = computed(() => isLive(props.run));

// How long ago the job last updated its heartbeat. The server measured *seconds* when the page last read the run.
function ago(seconds) {
  const total = Math.max(0, Math.round(seconds));
  return total < 60
    ? `${total} s ago`
    : total < 3600
      ? `${Math.round(total / 60)} min ago`
      : `${Math.round(total / 3600)} h ago`;
}
</script>
