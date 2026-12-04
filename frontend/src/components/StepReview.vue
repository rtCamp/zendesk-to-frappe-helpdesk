<template>
  <div v-if="!plan" class="flex flex-col items-start gap-3 rounded-lg border border-outline-gray-2 p-4">
    <div class="text-base text-ink-gray-8">No plan yet.</div>
    <Button
      variant="solid"
      label="Make the plan"
      :loading="S.busy === 'Planning'"
      :disabled="!!S.busy || anyBusy"
      @click="actions.plan"
    />
  </div>

  <div v-else class="grid grid-cols-1 gap-6 lg:grid-cols-2">
    <section class="flex min-w-0 flex-col gap-4">
      <h2 class="text-lg font-semibold text-ink-gray-9">Checks</h2>
      <div class="overflow-hidden rounded-lg border border-outline-gray-2">
        <div
          v-for="check in checks"
          :key="check.label"
          class="flex flex-wrap items-center gap-3 border-t border-outline-gray-1 px-3.5 py-2 first:border-t-0"
        >
          <span class="flex-1 text-base text-ink-gray-8">{{ check.label }}</span>
          <span class="text-p-sm tabular-nums text-ink-gray-6">{{ check.value }}</span>
          <Badge :theme="check.theme" :label="check.badge" />
          <Button v-if="check.fix" :label="check.fix" :disabled="!!S.busy" @click="check.action" />
        </div>
      </div>

      <h2 class="text-lg font-semibold text-ink-gray-9">Left out</h2>
      <div class="overflow-hidden rounded-lg border border-outline-gray-2">
        <div
          v-for="[reason, count] in leftOut"
          :key="reason"
          class="flex gap-3 border-t border-outline-gray-1 px-3.5 py-2 first:border-t-0"
        >
          <Badge theme="orange" :label="fmt(count)" />
          <div class="min-w-0 flex-1">
            <div class="text-base text-ink-gray-8">{{ reason }}</div>
            <div class="break-words font-mono text-p-xs text-ink-gray-5">
              {{ (plan.left_out[reason] || []).slice(0, 4).join("; ") }}{{ count > 4 ? "; ..." : "" }}
            </div>
          </div>
        </div>
        <div v-if="!leftOut.length" class="px-3.5 py-2 text-p-sm text-ink-gray-5">Nothing</div>
      </div>
    </section>

    <section class="flex min-w-0 flex-col gap-4">
      <h2 class="text-lg font-semibold text-ink-gray-9">Plan</h2>
      <div class="overflow-hidden rounded-lg border border-outline-gray-2">
        <div class="flex gap-4 bg-surface-gray-1 px-3.5 py-2 text-p-sm text-ink-gray-5">
          <div class="min-w-0 flex-1">Target</div>
          <div class="w-20 text-right">Create</div>
          <div class="w-20 text-right">Exists</div>
        </div>
        <div
          v-for="(counts, doctype) in plan.doctypes"
          :key="doctype"
          class="flex items-baseline gap-4 border-t border-outline-gray-1 px-3.5 py-2 text-base"
        >
          <div class="min-w-0 flex-1 text-ink-gray-8">{{ doctype }}</div>
          <div class="w-20 text-right tabular-nums text-ink-gray-8">{{ fmt(counts.create) }}</div>
          <div class="w-20 text-right tabular-nums text-ink-gray-5">{{ counts.skip ? fmt(counts.skip) : "–" }}</div>
        </div>
      </div>
      <div class="text-p-sm text-ink-gray-5">{{ run.name }} · planned {{ when(run.planned_on) }}</div>
      <Checkbox
        :label="approved ? `Approved by ${run.approved_by} · ${when(run.approved_on)}` : 'Approve plan'"
        :model-value="approved"
        :disabled="approved || blocked || !!S.busy"
        @update:model-value="(checked) => checked && actions.approve()"
      />
      <div class="flex flex-wrap gap-2">
        <Button variant="outline" label="Plan again" :disabled="!!S.busy || anyBusy" @click="actions.plan" />
        <Button
          variant="solid"
          icon-left="lucide-play"
          label="Run migration"
          :loading="S.busy === 'Starting the run'"
          :disabled="!approved || !!S.busy || anyBusy"
          @click="actions.start"
        />
      </div>
    </section>
  </div>
</template>

<script setup>
import { Badge, Button, Checkbox } from "frappe-ui";
import { computed } from "vue";
import { actions, anyBusy, fmt, run, S, when } from "../connector";

// The plan under review: a run that has not started yet.
const plan = computed(() => (["Planned", "Approved"].includes(run.value?.status) ? run.value.plan : null));
const approved = computed(() => run.value?.status === "Approved");
const collisions = computed(() => plan.value.collisions.length);
const blocked = computed(() => collisions.value > 0 && plan.value.options.on_collision === "stop");
const leftOut = computed(() => Object.entries(plan.value.left_out_counts));

const checks = computed(() => [
  { label: "Mapping locked", value: S.server.lock.by, badge: "OK", theme: "green" },
  {
    label: "Ticket IDs free",
    value: collisions.value ? `${collisions.value} taken: ${plan.value.collisions.slice(0, 3).join(", ")}` : "none taken",
    badge: blocked.value ? "Blocking" : "OK",
    theme: blocked.value ? "red" : "green",
    fix: run.value.sample_tickets.length ? "Delete sample ticket" : "",
    action: actions.deleteSample,
  },
  {
    label: "Left out",
    value: `${fmt(leftOut.value.reduce((total, [, count]) => total + count, 0))} records`,
    badge: "Listed",
    theme: "gray",
  },
]);
</script>
