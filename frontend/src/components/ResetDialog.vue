<template>
  <Dialog v-model="S.resetOpen" :options="{ title: 'Reset the site', size: 'lg' }">
    <template #body-content>
      <div class="flex flex-col gap-3 text-p-base text-ink-gray-7">
        <p>
          Deletes the records this export's migration created: its tickets with their conversations, its customers and
          agents, the teams it created, and its views{{ essentials ? ", rules and macros" : "" }}.
        </p>
        <p>
          Kept: you, every System Manager, the tickets, users and teams the site had before, the connection, the
          tables, the mapping and the run history.
        </p>
        <p>
          There is no undo: take a backup first if the data matters
          (<span class="font-mono text-p-sm">bench --site {{ SITE }} backup --with-files</span>).
        </p>
        <TextInput v-model="S.resetConfirm" :label="`Type ${SITE} to confirm`" autocomplete="off" autofocus />
      </div>
    </template>
    <template #actions>
      <div class="flex justify-end gap-2">
        <Button variant="outline" label="Cancel" @click="S.resetOpen = false" />
        <Button
          variant="solid"
          theme="red"
          label="Reset"
          :loading="S.busy === 'Starting the reset'"
          :disabled="S.resetConfirm.trim() !== SITE || !!S.busy"
          @click="actions.reset"
        />
      </div>
    </template>
  </Dialog>
</template>

<script setup>
import { Button, Dialog, TextInput } from "frappe-ui";
import { computed } from "vue";
import { S, SITE, actions } from "../connector";

const essentials = computed(() => S.server.site.essentials);
</script>
