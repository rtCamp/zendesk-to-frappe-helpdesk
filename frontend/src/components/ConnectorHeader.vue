<template>
  <header
    class="flex min-h-12 shrink-0 flex-wrap items-center justify-between gap-2 border-b border-outline-gray-1 px-4 py-2 sm:px-5"
  >
    <div class="flex items-center gap-1.5 text-lg">
      <span class="text-ink-gray-5">Migration</span>
      <span class="lucide-chevron-right size-4 text-ink-gray-4" />
      <span class="font-medium text-ink-gray-9">{{ STEPS[S.step] }}</span>
    </div>
    <div class="flex flex-wrap items-center gap-2">
      <Badge :theme="connected ? 'green' : 'gray'" :label="source" />
      <span class="lucide-arrow-right size-4 text-ink-gray-4" />
      <Badge theme="green" :label="S.server.site.name" />
    </div>
  </header>
</template>

<script setup>
import { Badge } from "frappe-ui";
import { computed } from "vue";
import { S, STEPS, fromZendesk, pulled } from "../connector";

const connected = computed(() => (fromZendesk.value ? pulled.value : !!S.test?.ok || S.server.tables.length > 0));
// The saved source: the account a pull reads, or the PostgreSQL export.
const source = computed(() => {
  const s = S.server.settings;
  if (fromZendesk.value) return s.zendesk_url || "Zendesk account";
  return s.host ? `${s.username || ""}@${s.host}:${s.port || ""}` : "Not connected";
});
</script>
