<template>
  <div class="flex flex-col gap-4">
    <div class="overflow-hidden rounded-lg border border-outline-gray-2">
      <div
        v-for="option in visible"
        :key="option.field"
        class="flex flex-col gap-2 border-t border-outline-gray-1 px-3.5 py-2.5 first:border-t-0 md:flex-row md:items-center md:gap-4"
      >
        <div class="min-w-0 flex-1">
          <div class="text-base text-ink-gray-8">{{ option.label }}</div>
          <div v-if="option.hint" class="text-p-sm text-ink-gray-5">{{ option.hint }}</div>
          <div class="font-mono text-p-xs text-ink-gray-5">{{ option.field }}</div>
        </div>
        <div class="w-full md:w-96">
          <Select
            v-if="option.choices"
            :options="option.choices.map(([value, label]) => ({ value, label }))"
            :model-value="values[option.field]"
            :disabled="locked"
            @update:model-value="(value) => (values[option.field] = value)"
          />
          <Checkbox
            v-else-if="option.check"
            :model-value="!!values[option.field]"
            :disabled="locked"
            @update:model-value="(checked) => (values[option.field] = checked ? 1 : 0)"
          />
          <Textarea
            v-else-if="option.lines"
            :rows="3"
            :model-value="values[option.field] || ''"
            :disabled="locked"
            :placeholder="option.placeholder"
            @update:model-value="(value) => (values[option.field] = value)"
          />
          <TextInput
            v-else
            :model-value="values[option.field] || ''"
            :disabled="locked"
            :placeholder="option.placeholder"
            @update:model-value="(value) => (values[option.field] = value)"
          />
        </div>
      </div>
    </div>
    <div class="flex justify-end">
      <Button variant="solid" label="Save options" :disabled="locked || !!S.busy" @click="actions.saveOptions(values)" />
    </div>
  </div>
</template>

<script setup>
import { Button, Checkbox, Select, TextInput, Textarea } from "frappe-ui";
import { computed, reactive } from "vue";
import { S, actions, locked } from "../connector";

// The run options, as Zendesk Migration Settings fields.
const OPTIONS = [
  { field: "on_collision", label: "Ticket ID already used on the site", choices: [["stop", "Stop the run"], ["skip", "Skip those tickets and list them"]] },
  { field: "unknown_assignee", label: "Assignee not in the export", choices: [["unassigned", "Leave unassigned"], ["administrator", "Assign to Administrator"]] },
  { field: "duplicate_name_suffix", label: "Appended to a customer name already used", placeholder: " ({email})" },
  {
    field: "attachment_file_url",
    label: "Attachment file URL",
    placeholder: "/private/files/zendesk/{id}/{file_name}",
    hint: "Empty: each attachment is copied into this site's storage. Set it only if the files are already placed at this URL.",
  },
  { field: "rules_active", label: "Keep triggers and automations active", check: true, essentials: true },
  { field: "sub_intents", label: "AI sub-intents (key: title, one per line)", lines: true, placeholder: "billing_refund: Refund", essentials: true },
];

const visible = computed(() => OPTIONS.filter((option) => !option.essentials || S.server.site.essentials));
const values = reactive(Object.fromEntries(OPTIONS.map((option) => [option.field, S.settings[option.field]])));
</script>
