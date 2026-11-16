<template>
  <FrappeUIProvider>
    <div v-if="S.loadError" class="flex h-screen items-center justify-center p-4 text-p-base text-ink-gray-7">
      The connector could not load: {{ S.loadError }}
    </div>
    <div v-else-if="!S.server" class="flex h-screen items-center justify-center">
      <LoadingIndicator class="size-5 text-ink-gray-5" />
    </div>
    <div v-else class="flex h-screen w-screen bg-surface-base">
      <ConnectorSidebar />
      <div class="flex min-w-0 flex-1 flex-col overflow-auto">
        <ConnectorHeader />
        <main class="mx-auto flex w-full max-w-6xl flex-col gap-6 px-4 py-6 sm:px-8">
          <h1 class="text-xl font-semibold text-ink-gray-9">{{ STEPS[S.step] }}</h1>
          <component :is="VIEWS[S.step]" />
        </main>
      </div>
    </div>
    <ResetDialog v-if="S.server" />
    <LiveConfirm v-if="S.server" />
  </FrappeUIProvider>
</template>

<script setup>
import { FrappeUIProvider, LoadingIndicator } from "frappe-ui";
import { onMounted, watch } from "vue";
import ConnectorHeader from "./components/ConnectorHeader.vue";
import ConnectorSidebar from "./components/ConnectorSidebar.vue";
import LiveConfirm from "./components/LiveConfirm.vue";
import ResetDialog from "./components/ResetDialog.vue";
import StepConnect from "./components/StepConnect.vue";
import StepMapping from "./components/StepMapping.vue";
import StepPull from "./components/StepPull.vue";
import StepReview from "./components/StepReview.vue";
import StepRun from "./components/StepRun.vue";
import StepTables from "./components/StepTables.vue";
import { S, STEPS, boot, liveLive, pullLive, resetLive, runLive, syncPolling } from "./connector";

const VIEWS = [StepConnect, StepTables, StepMapping, StepPull, StepReview, StepRun];

onMounted(boot);
watch([runLive, resetLive, pullLive, liveLive], syncPolling);
</script>
