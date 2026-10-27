<template>
  <div class="flex flex-wrap items-center justify-between gap-3 border-t border-outline-gray-1 pt-4">
    <div>
      <Button v-if="S.step > 0" variant="outline" label="Back" :disabled="!!S.busy" @click="go(prevStep(S.step))" />
    </div>
    <div class="flex flex-wrap items-center gap-3">
      <span class="text-p-sm text-ink-gray-5">{{ S.busy ? S.busy + "..." : hint }}</span>
      <Button
        v-if="label"
        variant="solid"
        :label="label"
        :loading="!!S.busy"
        :disabled="!enabled || !!S.busy"
        @click="$emit('next')"
      />
    </div>
  </div>
</template>

<script setup>
import { Button } from "frappe-ui";
import { S, go, prevStep } from "../connector";

defineProps({ label: String, enabled: Boolean, hint: String });
defineEmits(["next"]);
</script>
