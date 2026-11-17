<template>
  <section class="flex flex-col gap-4">
    <div class="flex flex-col gap-2">
      <h2 class="text-lg font-semibold text-ink-gray-9">Source</h2>
      <div class="flex flex-wrap gap-2">
        <Button
          v-for="[value, text] in SOURCES"
          :key="value"
          :variant="(S.settings.source || POSTGRES) === value ? 'subtle' : 'ghost'"
          :label="text"
          :disabled="!!S.busy || anyLive"
          @click="S.settings.source = value"
        />
      </div>
    </div>
    <h2 class="text-lg font-semibold text-ink-gray-9">{{ zendesk ? "Zendesk account" : "Zendesk export (PostgreSQL)" }}</h2>
    <div class="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
      <FieldInput v-for="field in zendesk ? ACCOUNT : SOURCE" :key="field[0]" :field="field" />
    </div>
    <div v-if="zendesk" class="flex flex-col gap-2">
      <Checkbox
        v-for="[field, text] in OPTIONAL"
        :key="field"
        :label="text"
        :model-value="!!S.settings[field]"
        @update:model-value="(checked) => (S.settings[field] = checked ? 1 : 0)"
      />
    </div>
    <div class="flex flex-wrap items-center gap-3">
      <Button
        :variant="S.test?.ok ? 'outline' : 'solid'"
        label="Save and test"
        :loading="S.busy === 'Testing the connection'"
        :disabled="!!S.busy"
        @click="actions.saveAndTest"
      />
      <Badge v-if="S.test" :theme="S.test.ok ? 'green' : 'red'" :label="S.test.ok ? 'Connected' : 'Not connected'" />
    </div>
    <div v-if="S.test?.error" class="rounded-lg bg-surface-red-1 p-3 font-mono text-p-sm text-ink-red-8">
      {{ S.test.error }}
    </div>
    <div v-if="S.test?.ok" class="max-w-lg overflow-hidden rounded-lg border border-outline-gray-2">
      <div
        v-for="[label, value] in facts"
        :key="label"
        class="flex gap-3 border-t border-outline-gray-1 px-3.5 py-2 text-p-sm first:border-t-0"
      >
        <span class="w-40 shrink-0 text-ink-gray-5">{{ label }}</span>
        <span class="tabular-nums text-ink-gray-8">{{ value }}</span>
      </div>
    </div>
  </section>

  <PullPanel v-if="zendesk && fromZendesk" scope="fields" />

  <section v-if="!zendesk" class="flex flex-col gap-4 border-t border-outline-gray-1 pt-6">
    <div>
      <h2 class="text-lg font-semibold text-ink-gray-9">Zendesk API</h2>
      <p class="text-p-sm text-ink-gray-5">
        Optional: used to download attachments when the Zendesk account requires sign-in (sent only to its own
        hosts), and inline images.
      </p>
    </div>
    <div class="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
      <FieldInput v-for="field in API" :key="field[0]" :field="field" />
    </div>
  </section>

  <section class="flex flex-col gap-4 border-t border-outline-gray-1 pt-6">
    <h2 class="text-lg font-semibold text-ink-gray-9">Target site</h2>
    <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
      <div class="overflow-hidden rounded-lg border border-outline-gray-2">
        <div class="flex justify-between bg-surface-gray-1 px-3.5 py-2 text-p-sm text-ink-gray-5">
          <span>App</span><span>Version</span>
        </div>
        <div
          v-for="app in S.server.site.apps"
          :key="app.name"
          class="flex justify-between border-t border-outline-gray-1 px-3.5 py-2 text-p-sm"
        >
          <span class="font-mono text-ink-gray-8">{{ app.name }}</span>
          <span class="tabular-nums text-ink-gray-5">{{ app.version }}</span>
        </div>
      </div>
      <div class="overflow-hidden rounded-lg border border-outline-gray-2">
        <div class="flex bg-surface-gray-1 px-3.5 py-2 text-p-sm text-ink-gray-5">
          <span class="flex-1">Record type</span><span class="w-44">Supported</span>
        </div>
        <div
          v-for="[label, needsEssentials] in CAPABILITIES"
          :key="label"
          class="flex items-center border-t border-outline-gray-1 px-3.5 py-2 text-p-sm"
        >
          <span class="flex-1 text-ink-gray-8">{{ label }}</span>
          <span class="w-44">
            <Badge
              :theme="!needsEssentials || essentials ? 'green' : 'gray'"
              :label="!needsEssentials || essentials ? 'Yes' : 'Needs Frappe Helpdesk Essentials'"
            />
          </span>
        </div>
      </div>
    </div>
  </section>

  <StepNav label="Continue" :enabled="reachable(1)" :hint="hint" @next="go(1)" />
</template>

<script setup>
import { Badge, Button, Checkbox } from "frappe-ui";
import { computed } from "vue";
import { POSTGRES, S, ZENDESK, actions, anyLive, fmt, fromZendesk, go, pulled, pullRun, reachable } from "../connector";
import FieldInput from "./FieldInput.vue";
import PullPanel from "./PullPanel.vue";
import StepNav from "./StepNav.vue";

const SOURCES = [
  [ZENDESK, "Zendesk account (API)"],
  [POSTGRES, "PostgreSQL export"],
];

// [Settings field, label, input type]
const SOURCE = [
  ["host", "Host", "text"],
  ["port", "Port", "number"],
  ["database", "Database", "text"],
  ["schema", "Schema", "text"],
  ["username", "Username", "text"],
  ["password", "Password", "password"],
];
const API = [
  ["zendesk_email", "Zendesk admin email", "text"],
  ["zendesk_token", "Zendesk API token", "password"],
];
const ACCOUNT = [["zendesk_url", "Account URL, such as https://acme.zendesk.com", "text"], ...API];
// Streams a pull leaves out unless asked, as [Settings field, label].
const OPTIONAL = [
  ["pull_metric_events", "Also pull ticket metric events (response and resolution times; slow: 100 a request)"],
  ["pull_email_notifications", "Also pull email notifications (email threading)"],
];
// [record type, needs Frappe Helpdesk Essentials]
const CAPABILITIES = [
  ["Tickets, comments, attachments", false],
  ["Customers, agents, teams", false],
  ["Tags, views", false],
  ["Triggers, automations, macros", true],
  ["View team restrictions", true],
];

const zendesk = computed(() => (S.settings.source || POSTGRES) === ZENDESK);
const hint = computed(() => {
  if (!zendesk.value || pulled.value) return "";
  return pullRun.value?.file_deleted_on ? "The pulled fields were deleted: pull them again" : "Pull the account's fields first";
});
const essentials = computed(() => S.server.site.essentials);
const facts = computed(() =>
  fromZendesk.value
    ? [
        ["Account", S.test.server],
        ["Tickets", fmt(S.test.tickets)],
        ["Users", fmt(S.test.users)],
      ]
    : [
        ["Server", S.test.server],
        ["Schema", S.test.schema],
        ["Session", S.test.readonly ? "read only" : "read and write"],
        ["Tables and views", S.test.tables],
      ]
);
</script>
