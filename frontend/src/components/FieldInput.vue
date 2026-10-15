<template>
  <TextInput
    :label="field[1]"
    :type="field[2]"
    autocomplete="off"
    :placeholder="field[2] === 'password' && S.settings[`${field[0]}_set`] ? 'Saved' : ''"
    :model-value="S.settings[field[0]] ?? ''"
    @update:model-value="(v) => (S.settings[field[0]] = v)"
  />
</template>

<script setup>
import { TextInput } from "frappe-ui";
import { S } from "../connector";

// field: [Settings field, label, input type]. A password field starts empty; leaving it empty keeps the saved one.
defineProps({ field: Array });
</script>
