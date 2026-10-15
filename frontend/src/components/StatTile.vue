<template>
  <div class="rounded-lg border border-outline-gray-2 px-3.5 py-3">
    <div class="text-p-sm text-ink-gray-5">{{ label }}</div>
    <div class="mt-0.5 text-xl font-semibold tabular-nums text-ink-gray-9">{{ value }}</div>
    <div v-if="hint" class="text-p-sm text-ink-gray-5">{{ hint }}</div>
  </div>
</template>

<script setup>
defineProps({ label: String, value: [String, Number], hint: String });
</script>
